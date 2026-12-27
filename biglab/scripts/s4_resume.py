"""Resume interrupted S4 boots only when measured inputs and binaries still match."""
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
import sys

import s4
from s1_evidence import EvidenceError, sha256, validate_qemu_record
from s4_evidence import validate_log, verify_image


def matrix() -> list[tuple[int, int, int]]:
    return [(phase, rep, backend) for phase, count in ((0, 1), (1, 3), (2, 5))
            for rep in range(1, count + 1)
            for backend in ((0, 1) if rep % 2 else (1, 0))]


def check_inputs(output: Path) -> None:
    manifest = json.loads((output/'runner-inputs/manifest.json').read_text(encoding='utf-8'))
    current = s4.inputs()
    if set(current) != set(manifest):
        raise EvidenceError('S4 input file set changed; start a fresh full run')
    for name, digest in manifest.items():
        if sha256(current[name]) != digest or sha256(output/'runner-inputs'/name) != digest:
            raise EvidenceError('S4 input changed or snapshot corrupted: '+name)


def completed(directory: Path, phase: int, rep: int, backend: int) -> dict | None:
    """Only whole, independently checked boots count; partial cases never do."""
    if not (directory/'validation.json').is_file():
        return None
    saved = json.loads((directory/'validation.json').read_text(encoding='utf-8'))
    command = json.loads((directory/'run.command.json').read_text(encoding='utf-8'))
    digest = sha256(directory/'run.log')
    if command.get('exit_code') != 0 or command.get('log_sha256') != digest or saved.get('log_sha256') != digest:
        raise EvidenceError('completed boot command/log was modified: '+str(directory))
    text = (directory/'run.log').read_text(encoding='utf-8')
    if validate_log(text, phase, rep, backend) != saved['rows']:
        raise EvidenceError('completed boot observations differ: '+str(directory))
    resources = json.loads((directory/'qemu.resources.json').read_text(encoding='utf-8'))
    validate_qemu_record(resources, s4.PROTOCOL)
    if resources != saved['qemu']:
        raise EvidenceError('completed boot resource evidence differs')
    if phase and '-trace' in resources['argv']:
        raise EvidenceError('performance boot enabled IRQ tracing')
    if phase == 0:
        events = len(re.findall(r'pci_nvme_irq_(?:msix|pin)\b', (directory/'irq.trace').read_text()))
        if not events or events != saved['irq_trace_events']:
            raise EvidenceError('diagnostic IRQ evidence differs')
    if verify_image(directory/'images-data/s1-data.img', phase, rep, backend) != saved['readback']:
        raise EvidenceError('completed boot image differs')
    return saved


def archive_partial(output: Path, directory: Path, stamp: str) -> Path:
    """Preserve interrupted logs outside the accepted evidence tree."""
    base = (s4.BUNDLE/'results/s4').resolve()
    output, directory = output.resolve(), directory.resolve()
    if output.parent != base or directory.parent != output or not directory.name.startswith('phase-'):
        raise EvidenceError('refusing archive outside the explicit S4 run')
    target = base/(output.name+'-interrupted')/stamp/directory.name
    if target.exists() or not target.resolve().is_relative_to(base):
        raise EvidenceError('invalid or existing interrupted-boot archive')
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(directory), str(target))
    return target


def resume_linux(output: Path, journal: Path) -> None:
    import fcntl
    output = output.resolve()
    if output.parent != (s4.BUNDLE/'results/s4').resolve():
        raise EvidenceError('resume requires an existing S4 evidence directory')
    if (output/'acceptance.json').exists():
        raise EvidenceError('run already collected; use s4_review.py instead')
    home = Path.home()/'os-env'
    with (home/'tgoskits-async-io-s4.run.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check_inputs(output)
        env = dict(os.environ, RUSTUP_TOOLCHAIN=s4.PROTOCOL['toolchain'], CARGO_BUILD_JOBS='2',
                   LC_ALL='C', CARGO_TERM_COLOR='never', RUST_BACKTRACE='1', S4_RUNNER_SCHEMA='2')
        cargo_home = Path(os.environ.get('CARGO_HOME', str(Path.home()/'.cargo')))
        env['PATH'] = os.pathsep.join([str(cargo_home/'bin'),
            str(home/'tgoskits-s1-tools/riscv64-linux-musl-cross/bin'),
            '/opt/riscv64-linux-musl-cross/bin', '/usr/sbin', '/sbin', env.get('PATH', '')])
        sysroot = s4.execute('sysroot', ['rustc', '--print', 'sysroot'], journal, s4.PROJECT, env, 30).strip()
        env['PATH'] = str(Path(sysroot)/'lib/rustlib'/(platform.machine()+'-unknown-linux-gnu')/'bin')+os.pathsep+env['PATH']
        for label, argv in [('rustc-version', ['rustc', '-Vv']),
                            ('qemu-version', ['/usr/bin/qemu-system-riscv64', '--version'])]:
            observed = s4.execute(label, argv, journal, s4.PROJECT, env, 30)
            if observed != (output/(label+'.log')).read_text(encoding='utf-8'):
                raise EvidenceError('tool version differs from original run: '+label)
        wrapper = output/'bin/qemu-system-riscv64'
        expected_wrapper = ('#!/bin/sh\nexec '+shlex.join([sys.executable, str(Path(s4.__file__).resolve()),
                            'qemu-proxy', '/usr/bin/qemu-system-riscv64'])+' "$@"\n').encode()
        if wrapper.read_bytes() != expected_wrapper:
            raise EvidenceError('original QEMU recording wrapper differs')
        env['PATH'] = str(wrapper.parent)+os.pathsep+env['PATH']
        environments = json.loads((output/'build-environments.json').read_text(encoding='utf-8'))
        sources = {}
        for backend in (0, 1):
            evidence = output/f'backend-{backend}'
            metadata = json.loads((evidence/'source.json').read_text(encoding='utf-8'))
            source = Path(metadata['checkout'])
            owner = json.loads((source.parent/(source.name+'.s4-owner.json')).read_text(encoding='utf-8'))
            head = s4.execute(f'head-{backend}', ['git', 'rev-parse', 'HEAD'], journal, source, env, 30).strip()
            if head != owner['head'] or owner['files'] != metadata['files']:
                raise EvidenceError('live checkout identity differs from its tested ownership record')
            for name, digest in metadata['files'].items():
                if sha256(source/name) != digest:
                    raise EvidenceError('live tested source changed: '+name)
            if (source/'Cargo.lock').read_bytes() != (evidence/'Cargo.lock.after').read_bytes():
                raise EvidenceError('live lockfile changed')
            status = s4.execute(f'status-{backend}', ['git', 'status', '--porcelain'], journal, source, env, 30)
            if any(row[3:] not in ('Cargo.lock', '.arceos.toml') for row in status.splitlines()):
                raise EvidenceError('unexpected live source changes')
            core = s4.execute(f'core-diff-{backend}', ['git', 'diff',
                s4.PROTOCOL['s3_checkpoint'] if backend else s4.PROTOCOL['commit'], '--',
                'fs/ax-block', 'memory/dma-api', 'components/axklib', 'components/ax-task', 'os/arceos'],
                journal, source, env, 30)
            if core.strip():
                raise EvidenceError('frozen production core changed')
            args = ['--package', s4.PROTOCOL['package'], '--target', s4.PROTOCOL['target'],
                    '--smp', '1', '--config', str(evidence/'build.toml')]
            sources[backend] = source, args, dict(env, CARGO_TARGET_DIR=environments[str(backend)]['target_dir'])
        runs, identities, reused = {}, {}, []
        for phase, rep, backend in matrix():
            label = f'phase-{phase}-rep-{rep}-backend-{backend}'
            run = completed(output/label, phase, rep, backend)
            if run is not None:
                identity = {k: v['sha256'] for k, v in run['qemu']['boot_artifacts'].items()}
                if backend in identities and identities[backend] != identity:
                    raise EvidenceError('saved backend binary identities differ')
                identities[backend] = identity
                runs[(phase, rep, backend)] = run
                reused.append(label)
                print('[resume] verified '+label, flush=True)
        if set(identities) != {0, 1}:
            raise EvidenceError('resume requires a successful original boot of each backend')
        for backend in (0, 1):
            reference = next(r for r in runs.values() if r['backend'] == backend)
            for item in reference['qemu']['boot_artifacts'].values():
                if sha256(Path(item['path'])) != item['sha256']:
                    raise EvidenceError('existing boot artifact changed; start a fresh full run')
        events = [n for n in ('pci_nvme_irq_msix', 'pci_nvme_irq_pin')
                  if re.search(r'^'+n+r'\b', (output/'trace-events.log').read_text(), re.M)]
        plan = dict(status='running', evidence=output.relative_to(s4.BUNDLE).as_posix(),
                    reused=reused, rerun=[], archived=[], started_utc=dt.datetime.now(dt.timezone.utc).isoformat(),
                    driver_sha256=sha256(journal/'s4_resume.py'),
                    original_manifest_sha256=sha256(output/'runner-inputs/manifest.json'),
                    boot_artifact_sha256={str(k): v for k, v in identities.items()})
        s4.dump(journal/'resume.json', plan)
        for phase, rep, backend in matrix():
            if (phase, rep, backend) in runs:
                continue
            label = f'phase-{phase}-rep-{rep}-backend-{backend}'
            directory = output/label
            if directory.exists():
                archived = archive_partial(output, directory, journal.name)
                plan['archived'].append(archived.relative_to(s4.BUNDLE).as_posix())
                s4.dump(journal/'resume.json', plan)
            source, args, backend_env = sources[backend]
            run = s4.run_measurement(directory, source, args, backend_env, phase, rep, backend, events)
            identity = {k: v['sha256'] for k, v in run['qemu']['boot_artifacts'].items()}
            if identity != identities[backend]:
                raise EvidenceError('resumed boot artifacts differ from original boots')
            runs[(phase, rep, backend)] = run
            plan['rerun'].append(label)
            s4.dump(journal/'resume.json', plan)
        check_inputs(output)
        # Recheck live source bytes after xtask, which may perform a cached build.
        for backend, (source, _, _) in sources.items():
            metadata = json.loads((output/f'backend-{backend}/source.json').read_text())
            if any(sha256(source/name) != digest for name, digest in metadata['files'].items()):
                raise EvidenceError('live source changed during resumed measurement')
        s4.dump(output/'environment.json', s4.common.inventory())
        plan['status'] = 'passed'
        plan['finished_utc'] = dt.datetime.now(dt.timezone.utc).isoformat()
        s4.dump(journal/'resume.json', plan)
        s4.dump(output/'acceptance.json', dict(status='passed', stage='S4', protocol=s4.PROTOCOL,
            runs=[runs[key] for key in matrix()],
            resume=dict(journal=journal.relative_to(s4.BUNDLE).as_posix(), sha256=sha256(journal/'resume.json')),
            note='Collection resumed after interruption with unchanged inputs and identical boot artifacts; final independent review remains required.'))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('evidence', type=Path)
    parser.add_argument('--wsl-user')
    args = parser.parse_args()
    journal = s4.BUNDLE/'results/s4-resume'/dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
    journal.mkdir(parents=True)
    shutil.copy2(__file__, journal/'s4_resume.py')
    try:
        check_inputs(args.evidence)
        if os.name == 'nt':
            def linux(path):
                path = Path(path).resolve()
                return '/mnt/'+path.drive[0].lower()+path.as_posix()[2:]
            command = ['python3', linux(__file__), linux(args.evidence)]
            shell = 'if [ -f "$HOME/.cargo/env" ]; then . "$HOME/.cargo/env"; fi; exec '+shlex.join(command)
            argv = ['wsl.exe', '-d', 'Debian']+(['--user', args.wsl_user] if args.wsl_user else [])
            s4.execute('wsl-resume', [*argv, '--exec', 'bash', '-lc', shell], journal, s4.PROJECT, timeout=14400)
        else:
            resume_linux(args.evidence, journal)
    except (OSError, RuntimeError, ValueError, EvidenceError) as error:
        s4.dump(journal/'status.json', dict(status='failed_or_blocked', actual_acceptance=False, error=str(error)))
        print(f'S4 RESUME NOT ACCEPTED: {error}\nEvidence: {journal}', file=sys.stderr, flush=True)
        return 1
    print(f'Resume evidence: {journal}', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
