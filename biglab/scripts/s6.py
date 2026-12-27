"""Rebuild the delivered patch in an isolated checkout and empty target directory."""
from __future__ import annotations
import argparse
import datetime as dt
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

import s5
import s1 as common
from s1_evidence import EvidenceError, sha256, validate_qemu_record, verify_data_image
from s3_evidence import validate_s3_log, validate_std_tests, verify_stress_image
from s5_evidence import CONTROL_TESTS, configuration

BUNDLE, PROJECT = common.BUNDLE, common.PROJECT
S5_EVIDENCE = BUNDLE / 'results/s5/20261209T144009.589404Z'
PROTOCOL = json.loads((BUNDLE / 's5/protocol.json').read_text(encoding='utf-8'))
S3_PROTOCOL = json.loads((BUNDLE / 's3/protocol.json').read_text(encoding='utf-8'))
dump, execute = common.dump, common.execute
ACTIVE_OUTPUT = None


def course_event(command, cwd, code, elapsed):
    event = dict(type='ai_command_result', tool='codex-s6-runner', cwd=str(PROJECT),
        command=shlex.join(command), exit_code=code, duration_ms=round(elapsed * 1000),
        reason='S6 independent rebuild; actual cwd: ' + str(cwd))
    if ACTIVE_OUTPUT:
        with (ACTIVE_OUTPUT / 'process-events.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + '\n')
    adapter = PROJECT / '.ai/course-tools/.course-monitor/ai-ingest.py'
    if adapter.is_file():
        subprocess.run([sys.executable, str(adapter)], cwd=PROJECT,
            input=json.dumps(event, ensure_ascii=False).encode(),
            stdout=subprocess.DEVNULL, check=True)


common.course_event = course_event


def inputs():
    names = ['patches/s5-feedback.patch', 's3/protocol.json', 's5/protocol.json',
        'results/s5/20261209T144009.589404Z/build/source.json',
        'results/s5/20261209T144009.589404Z/build/Cargo.lock.after',
        'results/s5/20261209T144009.589404Z/frozen-config.json']
    names += ['scripts/' + n for n in ('s6.py', 's1.py', 's1_evidence.py',
        's2_evidence.py', 's3_evidence.py', 's4_evidence.py', 's5_evidence.py', 's5.py')]
    return {n: BUNDLE / n for n in names}


def snapshot(output):
    manifest = {}
    for name, path in inputs().items():
        target = output / 'runner-inputs' / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        manifest[name] = sha256(target)
    dump(output / 'runner-inputs/manifest.json', manifest)


def check_inputs(output):
    frozen = json.loads((output / 'runner-inputs/manifest.json').read_text(encoding='utf-8'))
    if frozen != {n: sha256(p) for n, p in inputs().items()}:
        raise EvidenceError('S6 inputs changed; evidence preserved; restart required')


def prepare(output, env, source):
    cache = source.parent / 'tgoskits-async-io-s1'
    bundle = BUNDLE / 's6/upstream.bundle'
    origin = str(bundle if bundle.is_file() else cache if cache.is_dir() else PROTOCOL['repository'])
    if bundle.is_file():
        metadata = json.loads((BUNDLE / 's6/upstream-bundle.json').read_text(encoding='utf-8'))
        if metadata['bundle_sha256'] != sha256(bundle) or metadata['snapshot_boundary'] != [PROTOCOL['commit']]:
            raise EvidenceError('upstream snapshot bundle metadata mismatch')
        execute('clone-init', ['git', 'init', str(source)], output, PROJECT, env)
        execute('clone-unbundle', ['git', 'bundle', 'unbundle', str(bundle)], output, source, env)
        # A Git bundle does not transport shallow boundaries. Recreate the
        # explicitly declared fixed-commit snapshot boundary before checkout.
        (source / '.git/shallow').write_text(PROTOCOL['commit'] + '\n', encoding='ascii')
    else:
        execute('clone', ['git', 'clone', '--no-checkout', origin, str(source)], output, PROJECT, env)
    execute('checkout', ['git', '-c', 'core.autocrlf=false', 'checkout', '--detach', PROTOCOL['commit']], output, source, env)
    if execute('base-status', ['git', 'status', '--porcelain'], output, source, env, 30).strip():
        raise EvidenceError('independent upstream checkout is not clean')
    execute('base-tree', ['git', 'rev-parse', 'HEAD^{tree}'], output, source, env, 30)
    patch = BUNDLE / 'patches/s5-feedback.patch'
    git = ['git', '-c', 'core.autocrlf=false', '-c',
        'core.whitespace=blank-at-eol,blank-at-eof,space-before-tab,cr-at-eol', 'apply']
    execute('patch-check', [*git, '--check', '--whitespace=error', str(patch)], output, source, env, 30)
    execute('patch-apply', [*git, str(patch)], output, source, env, 30)
    expected = json.loads((S5_EVIDENCE / 'build/source.json').read_text(encoding='utf-8'))['files']
    actual = {n: sha256(source / n) for n in expected}
    if actual != expected:
        raise EvidenceError('delivered patch did not reconstruct the 37 tested source files')
    shutil.copy2(S5_EVIDENCE / 'build/Cargo.lock.after', source / 'Cargo.lock')
    dump(output / 'reconstruction.json', dict(base_commit=PROTOCOL['commit'], source=str(source),
        origin=origin, origin_bundle_sha256=sha256(bundle) if bundle.is_file() else None,
        patch_sha256=sha256(patch), files=actual,
        lock_sha256=sha256(source / 'Cargo.lock'), overlays_copied=False))
    execute('stage', ['git', 'add', '--', *expected, 'Cargo.lock'], output, source, env, 30)
    execute('commit', ['git', '-c', 'user.name=OS Lab Local', '-c', 'user.email=os-lab@localhost',
        'commit', '-m', 'S6: reconstruct delivered S5 patch'], output, source, env, 30)
    execute('bundle-ref', ['git', 'update-ref', 'refs/heads/s6-upstream', PROTOCOL['commit']], output, source, env, 30)
    execute('bundle', ['git', 'bundle', 'create', str(output / 'upstream.bundle'), 'refs/heads/s6-upstream'], output, source, env)
    execute('bundle-verify', ['git', 'bundle', 'verify', str(output / 'upstream.bundle')], output, source, env, 30)
    dump(output / 'upstream-bundle.json', dict(bundle_sha256=sha256(output / 'upstream.bundle'),
        snapshot_boundary=[PROTOCOL['commit']],
        scope='Fixed upstream source-tree snapshot with an explicit shallow boundary; not a complete upstream history export.'))
    return expected


def app_args(output, package, stack):
    config = output / (package + '.toml')
    config.write_bytes(('features = []\nlog = "Warn"\nmax_cpu_num = 1\n'
        'target = "riscv64gc-unknown-none-elf"\n[runtime]\n'
        f'task_stack_size = {stack}\nscheduler_tick_ms = 5\n').encode())
    return ['--package', package, '--target', PROTOCOL['target'], '--smp', '1', '--config', str(config)]


def s3_boot(output, source, args, env, events):
    output.mkdir()
    common.PROTOCOL = S3_PROTOCOL
    root, data = common.create_disks(output / 'images-data', output, env)
    trace = output / 'irq.trace'
    qemu = output / 'qemu.toml'
    common.write_qemu(qemu, root, data, trace, events, 'S3_PASS')
    qemu.write_bytes(qemu.read_bytes().replace(b'S1_FAIL', b'S3_FAIL'))
    record = output / 'qemu.resources.json'
    text = execute('run', ['cargo', 'xtask', 'arceos', 'qemu', *args, '--qemu-config', str(qemu)],
        output, source, dict(env, S1_QEMU_RECORD=str(record)), timeout=900)
    derived = validate_s3_log(text, trace.read_text(encoding='utf-8'), S3_PROTOCOL)
    actual = json.loads(record.read_text(encoding='utf-8'))
    validate_qemu_record(actual, S3_PROTOCOL)
    result = dict(**derived, qemu=actual, host_readback=verify_data_image(data, S3_PROTOCOL),
        stress_readback=verify_stress_image(data), log_sha256=sha256(output / 'run.log'))
    dump(output / 'validation.json', result)
    return result


def run_linux(output):
    global ACTIVE_OUTPUT
    ACTIVE_OUTPUT = output
    home = Path.home() / 'os-env'
    home.mkdir(exist_ok=True)
    common.PROTOCOL = PROTOCOL
    common.bootstrap_linux(output)
    common.prepare_cross_compiler(output)
    # Never reuse old source or target directories, including a failed S6 attempt.
    source = home / ('tgoskits-s6-source-' + output.name)
    target = home / ('tgoskits-s6-target-' + output.name)
    if source.exists() or target.exists():
        raise EvidenceError('S6 source/target unexpectedly exists; preserved')
    env = dict(os.environ, RUSTUP_TOOLCHAIN=PROTOCOL['toolchain'], CARGO_BUILD_JOBS='2',
        CARGO_TARGET_DIR=str(target), LC_ALL='C', CARGO_TERM_COLOR='never', RUST_BACKTRACE='1')
    for name in ('RUSTFLAGS', 'CARGO_ENCODED_RUSTFLAGS'):
        env.pop(name, None)
    dump(output / 'build-environment.json', dict(source=str(source), target=str(target),
        target_initially_absent=True, cargo_download_cache_reused=True, sdk_reused=True,
        toolchain=PROTOCOL['toolchain'], jobs=2, axtest_flags_inherited=False))
    sysroot = execute('sysroot', ['rustc', '--print', 'sysroot'], output, PROJECT, env, 30).strip()
    env['PATH'] = str(Path(sysroot) / 'lib/rustlib' / (platform.machine() + '-unknown-linux-gnu') / 'bin') + os.pathsep + env['PATH']
    execute('rustc-version', ['rustc', '-Vv'], output, PROJECT, env, 30)
    execute('qemu-version', ['/usr/bin/qemu-system-riscv64', '--version'], output, PROJECT, env, 30)
    trace_help = execute('trace-events', ['/usr/bin/qemu-system-riscv64', '-trace', 'help'], output, PROJECT, env, 30)
    events = [n for n in ('pci_nvme_irq_msix', 'pci_nvme_irq_pin') if re.search(r'^' + n + r'\b', trace_help, re.M)]
    if not events:
        raise EvidenceError('native IRQ tracing unavailable')
    wrappers = output / 'bin'
    wrappers.mkdir()
    wrapper = wrappers / 'qemu-system-riscv64'
    wrapper.write_bytes(('#!/bin/sh\nexec ' + shlex.join([sys.executable, str(Path(__file__).resolve()),
        'qemu-proxy', '/usr/bin/qemu-system-riscv64']) + ' "$@"\n').encode())
    wrapper.chmod(0o755)
    env['PATH'] = str(wrappers) + os.pathsep + env['PATH']
    expected = prepare(output, env, source)
    packages = ['ax-block', 'dma-api', 'axklib', 'arceos-s3-bounded-io',
        's4-bench-metrics', 's5-window-control', PROTOCOL['package']]
    execute('format', ['cargo', 'fmt', *sum((['--package', n] for n in packages), []), '--check'], output, source, env)
    for package in packages:
        execute('clippy-' + package, ['cargo', 'xtask', 'clippy', '--package', package], output, source, env)
    normal = execute('tests', ['cargo', 'xtask', 'test', '--since', PROTOCOL['commit']], output, source, env)
    validated = validate_std_tests(normal)
    for name in CONTROL_TESTS:
        if not re.search(r'test [^\r\n]*' + name + r' \.\.\. ok', normal):
            raise EvidenceError('controller host test skipped: ' + name)
    for package in ('s4-bench-metrics', 's5-window-control'):
        if 'ok: ' + package not in normal:
            raise EvidenceError('new host package skipped: ' + package)
    dump(output / 'tests.validation.json', dict(**validated,
        passed_executions=sum(map(int, re.findall(r'test result: ok\. (\d+) passed;', normal))),
        controller_tests=len(CONTROL_TESTS)))
    check_inputs(output)
    a3 = app_args(output, 'arceos-s3-bounded-io', '0x40000')
    execute('build-s3', ['cargo', 'xtask', 'arceos', 'build', *a3], output, source, env)
    stress = s3_boot(output / 's3-regression', source, a3, env, events)
    common.PROTOCOL = PROTOCOL
    a5 = app_args(output, PROTOCOL['package'], '0x80000')
    execute('build-s5', ['cargo', 'xtask', 'arceos', 'build', *a5], output, source, env)
    diagnostic = s5.boot(output / 's5-diagnostic', source, a5, env, configuration(0, 1, PROTOCOL), events)
    frozen = json.loads((S5_EVIDENCE / 'frozen-config.json').read_text(encoding='utf-8'))
    evaluation = s5.boot(output / 's5-frozen-smoke', source, a5, env, configuration(2, 1, PROTOCOL, frozen), events)
    check_inputs(output)
    if {n: sha256(source / n) for n in expected} != expected:
        raise EvidenceError('native validation changed reconstructed source bytes')
    if sha256(source / 'Cargo.lock') != sha256(S5_EVIDENCE / 'build/Cargo.lock.after'):
        raise EvidenceError('independent rebuild changed frozen Cargo.lock')
    status = execute('final-status', ['git', 'status', '--porcelain'], output, source, env, 30)
    if any(row[3:] != '.arceos.toml' for row in status.splitlines()):
        raise EvidenceError('unexpected independent source modification: ' + status)
    dump(output / 'environment.json', common.inventory())
    dump(output / 'acceptance.json', dict(status='passed', stage='S6-native',
        independent_source=True, initially_empty_target=True, reconstructed_files=len(expected),
        tests=json.loads((output / 'tests.validation.json').read_text(encoding='utf-8')),
        stress_requests=stress['total']['requests'], diagnostic_phases=len(diagnostic['phases']),
        frozen_smoke_phases=len(evaluation['phases']),
        upstream_bundle_sha256=sha256(output / 'upstream.bundle'),
        note='Fresh correctness/reproduction check only; historical performance data remains S4/S5. Independent review and final delivery still required.'))


def watch(wsl_user):
    def signature():
        watched = inputs()
        for name in ('s6/upstream.bundle', 's6/upstream-bundle.json'):
            if (BUNDLE / name).is_file():
                watched[name] = BUNDLE / name
        return tuple((n, sha256(p)) for n, p in sorted(watched.items()))
    for attempt in range(1, 21):
        before = signature()
        argv = [sys.executable, str(Path(__file__).resolve()), 'run']
        if wsl_user:
            argv += ['--wsl-user', wsl_user]
        print(f'[watch] S6 attempt {attempt}/20', flush=True)
        code = subprocess.run(argv, cwd=PROJECT, check=False).returncode
        if code == 0 and signature() == before:
            return 0
        print('[watch] Preserving S6 evidence; waiting for corrected inputs.', flush=True)
        deadline = time.monotonic() + 7200
        while time.monotonic() < deadline:
            if signature() != before:
                time.sleep(3)
                break
            time.sleep(1)
        else:
            return code or 1
    return 1


def main():
    global ACTIVE_OUTPUT
    if len(sys.argv) > 1 and sys.argv[1] == 'qemu-proxy':
        return common.qemu_proxy(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('run', 'watch'))
    parser.add_argument('--wsl-user')
    args = parser.parse_args()
    if args.action == 'watch':
        return watch(args.wsl_user)
    output = BUNDLE / 'results/s6' / dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
    output.mkdir(parents=True)
    ACTIVE_OUTPUT = output
    try:
        snapshot(output)
        if os.name == 'nt':
            path = Path(__file__).resolve()
            linux = '/mnt/' + path.drive[0].lower() + path.as_posix()[2:]
            shell = 'if [ -f "$HOME/.cargo/env" ]; then . "$HOME/.cargo/env"; fi; exec ' + shlex.join(['python3', linux, 'run'])
            argv = ['wsl.exe', '-d', 'Debian'] + (['--user', args.wsl_user] if args.wsl_user else [])
            execute('wsl-run', [*argv, '--exec', 'bash', '-lc', shell], output, PROJECT, timeout=21600)
        else:
            run_linux(output)
    except (OSError, RuntimeError, ValueError, EvidenceError, subprocess.CalledProcessError) as error:
        dump(output / 'status.json', dict(status='failed_or_blocked', actual_acceptance=False, error=str(error)))
        print(f'S6 NOT ACCEPTED: {error}\nEvidence: {output}', file=sys.stderr, flush=True)
        return 1
    print(f'Evidence: {output}', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
