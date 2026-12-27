"""Reproduce S3 component tests and normal-application QEMU acceptance."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import time

import s1 as common
from s1_evidence import EvidenceError, sha256, validate_qemu_record, verify_data_image
from s3_evidence import GROUP_TEST, validate_s3_log, validate_std_tests, verify_stress_image

BUNDLE = common.BUNDLE
PROJECT = common.PROJECT
PROTOCOL = json.loads((BUNDLE / 's3/protocol.json').read_text(encoding='utf-8'))
common.PROTOCOL = PROTOCOL
dump = common.dump
execute = common.execute


def course_event(command: list[str], cwd: Path, code: int, elapsed: float) -> None:
    adapter = PROJECT / '.ai/course-tools/.course-monitor/ai-ingest.py'
    event = dict(type='ai_command_result', tool='codex-s3-runner', cwd=str(PROJECT),
                 command=shlex.join(command), exit_code=code, duration_ms=round(elapsed * 1000),
                 reason='S3 command; actual subprocess cwd: ' + str(cwd))
    subprocess.run([sys.executable, str(adapter)], cwd=PROJECT,
                   input=json.dumps(event, ensure_ascii=False).encode(),
                   stdout=subprocess.DEVNULL, check=True)


common.course_event = course_event


def inputs() -> dict[str, Path]:
    result = {}
    for directory in ('s3/overlay', 's3/app'):
        for path in (BUNDLE / directory).rglob('*'):
            if path.is_file():
                result[str(path.relative_to(BUNDLE))] = path
    for name in ('s3/protocol.json', 'scripts/s3.py', 'scripts/s3_evidence.py',
                 'scripts/s1.py', 'scripts/s1_evidence.py', 'scripts/s2_evidence.py'):
        result[name] = BUNDLE / name
    return result


def snapshot(output: Path) -> None:
    manifest = {}
    for relative, path in inputs().items():
        target = output / 'runner-inputs' / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        manifest[relative] = sha256(target)
    dump(output / 'runner-inputs/manifest.json', manifest)


def source_files() -> dict[str, Path]:
    result = {}
    for path in (BUNDLE / 's3/overlay').rglob('*'):
        if path.is_file():
            result[path.relative_to(BUNDLE / 's3/overlay').as_posix()] = path
    for path in (BUNDLE / 's3/app').rglob('*'):
        if path.is_file():
            result['apps/arceos/s3-async-batch/' + path.relative_to(BUNDLE / 's3/app').as_posix()] = path
    return result


def save_owner(source: Path, output: Path, env: dict, label: str) -> None:
    head = execute(label + '-head', ['git', 'rev-parse', 'HEAD'], output, source, env, 30).strip()
    dump(source.parent / (source.name + '.s3-owner.json'), {
        'base': PROTOCOL['commit'], 'head': head,
        'files': {name: sha256(source / name) for name in source_files()},
    })


def commit_source(source: Path, output: Path, env: dict, label: str, message: str) -> None:
    names = [*source_files(), 'Cargo.lock']
    execute(label + '-stage', ['git', 'add', '--', *names], output, source, env, 30)
    differences = execute(label + '-staged', ['git', 'diff', '--cached', '--name-only'], output, source, env, 30)
    if differences.strip():
        unexpected = set(differences.splitlines()) - set(names)
        if unexpected:
            raise RuntimeError(f'unexpected staged source files were preserved: {unexpected}')
        execute(label + '-commit', ['git', '-c', 'user.name=OS Lab Local',
            '-c', 'user.email=os-lab@localhost', 'commit', '-m', message], output, source, env, 30)
    save_owner(source, output, env, label)


def interrupted_restore(relative: str, target: Path, owner: dict, head: str, output: Path) -> bool:
    """Recognize only the exact restoration of our interrupted quota mutant."""
    if relative != 'fs/ax-block/src/async_budget.rs':
        return False
    needle = 'self.budget.config.dma_bytes - bytes'
    for previous in (BUNDLE / 'results/s3').iterdir():
        checkpoint = previous / 'sensitivity-head.log'
        candidate = previous / 'formatted-files' / relative
        if not checkpoint.is_file() or not candidate.is_file():
            continue
        if checkpoint.read_text(encoding='utf-8').strip() != head or candidate.read_bytes() != target.read_bytes():
            continue
        correct = candidate.read_text(encoding='utf-8')
        if correct.count(needle) != 1:
            continue
        mutant = correct.replace(needle, 'usize::MAX - bytes').encode()
        if hashlib.sha256(mutant).hexdigest() != owner.get('files', {}).get(relative):
            continue
        recovered = output / 'interrupted-restoration' / relative
        recovered.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, recovered)
        dump(output / 'interrupted-restoration.json', dict(status='recognized_exact_runner_restoration',
             previous_evidence=str(previous), head=head, file=relative, sha256=sha256(recovered)))
        return True
    return False


def prepare_source(source: Path, output: Path, env: dict) -> None:
    marker = source.parent / (source.name + '.s3-owner.json')
    if not source.exists():
        source.parent.mkdir(parents=True, exist_ok=True)
        s1_source = source.parent / 'tgoskits-async-io-s1'
        origin = str(s1_source) if (s1_source / '.git').is_dir() else PROTOCOL['repository']
        execute('clone-s3', ['git', 'clone', '--no-checkout', origin, str(source)], output, PROJECT, env)
        execute('checkout-base', ['git', 'checkout', '--detach', PROTOCOL['commit']], output, source, env)
        dump(marker, {'base': PROTOCOL['commit'], 'head': PROTOCOL['commit'], 'files': {}})
    if not marker.is_file():
        raise RuntimeError(f'S3 source has no ownership marker and was preserved: {source}')
    owner = json.loads(marker.read_text())
    head = execute('source-head', ['git', 'rev-parse', 'HEAD'], output, source, env, 30).strip()
    if owner['base'] != PROTOCOL['commit'] or head != owner['head']:
        raise RuntimeError('S3 checkout HEAD changed outside this runner; preserved')
    status = execute('source-status', ['git', 'status', '--porcelain'], output, source, env, 30)
    allowed = {*source_files(), 'Cargo.lock', '.arceos.toml'}
    for row in status.splitlines():
        if row[3:] not in allowed and row[3:] != 'apps/arceos/s3-async-batch/':
            raise RuntimeError('unexpected source edit was preserved: ' + row)
    base_hashes = {}
    for number, (relative, payload) in enumerate(source_files().items()):
        original = execute(f'base-file-{number}', ['git', 'show', PROTOCOL['commit'] + ':' + relative],
                           output, source, env, 30, acceptable_codes=(0, 128))
        metadata = json.loads((output / f'base-file-{number}.command.json').read_text())
        base_bytes = (output / f'base-file-{number}.log').read_bytes() if metadata['exit_code'] == 0 else None
        target = source / relative
        if target.exists() and target.read_bytes() != payload.read_bytes():
            if (sha256(target) != owner.get('files', {}).get(relative) and target.read_bytes() != base_bytes
                    and not interrupted_restore(relative, target, owner, head, output)):
                raise RuntimeError(f'source file differs from both base and owned state; preserved: {target}')
        base_hashes[relative] = sha256(output / f'base-file-{number}.log') if base_bytes is not None else None
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload.read_bytes())
    execute('baseline-lock', ['git', 'show', PROTOCOL['commit'] + ':Cargo.lock'], output, source, env, 30)
    shutil.copy2(output / 'baseline-lock.log', output / 'Cargo.lock.before')
    dump(output / 'source-inputs.json', {'base_commit': PROTOCOL['commit'], 'checkout': str(source),
        'base_file_sha256': base_hashes,
        'input_file_sha256': {relative: sha256(payload) for relative, payload in source_files().items()},
        's1_checkout_modified': False})
    save_owner(source, output, env, 'installed-inputs')


def deterministic_tests(source: Path, output: Path, env: dict) -> None:
    """Demonstrate a deterministic byte-quota regression, then restore."""
    target = source / 'fs/ax-block/src/async_budget.rs'
    correct = target.read_text()
    needle = 'self.budget.config.dma_bytes - bytes'
    if correct.count(needle) != 1:
        raise EvidenceError('quota sensitivity mutation is not unambiguous')
    target.write_text(correct.replace(needle, 'usize::MAX - bytes'))
    try:
        commit_source(source, output, env, 'sensitivity', 'test: bypass shared byte quota for sensitivity check')
        text = execute('std-tests-red', ['cargo', 'xtask', 'test', '--since', PROTOCOL['commit']],
                       output, source, env, acceptable_codes=(0, 1, 101))
        if not re.search(r'test [^\r\n]*' + GROUP_TEST + r' \.\.\. FAILED', text):
            raise EvidenceError('quota sensitivity check did not reach the required failure')
        dump(output / 'sensitivity.json', {'status': 'detected', 'mutation': 'bypass shared byte quota',
             'expected_failed_test': GROUP_TEST, 'log': 'std-tests-red.log'})
    finally:
        target.write_text(correct)
        commit_source(source, output, env, 'restore', 'test: restore shared byte quota')
    text = execute('std-tests', ['cargo', 'xtask', 'test', '--since', PROTOCOL['commit']], output, source, env)
    dump(output / 'std-tests.validation.json', validate_std_tests(text))


def run_linux(output: Path) -> None:
    import fcntl
    directory = Path.home() / 'os-env'
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / 'tgoskits-async-io-s3.run.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('another S3 runner is active; its checkout was preserved') from error
        _run_linux(output)


def _run_linux(output: Path) -> None:
    common.bootstrap_linux(output)
    common.prepare_cross_compiler(output)
    source = Path.home() / 'os-env/tgoskits-async-io-s3'
    env = dict(os.environ, RUSTUP_TOOLCHAIN=PROTOCOL['toolchain'], CARGO_BUILD_JOBS='2',
               CARGO_TARGET_DIR=str(source.parent / 'tgoskits-s1-target'),
               LC_ALL='C', CARGO_TERM_COLOR='never', RUST_BACKTRACE='1')
    dump(output / 'build-environment.json', {
        'toolchain': env['RUSTUP_TOOLCHAIN'], 'jobs': env['CARGO_BUILD_JOBS'],
        'inherited_axtest_flag': 'axtest' in (env.get('RUSTFLAGS', '') + env.get('CARGO_ENCODED_RUSTFLAGS', '')),
        'application_reports_actual_cfg_axtest': True,
    })
    install_env = dict(env)
    install_env.pop('RUSTUP_TOOLCHAIN')
    execute('rustup-install', ['rustup', 'toolchain', 'install', PROTOCOL['toolchain'],
        '--profile', 'minimal', '--component', 'rust-src,llvm-tools,rustfmt,clippy',
        '--target', PROTOCOL['target']], output, Path.home(), install_env)
    sysroot = execute('rust-sysroot', ['rustc', '--print', 'sysroot'], output, PROJECT, env, 30).strip()
    env['PATH'] = str(Path(sysroot) / 'lib/rustlib' / (platform.machine() + '-unknown-linux-gnu') / 'bin') + os.pathsep + env['PATH']
    qemu = '/usr/bin/qemu-system-riscv64'
    execute('qemu-version', [qemu, '--version'], output, PROJECT, env, 30)
    execute('rustc-version', ['rustc', '-Vv'], output, PROJECT, env, 30)
    trace_help = execute('qemu-trace-events', [qemu, '-trace', 'help'], output, PROJECT, env, 30)
    events = [name for name in ('pci_nvme_irq_msix', 'pci_nvme_irq_pin') if re.search(r'^' + name + r'\b', trace_help, re.M)]
    if not events:
        raise EvidenceError('no supported raised NVMe IRQ trace event')
    prepare_source(source, output, env)
    execute('format', ['cargo', 'fmt', '--package', 'ax-block', '--package', 'dma-api', '--package', 'axklib', '--package', PROTOCOL['package']], output, source, env)
    for relative in source_files():
        target = output / 'formatted-files' / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / relative, target)
    save_owner(source, output, env, 'formatted')
    execute('clippy-block', ['cargo', 'xtask', 'clippy', '--package', 'ax-block'], output, source, env)
    execute('clippy-dma', ['cargo', 'xtask', 'clippy', '--package', 'dma-api'], output, source, env)
    execute('clippy-allocator', ['cargo', 'xtask', 'clippy', '--package', 'axklib'], output, source, env)
    execute('clippy-app', ['cargo', 'xtask', 'clippy', '--package', PROTOCOL['package']], output, source, env)
    commit_source(source, output, env, 'implementation', 'feat(ax-block): add authorized asynchronous batches')
    deterministic_tests(source, output, env)
    patch = execute('implementation-patch', ['git', 'diff', '--binary', PROTOCOL['commit'], '--', *source_files()], output, source, env, 30)
    (output / 'implementation.patch').write_text(patch)
    (output / 'build.toml').write_text('features = []\nlog = "Warn"\nmax_cpu_num = 1\n'
        'target = "riscv64gc-unknown-none-elf"\n[runtime]\ntask_stack_size = 0x40000\nscheduler_tick_ms = 5\n')
    wrappers = output / 'bin'
    wrappers.mkdir()
    wrapper = wrappers / 'qemu-system-riscv64'
    wrapper.write_text('#!/bin/sh\nexec ' + shlex.join([sys.executable, str(Path(__file__).resolve()), 'qemu-proxy', qemu]) + ' "$@"\n')
    wrapper.chmod(0o755)
    env['PATH'] = str(wrappers) + os.pathsep + env['PATH']
    common_args = ['--package', PROTOCOL['package'], '--target', PROTOCOL['target'], '--smp', '1', '--config', str(output / 'build.toml')]
    execute('app-build', ['cargo', 'xtask', 'arceos', 'build', *common_args], output, source, env)
    runs = []
    for number in range(1, PROTOCOL['repetitions'] + 1):
        root, data = common.create_disks(output / f'images-{number}', output, env)
        trace = output / f'qemu-{number}.trace'
        config = output / f'qemu-{number}.toml'
        record = output / f'qemu-{number}.resources.json'
        common.write_qemu(config, root, data, trace, events, 'S3_PASS')
        config.write_text(config.read_text().replace('S1_FAIL', 'S3_FAIL'))
        text = execute(f'run-{number}', ['cargo', 'xtask', 'arceos', 'qemu', *common_args, '--qemu-config', str(config)],
                       output, source, dict(env, S1_QEMU_RECORD=str(record)))
        evidence = validate_s3_log(text, trace.read_text(), PROTOCOL)
        resources = json.loads(record.read_text())
        validate_qemu_record(resources, PROTOCOL)
        evidence.update(qemu=resources, host_readback=verify_data_image(data, PROTOCOL), stress_readback=verify_stress_image(data))
        dump(output / f'run-{number}.validation.json', evidence)
        runs.append(evidence)
        print(f'[run-{number}] accepted: authorized batches, same-executor progress, data and IRQ', flush=True)
    identities = {json.dumps({k: v['sha256'] for k, v in run['qemu']['boot_artifacts'].items()}, sort_keys=True) for run in runs}
    if len(identities) != 1:
        raise EvidenceError('QEMU rounds used different boot artifacts')
    status = execute('final-source-status', ['git', 'status', '--porcelain'], output, source, env, 30)
    unexpected = [row for row in status.splitlines() if row[3:] not in ('Cargo.lock', '.arceos.toml')]
    if unexpected:
        raise EvidenceError('source changed after validation: ' + repr(unexpected))
    shutil.copy2(source / 'Cargo.lock', output / 'Cargo.lock.after')
    import tomllib
    locks = [tomllib.loads((output / name).read_text()) for name in ('Cargo.lock.before', 'Cargo.lock.after')]
    key = lambda p: (p['name'], p['version'], p.get('source', 'workspace'))
    before = {key(p): p for p in locks[0]['package']}
    after = {key(p): p for p in locks[1]['package']}
    if any(after.get(k) != p for k, p in before.items()):
        raise EvidenceError('an original locked package entry changed')
    execute('disk-usage', ['du', '-sk', str(source), env['CARGO_TARGET_DIR'], str(Path.home() / 'os-env/tgoskits-s1-tools')], output, source, env)
    dump(output / 'environment-after.json', common.inventory())
    dump(output / 'acceptance.json', dict(status='passed', stage='S3', protocol=PROTOCOL, runs=runs,
        base_commit=PROTOCOL['commit'], patch_sha256=sha256(output / 'implementation.patch'),
        original_locked_entries_unchanged=len(before),
        note='S3 bounded DMA and window correctness evidence; S4 performance comparison remains separate'))


def watch(wsl_user: str | None) -> int:
    """Repeat only this fixed S3 pipeline after a failed run's inputs change."""
    def signature() -> tuple:
        return tuple((name, sha256(path)) for name, path in sorted(inputs().items()))
    for attempt in range(1, 11):
        before = signature()
        command = [sys.executable, str(Path(__file__).resolve()), 'run']
        if wsl_user:
            command += ['--wsl-user', wsl_user]
        print(f'[watch] S3 attempt {attempt}/10', flush=True)
        code = subprocess.run(command, cwd=PROJECT, check=False).returncode
        if code == 0:
            if signature() == before:
                return 0
            print('[watch] S3 passed its snapshot; newer inputs require another complete run.', flush=True)
            continue
        print('[watch] S3 failed; waiting up to 30 minutes for corrected S3 input files. Ctrl+C stops.', flush=True)
        deadline = time.monotonic() + 1800
        while time.monotonic() < deadline:
            current = signature()
            if current != before:
                time.sleep(3)
                if signature() == current:
                    break
            time.sleep(1)
        else:
            return code
    return 1


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == 'qemu-proxy':
        return common.qemu_proxy(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('run', 'watch'))
    parser.add_argument('--wsl-user')
    args = parser.parse_args()
    if args.action == 'watch':
        return watch(args.wsl_user)
    stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
    output = BUNDLE / 'results/s3' / stamp
    output.mkdir(parents=True, exist_ok=False)
    try:
        snapshot(output)
        if os.name == 'nt':
            path = Path(__file__).resolve()
            linux = '/mnt/' + path.drive[0].lower() + path.as_posix()[2:]
            command = ['wsl.exe', '-d', 'Debian']
            if args.wsl_user:
                command += ['--user', args.wsl_user]
            shell = 'if [ -f "$HOME/.cargo/env" ]; then . "$HOME/.cargo/env"; fi; exec ' + shlex.join(['python3', linux, 'run'])
            execute('wsl-run', [*command, '--exec', 'bash', '-lc', shell], output, PROJECT, timeout=14400)
        else:
            run_linux(output)
    except (RuntimeError, OSError, EvidenceError) as error:
        dump(output / 'status.json', dict(status='blocked_or_failed', actual_acceptance=False, error=str(error)))
        print(f'S3 NOT ACCEPTED: {error}\nEvidence: {output}', file=sys.stderr, flush=True)
        return 1
    print(f'Evidence: {output}', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
