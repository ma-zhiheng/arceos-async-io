"""Run the S1 baseline in WSL/Linux and retain real command evidence."""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time

from s1_evidence import EvidenceError, sha256, validate_log, validate_qemu_record, verify_data_image

BUNDLE = Path(__file__).resolve().parents[1]
PROJECT = BUNDLE.parent
PROTOCOL = json.loads((BUNDLE / 's1/protocol.json').read_text(encoding='utf-8-sig'))


def dump(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def snapshot_inputs(output: Path) -> None:
    """Retain the actual runner/application inputs before starting a run."""
    paths = [Path(__file__).resolve(), BUNDLE / 'scripts/s1_evidence.py',
             BUNDLE / 's1/protocol.json']
    paths += [path for path in (BUNDLE / 's1/app').rglob('*') if path.is_file()]
    manifest = {}
    for path in paths:
        relative = path.relative_to(BUNDLE)
        target = output / 'runner-inputs' / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        manifest[str(relative)] = sha256(target)
    dump(output / 'runner-inputs/manifest.json', manifest)


def course_event(command: list[str], cwd: Path, code: int, elapsed: float) -> None:
    adapter = PROJECT / '.ai/course-tools/.course-monitor/ai-ingest.py'
    if not adapter.is_file():
        raise RuntimeError('course recording adapter is missing; command evidence remains on disk')
    event = {
        'type': 'ai_command_result', 'tool': 'codex-s1-runner',
        'cwd': str(PROJECT), 'command': shlex.join(command),
        'exit_code': code, 'duration_ms': round(elapsed * 1000),
        'reason': 'S1 command; actual subprocess cwd: ' + str(cwd),
    }
    subprocess.run([sys.executable, str(adapter)], cwd=PROJECT,
                   input=json.dumps(event, ensure_ascii=False).encode(),
                   stdout=subprocess.DEVNULL, check=True)


def execute(label: str, argv: list[str], output: Path, cwd: Path,
            env: dict | None = None, timeout: int = 3600,
            acceptable_codes: tuple[int, ...] = (0,)) -> str:
    """Record before execution; timeout/failure never becomes a success."""
    log = output / (label + '.log')
    meta_path = output / (label + '.command.json')
    if log.exists() or meta_path.exists():
        raise RuntimeError(f'evidence already exists: {label}')
    command = list(map(str, argv))
    launch = command
    if os.name != 'nt' and Path('/usr/bin/time').is_file():
        launch = ['/usr/bin/time', '-v', '-o', str(output / (label + '.resources.txt')), '--', *command]
    meta = {'argv': command, 'executed_argv': launch, 'cwd': str(cwd),
            'started_utc': dt.datetime.now(dt.timezone.utc).isoformat()}
    dump(meta_path, meta)
    started = time.monotonic()
    code = 127
    print(f'[{label}] {shlex.join(command)}', flush=True)
    try:
        with log.open('xb') as stream:
            try:
                process = subprocess.Popen(launch, cwd=cwd, env=env, stdout=stream,
                                           stderr=subprocess.STDOUT, start_new_session=os.name != 'nt')
                deadline = time.monotonic() + timeout
                last_update = started
                while process.poll() is None and time.monotonic() < deadline:
                    sample_qemu(env)
                    if time.monotonic() - last_update >= 30:
                        print(f'[{label}] running for {round(time.monotonic() - started)} seconds; output: {log}', flush=True)
                        last_update = time.monotonic()
                    time.sleep(0.05)
                if process.poll() is None:
                    if os.name != 'nt':
                        os.killpg(process.pid, signal.SIGTERM)
                    else:
                        process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        if os.name != 'nt':
                            os.killpg(process.pid, signal.SIGKILL)
                        else:
                            process.kill()
                        process.wait()
                    code = 124
                else:
                    code = process.returncode
                sample_qemu(env)
            except OSError as error:
                stream.write((str(error) + '\n').encode('utf-8'))
    finally:
        meta.update(exit_code=code, elapsed_seconds=time.monotonic() - started)
        if os.name != 'nt':
            import resource
            # Cumulative children maximum, not a sum or an instantaneous peak.
            meta['cumulative_child_max_rss_kib'] = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
        if log.exists():
            meta['log_sha256'] = sha256(log)
        dump(meta_path, meta)
        course_event(command, cwd, code, meta['elapsed_seconds'])
    if code not in acceptable_codes:
        raise RuntimeError(f'{label} failed (exit {code}); see {log}')
    return log.read_text(encoding='utf-8', errors='replace')


def inventory() -> dict:
    result = {'platform': platform.platform(), 'logical_cpus': os.cpu_count(),
              'user_home': str(Path.home()), 'tools': {}}
    if hasattr(os, 'getuid'):
        result['uid'] = os.getuid()
    for name in ('git', 'python3', 'rustup', 'cargo', 'rustc', 'qemu-system-riscv64',
                 'mkfs.fat', 'time', 'cc', 'make', 'cmake', 'ninja', 'pkg-config'):
        result['tools'][name] = shutil.which(name)
    if Path('/proc/meminfo').exists():
        result['meminfo'] = Path('/proc/meminfo').read_text()
        result['kernel'] = platform.release()
    return result


def bootstrap_linux(output: Path) -> None:
    """Reuse tools first; install only the dependencies needed by this baseline."""
    cargo_home = Path(os.environ.get('CARGO_HOME', str(Path.home() / '.cargo')))
    cross_bin = Path.home() / 'os-env/tgoskits-s1-tools/riscv64-linux-musl-cross/bin'
    os.environ['PATH'] = os.pathsep.join([str(cargo_home / 'bin'), str(cross_bin),
        '/opt/riscv64-linux-musl-cross/bin', '/usr/sbin', '/sbin', os.environ.get('PATH', '')])
    initial = inventory()
    dump(output / 'environment-before.json', initial)
    package_for_tool = {
        'git': 'git', 'qemu-system-riscv64': 'qemu-system-misc',
        'mkfs.fat': 'dosfstools', 'time': 'time', 'cc': 'build-essential',
        'make': 'make', 'cmake': 'cmake', 'ninja': 'ninja-build', 'pkg-config': 'pkg-config',
        'clang': 'clang', 'ld.lld': 'lld',
    }
    packages = {package for tool, package in package_for_tool.items() if not shutil.which(tool)}
    if shutil.which('pkg-config'):
        execute('pkgconfig-libudev', ['pkg-config', '--modversion', 'libudev'], output,
                PROJECT, acceptable_codes=(0, 1))
        if json.loads((output / 'pkgconfig-libudev.command.json').read_text())['exit_code']:
            packages.add('libudev-dev')
    else:
        packages.add('libudev-dev')
    if shutil.which('dpkg-query'):
        execute('libclang-dev-status', ['dpkg-query', '-W', '-f=${Status}', 'libclang-dev'],
                output, PROJECT, acceptable_codes=(0, 1))
        if 'install ok installed' not in (output / 'libclang-dev-status.log').read_text():
            packages.add('libclang-dev')
    packages = sorted(packages)
    if packages:
        if not shutil.which('apt-get'):
            raise RuntimeError('required tools are missing and this environment has no apt-get: ' + ', '.join(packages))
        prefix = [] if os.getuid() == 0 else ['sudo', '-n']
        if prefix and not shutil.which('sudo'):
            raise RuntimeError('system dependencies require an administrator: ' + ', '.join(packages))
        env = dict(os.environ, DEBIAN_FRONTEND='noninteractive', LC_ALL='C')
        execute('apt-update', [*prefix, 'apt-get', 'update'], output, PROJECT, env)
        execute('apt-install', [*prefix, 'apt-get', 'install', '-y', *packages], output, PROJECT, env)
    if not shutil.which('rustup'):
        # HTTPS verifies the official installer; retain its bytes and identity.
        import urllib.request
        url = 'https://sh.rustup.rs'
        installer = output / 'rustup-init.sh'
        started = time.monotonic()
        try:
            with urllib.request.urlopen(url, timeout=90) as response:
                installer.write_bytes(response.read())
        except OSError as error:
            dump(output / 'rustup-download.json', {'url': url, 'status': 'failed', 'error': str(error)})
            raise RuntimeError('official Rust installer download failed; see rustup-download.json') from error
        dump(output / 'rustup-download.json', {'url': url, 'status': 'downloaded',
             'sha256': sha256(installer), 'elapsed_seconds': time.monotonic() - started})
        execute('rustup-bootstrap', ['sh', str(installer), '-y', '--no-modify-path',
                '--profile', 'minimal', '--default-toolchain', 'none'], output, PROJECT,
                dict(os.environ, LC_ALL='C'))
    dump(output / 'environment-after-bootstrap.json', inventory())


def prepare_cross_compiler(output: Path) -> None:
    """Install only the RISC-V musl compiler used by the upstream std recipe."""
    import posixpath
    import tarfile
    import urllib.request
    cache = Path.home() / 'os-env/tgoskits-s1-tools'
    marker = cache / '.s1-tool-cache.json'
    installed = cache / '.musl-install.json'
    existing_cc = shutil.which('riscv64-linux-musl-cc')
    existing_ar = shutil.which('riscv64-linux-musl-ar')
    if existing_cc and existing_ar:
        if not Path(existing_cc).resolve().is_relative_to(cache.resolve()):
            dump(output / 'musl-toolchain.json', {'status': 'reused_external', 'compiler': existing_cc})
            return
        if installed.is_file():
            dump(output / 'musl-toolchain.json', json.loads(installed.read_text()))
            return
    if cache.exists() and not marker.is_file():
        raise RuntimeError(f'tool directory has no S1 ownership marker: {cache}; preserved')
    cache.mkdir(parents=True, exist_ok=True)
    if not marker.exists():
        dump(marker, {'purpose': 'S1 RISC-V musl toolchain', 'upstream_commit': PROTOCOL['commit']})
    archive = cache / 'riscv64-linux-musl-cross.tgz'
    url = 'https://github.com/arceos-org/setup-musl/releases/download/prebuilt/riscv64-linux-musl-cross.tgz'
    if not archive.exists():
        print('[musl-download] ' + url, flush=True)
        temporary = archive.with_suffix('.partial')
        try:
            with urllib.request.urlopen(url, timeout=120) as response, temporary.open('wb') as stream:
                shutil.copyfileobj(response, stream, 1024 * 1024)
            temporary.replace(archive)
        except OSError as error:
            dump(output / 'musl-toolchain.json', {'url': url, 'status': 'download_failed', 'error': str(error)})
            raise RuntimeError('RISC-V musl compiler download failed; see musl-toolchain.json') from error
    archive_hash = sha256(archive)
    rewritten = []
    try:
        with tarfile.open(archive, 'r:gz') as stream:
            members = stream.getmembers()
            names = {member.name.rstrip('/') for member in members}
            prepared = []
            sysroot = 'riscv64-linux-musl-cross/riscv64-linux-musl/'
            for member in members:
                target = (cache / member.name).resolve()
                if not target.is_relative_to(cache.resolve()):
                    raise RuntimeError('toolchain archive contains a path outside its cache')
                if not member.name.startswith('riscv64-linux-musl-cross/') and member.name != 'riscv64-linux-musl-cross':
                    raise RuntimeError('unexpected toolchain archive layout')
                if member.issym() and posixpath.isabs(member.linkname):
                    destination = posixpath.normpath(sysroot + member.linkname.lstrip('/'))
                    if not member.name.startswith(sysroot) or destination not in names:
                        raise RuntimeError('absolute SDK link has no matching target inside its sysroot')
                    relative = posixpath.relpath(destination, posixpath.dirname(member.name))
                    rewritten.append({'member': member.name, 'original': member.linkname, 'relative': relative})
                    member = member.replace(linkname=relative)
                prepared.append(member)
            dump(output / 'musl-sysroot-links.json', rewritten)
            stream.extractall(cache, members=prepared, filter='data')
    except tarfile.TarError as error:
        dump(output / 'musl-toolchain.json', {'url': url, 'status': 'extract_failed',
             'archive_sha256': archive_hash, 'error': str(error)})
        raise RuntimeError('cross-toolchain extraction failed; see musl-toolchain.json') from error
    compiler_bin = cache / 'riscv64-linux-musl-cross/bin'
    gcc = compiler_bin / 'riscv64-linux-musl-gcc'
    cc = compiler_bin / 'riscv64-linux-musl-cc'
    if gcc.is_file() and not cc.exists():
        # GCC and cc name the same C-driver capability in this private SDK.
        cc.symlink_to(gcc.name)
    if not shutil.which('riscv64-linux-musl-cc') or not shutil.which('riscv64-linux-musl-ar'):
        raise RuntimeError('RISC-V musl compiler archive did not provide the required commands')
    metadata = {'url': url, 'status': 'installed', 'archive_sha256': archive_hash,
                'compiler': shutil.which('riscv64-linux-musl-cc'), 'rewritten_sysroot_links': rewritten}
    dump(installed, metadata)
    dump(output / 'musl-toolchain.json', metadata)


def prepare_checkout(source: Path, output: Path, env: dict) -> None:
    owner_path = source.parent / (source.name + '.s1-owner.json')
    if not source.exists():
        source.parent.mkdir(parents=True, exist_ok=True)
        dump(owner_path, {'commit': PROTOCOL['commit'], 'source': str(source), 'files': {}})
        execute('git-init', ['git', 'init', str(source)], output, PROJECT, env)
        execute('git-remote', ['git', 'remote', 'add', 'origin', PROTOCOL['repository']], output, source, env)
    owner = json.loads(owner_path.read_text()) if owner_path.exists() else {}
    head = execute('source-head', ['git', 'rev-parse', '--verify', 'HEAD'], output, source, env,
                   acceptable_codes=(0, 128)).strip()
    if not re.fullmatch(r'[0-9a-f]{40}', head):
        if owner.get('commit') != PROTOCOL['commit'] or owner.get('source') != str(source):
            raise RuntimeError('uninitialized checkout is not owned by this runner; directory preserved')
        execute('git-fetch', ['git', 'fetch', '--depth', '1', 'origin', PROTOCOL['commit']], output, source, env)
        execute('git-checkout', ['git', 'checkout', '--detach', PROTOCOL['commit']], output, source, env)
        head = execute('source-head-after-fetch', ['git', 'rev-parse', 'HEAD'], output, source, env).strip()
    if head != PROTOCOL['commit']:
        raise RuntimeError('source HEAD differs from the frozen baseline; existing checkout was preserved')
    status = execute('source-status', ['git', 'status', '--porcelain'], output, source, env)
    for line in status.splitlines():
        path = line[3:]
        if not (path.startswith('apps/arceos/s1-io-baseline') or path in ('Cargo.lock', '.arceos.toml')):
            raise RuntimeError(f'unexpected source modification: {line}; no reset or deletion attempted')
    # These components must stay byte-for-byte on the selected baseline.
    execute('component-diff-before', ['git', 'diff', '--exit-code', 'HEAD', '--',
            'fs', 'drivers', 'components', 'memory', 'os'], output, source, env)
    original_lock = execute('baseline-lock', ['git', 'show', 'HEAD:Cargo.lock'], output, source, env)
    (output / 'Cargo.lock.before').write_text(original_lock, encoding='utf-8')
    destination = source / 'apps/arceos/s1-io-baseline'
    inputs = sorted(path for path in (BUNDLE / 's1/app').rglob('*') if path.is_file())
    for path in inputs:
        target = destination / path.relative_to(BUNDLE / 's1/app')
        relative = str(path.relative_to(BUNDLE / 's1/app'))
        owned = owner.get('files', {}).get(relative)
        if target.exists() and target.read_bytes() != path.read_bytes() and sha256(target) != owned:
            raise RuntimeError(f'existing application differs: {target}; file preserved')
    for path in inputs:
        target = destination / path.relative_to(BUNDLE / 's1/app')
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())
    dump(output / 'source.json', {
        'commit': head, 'repository': PROTOCOL['repository'], 'checkout': str(source),
        'baseline_lock_sha256': sha256(output / 'Cargo.lock.before'),
        'application_inputs': {str(p.relative_to(BUNDLE)): sha256(p) for p in inputs},
        'component_modifications': 'none',
    })


def create_disks(directory: Path, output: Path, env: dict) -> tuple[Path, Path]:
    directory.mkdir(parents=True)
    root = directory / 's1-root-fat32.img'
    data = directory / 's1-data.img'
    for path, size in ((root, PROTOCOL['root_disk_mib']), (data, PROTOCOL['data_disk_mib'])):
        with path.open('xb') as stream:
            stream.truncate(size * 1048576)
    with data.open('r+b') as stream:
        stream.write(PROTOCOL['header'].encode())
    execute(directory.name + '-mkfs', ['mkfs.fat', '-F', '32', '-i', '53310001', str(root)], output, PROJECT, env, 30)
    return root, data


def write_qemu(path: Path, root: Path | None, data: Path | None,
               trace: Path | None, events: list[str], marker: str) -> None:
    args = ['-machine', 'virt', '-cpu', 'rv64', '-m', f"{PROTOCOL['guest_memory_mib']}M",
            '-smp', str(PROTOCOL['vcpus']), '-nographic']
    for index, image in enumerate(p for p in (root, data) if p is not None):
        name = f's1disk{index}'
        args += ['-drive', f'id={name},if=none,format=raw,cache=writeback,file={str(image).replace(",", ",,")}',
                 '-device', f'nvme,drive={name},serial=s1-{index},max_ioqpairs=2,msix_qsize=3']
    if root is not None:
        args += ['-append', 'root=/dev/nvme0n1']
    if trace is not None:
        args += ['-D', str(trace)]
        for event in events:
            args += ['-trace', 'enable=' + event]
    content = 'args = ' + json.dumps(args, ensure_ascii=False) + '\n'
    content += 'timeout = 120\nuefi = false\nto_bin = false\n'
    content += 'fail_regex = ' + json.dumps([r'(?i)\bpanic(?:ked)?\b', 'S1_FAIL']) + '\n'
    content += '\n[[shell_check_steps]]\nsuccess_regex = [' + json.dumps(marker) + ']\n'
    path.write_text(content, encoding='utf-8')


def sample_qemu(env: dict | None) -> None:
    """Observe QEMU after exec; do not include the Python launcher or Cargo."""
    if os.name == 'nt' or not env or 'S1_QEMU_RECORD' not in env:
        return
    record = Path(env['S1_QEMU_RECORD'])
    try:
        metadata = json.loads(record.read_text())
        proc = Path('/proc') / str(metadata['pid'])
        if (proc / 'exe').resolve() != Path(metadata['executable']).resolve():
            return
        status = (proc / 'status').read_text()
        match = re.search(r'^VmHWM:\s+(\d+)\s+kB', status, re.M)
        if match:
            metadata['max_rss_kib'] = max(metadata.get('max_rss_kib', 0), int(match[1]))
        stat = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
        ticks = os.sysconf('SC_CLK_TCK')
        metadata.update(user_seconds=int(stat[11]) / ticks, system_seconds=int(stat[12]) / ticks,
                        observed_elapsed_seconds=time.monotonic() - metadata['started_monotonic'],
                        measurement='sampled QEMU /proc VmHWM and CPU ticks; final interval may be missed')
        dump(record, metadata)
    except (OSError, ValueError, KeyError, IndexError):
        # The process may exec or exit between individual /proc observations.
        return


def qemu_proxy(argv: list[str]) -> int:
    """Record launch identity, then exec QEMU so the runner can stop it normally."""
    real, *arguments = argv
    if '-kernel' in arguments:
        kernel = Path(arguments[arguments.index('-kernel') + 1])
        artifacts = {}
        for option in ('-kernel', '-initrd', '-bios'):
            if option in arguments:
                path = Path(arguments[arguments.index(option) + 1])
                if path.is_file():
                    artifacts[option] = {'path': str(path), 'sha256': sha256(path)}
        dump(Path(os.environ['S1_QEMU_RECORD']), {
            'argv': arguments, 'executable': real, 'pid': os.getpid(),
            'kernel_path': str(kernel), 'kernel_sha256': sha256(kernel),
            'started_monotonic': time.monotonic(), 'max_rss_kib': 0, 'boot_artifacts': artifacts,
        })
    os.execv(real, [real, *arguments])
    raise AssertionError('exec returned')


def run_linux(output: Path, source: Path) -> None:
    bootstrap_linux(output)
    environment = inventory()
    system_qemu = Path('/usr/bin/qemu-system-riscv64')
    if system_qemu.is_file():
        environment['tools']['qemu-system-riscv64'] = str(system_qemu)
    dump(output / 'selected-qemu.json', {
        'executable': environment['tools']['qemu-system-riscv64'],
        'policy': 'prefer system QEMU over a legacy compiler-tree binary earlier in PATH',
    })
    required = ('git', 'python3', 'rustup', 'cargo', 'qemu-system-riscv64', 'mkfs.fat', 'time')
    missing = [name for name in required if not environment['tools'][name]]
    if missing:
        raise RuntimeError('missing tools: ' + ', '.join(missing) +
                           '; Debian packages: git build-essential pkg-config cmake ninja-build dosfstools qemu-system-misc time; Rust requires rustup')
    env = dict(os.environ, RUSTUP_TOOLCHAIN=PROTOCOL['toolchain'], CARGO_BUILD_JOBS='2', LC_ALL='C',
               CARGO_TERM_COLOR='never', RUST_BACKTRACE='1')
    env['CARGO_TARGET_DIR'] = str(source.parent / 'tgoskits-s1-target')
    execute('qemu-version', [environment['tools']['qemu-system-riscv64'], '--version'], output, PROJECT, env, 30)
    available = execute('qemu-trace-events', [environment['tools']['qemu-system-riscv64'], '-trace', 'help'], output, PROJECT, env, 30)
    events = [name for name in ('pci_nvme_irq_msix', 'pci_nvme_irq_pin')
              if re.search(r'^' + name + r'\b', available, re.M)]
    if not events:
        raise RuntimeError('QEMU lacks raised NVMe IRQ trace events; IRQ acceptance cannot be checked')
    # A not-yet-installed active override can make even management queries
    # synchronize components. Install explicitly before any short query.
    rustup_env = dict(env)
    rustup_env.pop('RUSTUP_TOOLCHAIN', None)
    execute('rustup-install', ['rustup', 'toolchain', 'install', PROTOCOL['toolchain'],
            '--profile', 'minimal', '--component', 'rust-src,llvm-tools,rustfmt,clippy',
            '--target', PROTOCOL['target']], output, Path.home(), rustup_env)
    prepare_cross_compiler(output)
    env['PATH'] = os.environ['PATH']
    execute('rustc-version', ['rustc', '-Vv'], output, PROJECT, env, 30)
    execute('cargo-version', ['cargo', '-V'], output, PROJECT, env, 30)
    execute('cross-compiler-version', ['riscv64-linux-musl-cc', '--version'], output, PROJECT, env, 30)
    sysroot = execute('rust-sysroot', ['rustc', '--print', 'sysroot'], output, PROJECT, env, 30).strip()
    host = platform.machine() + '-unknown-linux-gnu'
    env['PATH'] = str(Path(sysroot) / 'lib/rustlib' / host / 'bin') + os.pathsep + env['PATH']
    prepare_checkout(source, output, env)
    (output / 'build.toml').write_text(
        'features = []\nlog = "Warn"\nmax_cpu_num = 1\n'
        'target = "riscv64gc-unknown-none-elf"\n'
        '[runtime]\ntask_stack_size = 0x40000\nscheduler_tick_ms = 5\n', encoding='utf-8')
    wrapper_dir = output / 'bin'
    wrapper_dir.mkdir()
    wrapper = wrapper_dir / 'qemu-system-riscv64'
    wrapper.write_text('#!/bin/sh\nexec ' + shlex.join([
        sys.executable, str(Path(__file__).resolve()), 'qemu-proxy',
        environment['tools']['qemu-system-riscv64']]) + ' "$@"\n', encoding='utf-8')
    wrapper.chmod(0o755)
    env['PATH'] = str(wrapper_dir) + os.pathsep + env['PATH']
    common = ['--target', PROTOCOL['target'], '--smp', '1', '--config', str(output / 'build.toml')]
    execute('format', ['cargo', 'fmt', '--package', PROTOCOL['package']], output, source, env)
    installed = source / 'apps/arceos/s1-io-baseline'
    installed_hashes = {str(p.relative_to(installed)): sha256(p)
                        for p in installed.rglob('*') if p.is_file()}
    dump(source.parent / (source.name + '.s1-owner.json'), {
        'commit': PROTOCOL['commit'], 'source': str(source), 'files': installed_hashes})
    dump(output / 'formatted-application.json', installed_hashes)
    execute('clippy', ['cargo', 'xtask', 'clippy', '--package', PROTOCOL['package']], output, source, env)
    hello = output / 'qemu-hello.toml'
    write_qemu(hello, None, None, None, [], 'Hello, world!')
    hello_env = dict(env, S1_QEMU_RECORD=str(output / 'qemu-hello.resources.json'))
    execute('hello', ['cargo', 'xtask', 'arceos', 'qemu', '--package', 'arceos-helloworld',
            *common, '--qemu-config', str(hello)], output, source, hello_env)
    execute('baseline-build', ['cargo', 'xtask', 'arceos', 'build', '--package', PROTOCOL['package'],
            *common], output, source, env)
    runs = []
    for number in range(1, PROTOCOL['repetitions'] + 1):
        root, data = create_disks(output / f'images-{number}', output, env)
        trace = output / f'qemu-{number}.trace'
        config = output / f'qemu-{number}.toml'
        record = output / f'qemu-{number}.resources.json'
        write_qemu(config, root, data, trace, events, 'S1_PASS')
        text = execute(f'run-{number}', ['cargo', 'xtask', 'arceos', 'qemu', '--package',
            PROTOCOL['package'], *common, '--qemu-config', str(config)],
            output, source, dict(env, S1_QEMU_RECORD=str(record)))
        evidence = validate_log(text, trace.read_text(encoding='utf-8', errors='replace'), PROTOCOL)
        qemu = json.loads(record.read_text())
        validate_qemu_record(qemu, PROTOCOL)
        evidence.update(qemu=qemu, host_readback=verify_data_image(data, PROTOCOL),
                        log=f'run-{number}.log', trace=trace.name)
        dump(output / f'run-{number}.validation.json', evidence)
        runs.append(evidence)
        print(f'[run-{number}] accepted, data and IRQ evidence verified', flush=True)
    boot_identities = {json.dumps({option: artifact['sha256'] for option, artifact in
                      run['qemu']['boot_artifacts'].items()}, sort_keys=True) for run in runs}
    if len(boot_identities) != 1:
        raise EvidenceError('the three runs used different boot artifacts')
    execute('component-diff-after', ['git', 'diff', '--exit-code', 'HEAD', '--',
            'fs', 'drivers', 'components', 'memory', 'os'], output, source, env)
    shutil.copy2(source / 'Cargo.lock', output / 'Cargo.lock.after')
    import tomllib
    locks = [tomllib.loads((output / name).read_text()) for name in ('Cargo.lock.before', 'Cargo.lock.after')]
    identities = [{(p['name'], p['version'], p.get('source', 'workspace')) for p in lock['package']}
                  for lock in locks]
    if identities[0] - identities[1]:
        raise EvidenceError('original locked dependencies were removed or changed')
    execute('disk-usage', ['du', '-sk', str(source), env['CARGO_TARGET_DIR']], output, source, env)
    with (output / 'baseline.csv').open('w', encoding='utf-8', newline='') as stream:
        fields = ['run', 'phase', 'calls', 'bytes', 'io_sum_ns', 'wall_ns', 'p50_ns', 'p99_ns',
                  'validated_wall_mib_s', 'raised_nvme_irqs', 'qemu_observed_peak_rss_kib']
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for number, run in enumerate(runs, 1):
            for phase, metrics in run['phases'].items():
                writer.writerow(dict(run=number, phase=phase, **metrics,
                    raised_nvme_irqs=run['raised_nvme_irqs'],
                    qemu_observed_peak_rss_kib=run['qemu']['max_rss_kib']))
    dump(output / 'environment-after.json', inventory())
    dump(output / 'acceptance.json', {'status': 'passed', 'protocol': PROTOCOL,
        'runs': runs, 'source_commit': PROTOCOL['commit'],
        'resolved_lock_sha256': sha256(output / 'Cargo.lock.after'),
        'note': 'original synchronous path; tracing enabled; S1 samples are not S4 performance claims'})


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == 'qemu-proxy':
        return qemu_proxy(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('run', 'probe'))
    parser.add_argument('--source', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--wsl-user', help='Explicit WSL user for Windows launch, e.g. root')
    args = parser.parse_args()
    stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
    output = (args.output or BUNDLE / 'results/s1' / stamp).resolve()
    output.mkdir(parents=True, exist_ok=False)
    try:
        snapshot_inputs(output)
        if os.name == 'nt':
            script = Path(__file__).resolve()
            linux_script = '/mnt/' + script.drive[0].lower() + script.as_posix()[2:]
            wsl = ['wsl.exe', '-d', 'Debian']
            if args.wsl_user:
                wsl += ['--user', args.wsl_user]
            if args.action == 'probe':
                execute('wsl-probe', [*wsl, '--exec', 'uname', '-a'], output, PROJECT, timeout=30)
                dump(output / 'probe.json', inventory())
            else:
                command = ['python3', linux_script, 'run']
                if args.source:
                    parser.error('--source must be supplied from Linux using a Linux path')
                shell = 'if [ -f "$HOME/.cargo/env" ]; then . "$HOME/.cargo/env"; fi; exec ' + shlex.join(command)
                execute('wsl-run', [*wsl, '--exec', 'bash', '-lc', shell], output, PROJECT, timeout=10800)
        elif args.action == 'probe':
            dump(output / 'probe.json', inventory())
        else:
            source = (args.source or Path.home() / 'os-env/tgoskits-async-io-s1').resolve()
            run_linux(output, source)
    except (RuntimeError, OSError, EvidenceError, subprocess.CalledProcessError) as error:
        dump(output / 'status.json', {'status': 'blocked_or_failed', 'error': str(error),
             'actual_acceptance': False, 'output': str(output)})
        print(f'S1 NOT ACCEPTED: {error}\nEvidence: {output}', file=sys.stderr, flush=True)
        return 1
    print(f'Evidence: {output}', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
