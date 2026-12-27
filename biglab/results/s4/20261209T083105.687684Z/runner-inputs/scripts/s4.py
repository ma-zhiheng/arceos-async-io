"""Build S4 matched backends and retain diagnostic, screening and confirmation evidence."""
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

import s1 as common
from s1_evidence import EvidenceError, sha256, validate_qemu_record
from s3_evidence import validate_locked_entries
from s4_evidence import HEADER, START, LENGTH, HISTOGRAM_TEST, pattern_chunk, validate_log, verify_image

BUNDLE, PROJECT = common.BUNDLE, common.PROJECT
PROTOCOL = json.loads((BUNDLE/'s4/protocol.json').read_text(encoding='utf-8'))
common.PROTOCOL = PROTOCOL
dump, execute = common.dump, common.execute


def course_event(command: list[str], cwd: Path, code: int, elapsed: float) -> None:
    adapter = PROJECT/'.ai/course-tools/.course-monitor/ai-ingest.py'
    event = dict(type='ai_command_result',tool='codex-s4-runner',cwd=str(PROJECT),
        command=shlex.join(command),exit_code=code,duration_ms=round(elapsed*1000),
        reason='S4 fixed measurement; actual subprocess cwd: '+str(cwd))
    subprocess.run([sys.executable,str(adapter)],cwd=PROJECT,
        input=json.dumps(event,ensure_ascii=False).encode(),stdout=subprocess.DEVNULL,check=True)


common.course_event = course_event


def inputs() -> dict[str, Path]:
    result = {}
    for directory in ('s3/overlay', 's3/app', 's4/overlay', 's4/app', 's4/metrics'):
        for path in (BUNDLE/directory).rglob('*'):
            if path.is_file():
                result[path.relative_to(BUNDLE).as_posix()] = path
    for name in ('s4/protocol.json', 'scripts/s4.py', 'scripts/s4_evidence.py', 'scripts/s1.py',
                 'scripts/s1_evidence.py', 'scripts/s3_evidence.py', 'scripts/s2_evidence.py'):
        result[name] = BUNDLE/name
    return result


def source_files(backend: int) -> dict[str, bytes]:
    result = {}
    groups = [('s4/overlay',''), ('s4/app','apps/arceos/s4-window-bench/'),
              ('s4/metrics','components/s4-bench-metrics/')]
    if backend:
        groups = [('s3/overlay',''), ('s3/app','apps/arceos/s3-async-batch/'), *groups]
    for directory, prefix in groups:
        for path in (BUNDLE/directory).rglob('*'):
            if path.is_file():
                result[prefix+path.relative_to(BUNDLE/directory).as_posix()] = path.read_bytes()
    manifest = 'apps/arceos/s4-window-bench/Cargo.toml'
    if not backend:
        result[manifest] = result[manifest].replace(b'bounded = ["arceos", "ax-block/async-io"]\n', b'').replace(
            b"['cfg(axtest)']", b"['cfg(axtest)', 'cfg(feature, values(\"bounded\"))']")
    csv = 'scripts/test/std_crates.csv'
    if csv in result:
        result[csv] += b's4-bench-metrics\n'
    return result


def save_owner(source: Path, payload: dict[str, bytes]) -> None:
    head = subprocess.check_output(['git','rev-parse','HEAD'],cwd=source,text=True).strip()
    dump(source.parent/(source.name+'.s4-owner.json'), dict(head=head,
         files={name:sha256(source/name) for name in payload}))


def commit(source: Path, payload: dict, output: Path, env: dict, label: str) -> None:
    execute(label+'-stage',['git','add','--',*payload,'Cargo.lock'],output,source,env,30)
    staged = execute(label+'-staged',['git','diff','--cached','--name-only'],output,source,env,30)
    if set(staged.splitlines()) - {*payload,'Cargo.lock'}:
        raise EvidenceError('unexpected staged files; preserved')
    if staged.strip():
        execute(label+'-commit',['git','-c','user.name=OS Lab Local','-c','user.email=os-lab@localhost',
            'commit','-m','bench: fixed S4 matched-work measurement'],output,source,env,30)
    save_owner(source,payload)


def prepare(source: Path, backend: int, output: Path, env: dict) -> dict:
    payload = source_files(backend)
    seed = PROTOCOL['s3_checkpoint'] if backend else PROTOCOL['commit']
    if not source.exists():
        parent = source.parent/('tgoskits-async-io-s3' if backend else 'tgoskits-async-io-s1')
        execute('clone',['git','clone','--shared','--no-checkout',str(parent),str(source)],output,PROJECT,env)
        execute('checkout',['git','checkout','--detach',seed],output,source,env,30)
        dump(source.parent/(source.name+'.s4-owner.json'),dict(head=seed,files={}))
    marker = source.parent/(source.name+'.s4-owner.json')
    if not marker.is_file():
        raise EvidenceError('existing checkout without S4 ownership marker; preserved')
    owner = json.loads(marker.read_text(encoding='utf-8'))
    head = execute('head',['git','rev-parse','HEAD'],output,source,env,30).strip()
    if head != owner['head']:
        raise EvidenceError('S4 checkout HEAD changed externally; preserved')
    status = execute('status',['git','status','--porcelain'],output,source,env,30)
    for row in status.splitlines():
        name = row[3:]
        if name not in {*payload,'Cargo.lock','.arceos.toml'} and not any(p.startswith(name) for p in payload if name.endswith('/')):
            raise EvidenceError('unexpected S4 edit; preserved: '+row)
    for number,(name,content) in enumerate(payload.items()):
        original = execute(f'base-{number}',['git','show',seed+':'+name],output,source,env,30,acceptable_codes=(0,128))
        metadata = json.loads((output/f'base-{number}.command.json').read_text(encoding='utf-8'))
        base_bytes = (output/f'base-{number}.log').read_bytes() if metadata['exit_code'] == 0 else None
        if backend:
            execute(f'upstream-{number}',['git','show',PROTOCOL['commit']+':'+name],output,source,env,30,acceptable_codes=(0,128))
            upstream_meta = json.loads((output/f'upstream-{number}.command.json').read_text(encoding='utf-8'))
            upstream_bytes = (output/f'upstream-{number}.log').read_bytes() if upstream_meta['exit_code'] == 0 else None
        else:
            upstream_bytes = base_bytes
        if upstream_bytes is not None:
            upstream_file = output/'upstream-files'/name
            upstream_file.parent.mkdir(parents=True,exist_ok=True)
            upstream_file.write_bytes(upstream_bytes)
        target = source/name
        if target.exists() and target.read_bytes() not in (content,base_bytes) and sha256(target) != owner['files'].get(name):
            raise EvidenceError('unrecognized source content; preserved: '+name)
        target.parent.mkdir(parents=True,exist_ok=True)
        target.write_bytes(content)
    save_owner(source,payload)
    execute('lock-before',['git','show',PROTOCOL['commit']+':Cargo.lock'],output,source,env,30)
    shutil.copy2(output/'lock-before.log',output/'Cargo.lock.before')
    return payload


def validate_lock(source: Path, output: Path, backend: int) -> dict:
    import tomllib
    shutil.copy2(source/'Cargo.lock',output/'Cargo.lock.after')
    locks = [tomllib.loads((output/name).read_text(encoding='utf-8')) for name in ('Cargo.lock.before','Cargo.lock.after')]
    key = lambda p:(p['name'],p['version'],p.get('source','workspace'))
    before,after = [{key(p):p for p in lock['package']} for lock in locks]
    result = validate_locked_entries(before,after)
    if not backend and result['intentional_locked_entry_changes']:
        raise EvidenceError('G0 original dependency graph changed')
    added = [p['name'] for k,p in after.items() if k not in before]
    if set(added) != ({'arceos-s3-bounded-io','arceos-s4-window-bench','s4-bench-metrics'} if backend else {'arceos-s4-window-bench','s4-bench-metrics'}):
        raise EvidenceError('unexpected new locked packages: '+repr(added))
    return dict(**result,added=added)


def build_backend(backend: int, output: Path, env: dict) -> tuple[Path,list[str],dict]:
    output.mkdir()
    source = Path.home()/'os-env'/('tgoskits-async-io-s4' if backend else 'tgoskits-async-io-s4-g0')
    payload = prepare(source,backend,output,env)
    try:
        execute('format',['cargo','fmt','--package','s4-bench-metrics','--package',PROTOCOL['package']],output,source,env)
    finally:
        save_owner(source,payload)
    for name in payload:
        target = output/'formatted-files'/name
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(source/name,target)
    execute('clippy-metrics',['cargo','xtask','clippy','--package','s4-bench-metrics'],output,source,env)
    execute('clippy-app',['cargo','xtask','clippy','--package',PROTOCOL['package']],output,source,env)
    commit(source,payload,output,env,'implementation')
    if backend:
        metric = source/'components/s4-bench-metrics/src/lib.rs'
        correct = metric.read_bytes()
        needle = b'(self.count * percent).div_ceil(100)'
        if correct.count(needle) != 1:
            raise EvidenceError('ambiguous histogram sensitivity mutation')
        metric.write_bytes(correct.replace(needle,b'self.count'))
        try:
            commit(source,payload,output,env,'mutant')
            red = execute('tests-red',['cargo','xtask','test','--since',PROTOCOL['s3_checkpoint']],output,source,env,acceptable_codes=(0,1,101))
            if not re.search(r'test [^\r\n]*'+HISTOGRAM_TEST+r' \.\.\. FAILED',red):
                raise EvidenceError('histogram rank mutation did not fail its behavioral test')
        finally:
            metric.write_bytes(correct)
            commit(source,payload,output,env,'restore')
        green = execute('tests',['cargo','xtask','test','--since',PROTOCOL['s3_checkpoint']],output,source,env)
        if 'ok: s4-bench-metrics' not in green or not re.search(r'test [^\r\n]*'+HISTOGRAM_TEST+r' \.\.\. ok',green):
            raise EvidenceError('histogram host test not discovered/executed')
    patch = execute('patch',['git','diff','--binary',PROTOCOL['commit'],'--',*payload],output,source,env,30)
    (output/'implementation.patch').write_bytes(patch.encode())
    config = output/'build.toml'
    config.write_bytes(('features = '+ ('["bounded"]' if backend else '[]') + '\nlog = "Warn"\nmax_cpu_num = 1\n'
        'target = "riscv64gc-unknown-none-elf"\n[runtime]\ntask_stack_size = 0x40000\nscheduler_tick_ms = 5\n').encode())
    args = ['--package',PROTOCOL['package'],'--target',PROTOCOL['target'],'--smp','1','--config',str(config)]
    execute('build',['cargo','xtask','arceos','build',*args],output,source,env)
    locks = validate_lock(source,output,backend)
    core = execute('core-diff',['git','diff',PROTOCOL['s3_checkpoint'] if backend else PROTOCOL['commit'],
        '--','fs/ax-block','memory/dma-api','components/axklib','components/ax-task','os/arceos'],output,source,env,30)
    if core.strip():
        raise EvidenceError('S4 modified its frozen production core')
    dump(output/'source.json',dict(checkout=str(source),backend=backend,lock=locks,
        files={name:sha256(source/name) for name in payload},patch_sha256=sha256(output/'implementation.patch')))
    return source,args,payload


def run_measurement(output: Path, source: Path, args: list[str], env: dict, phase: int, repetition: int, backend: int, events: list[str], expected_failure: bool = False) -> dict:
    output.mkdir()
    root,data = common.create_disks(output/'images-data',output,env)
    with data.open('r+b') as stream:
        stream.seek(0)
        stream.write(HEADER+f'{phase}{repetition}{backend}'.encode())
        stream.seek(START)
        for offset in range(START,START+LENGTH,1048576):
            stream.write(pattern_chunk(offset))
    trace = output/'irq.trace' if phase == 0 else None
    config = output/'qemu.toml'
    common.write_qemu(config,root,data,trace,events,'S4_PASS')
    config.write_bytes(config.read_bytes().replace(b'timeout = 120',b'timeout = 1200').replace(b'S1_FAIL',b'S4_FAIL'))
    record = output/'qemu.resources.json'
    text = execute('run',['cargo','xtask','arceos','qemu',*args,'--qemu-config',str(config)],output,source,
                   dict(env,S1_QEMU_RECORD=str(record)),timeout=1800,acceptable_codes=(1,101) if expected_failure else (0,))
    if expected_failure:
        if 'S4_FAIL immediate-retirement-check mutant' not in text:
            raise EvidenceError('controlled retirement mutation did not fail at its required observation')
        resources = json.loads(record.read_text(encoding='utf-8'))
        validate_qemu_record(resources,PROTOCOL)
        result = dict(status='detected',mutation='reject retained resources immediately',qemu=resources,log_sha256=sha256(output/'run.log'))
        dump(output/'validation.json',result)
        return result
    rows = validate_log(text,phase,repetition,backend)
    resources = json.loads(record.read_text(encoding='utf-8'))
    validate_qemu_record(resources,PROTOCOL)
    irq = len(re.findall(r'pci_nvme_irq_(?:msix|pin)\b',trace.read_text())) if trace else None
    if phase == 0 and not irq:
        raise EvidenceError('diagnostic boot did not raise a native NVMe IRQ')
    result = dict(phase=phase,repetition=repetition,backend=backend,rows=rows,qemu=resources,
        irq_trace_events=irq,readback=verify_image(data,phase,repetition,backend),log_sha256=sha256(output/'run.log'))
    dump(output/'validation.json',result)
    print(f'[S4] accepted phase={phase} repetition={repetition} backend={backend} cases={len(rows)}',flush=True)
    return result


def run_linux(output: Path) -> None:
    import fcntl
    directory = Path.home()/'os-env'
    directory.mkdir(exist_ok=True)
    with (directory/'tgoskits-async-io-s4.run.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        common.bootstrap_linux(output)
        common.prepare_cross_compiler(output)
        env = dict(os.environ,RUSTUP_TOOLCHAIN=PROTOCOL['toolchain'],CARGO_BUILD_JOBS='2',LC_ALL='C',
            CARGO_TERM_COLOR='never',RUST_BACKTRACE='1',S4_RUNNER_SCHEMA='2',CARGO_TARGET_DIR=str(directory/'tgoskits-s1-target'))
        sysroot = execute('sysroot',['rustc','--print','sysroot'],output,PROJECT,env,30).strip()
        env['PATH'] = str(Path(sysroot)/'lib/rustlib'/(platform.machine()+'-unknown-linux-gnu')/'bin')+os.pathsep+env['PATH']
        execute('rustc-version',['rustc','-Vv'],output,PROJECT,env,30)
        execute('qemu-version',['/usr/bin/qemu-system-riscv64','--version'],output,PROJECT,env,30)
        trace_help = execute('trace-events',['/usr/bin/qemu-system-riscv64','-trace','help'],output,PROJECT,env,30)
        events = [name for name in ('pci_nvme_irq_msix','pci_nvme_irq_pin') if re.search(r'^'+name+r'\b',trace_help,re.M)]
        if not events:
            raise EvidenceError('native IRQ tracing unavailable')
        wrappers = output/'bin'
        wrappers.mkdir()
        wrapper = wrappers/'qemu-system-riscv64'
        wrapper.write_bytes(('#!/bin/sh\nexec '+shlex.join([sys.executable,str(Path(__file__).resolve()),'qemu-proxy','/usr/bin/qemu-system-riscv64'])+' "$@"\n').encode())
        wrapper.chmod(0o755)
        env['PATH'] = str(wrappers)+os.pathsep+env['PATH']
        # The two source trees deliberately have equal package names/versions
        # but different DMA APIs. Their generated std sysroots and Cargo target
        # fingerprints must never share a target directory.
        backend_envs = {backend:dict(env,CARGO_TARGET_DIR=str(directory/f'tgoskits-s4-target-{backend}')) for backend in (0,1)}
        dump(output/'build-environments.json',{str(k):dict(target_dir=v['CARGO_TARGET_DIR'],jobs=2,toolchain=PROTOCOL['toolchain']) for k,v in backend_envs.items()})
        sources = {backend:build_backend(backend,output/f'backend-{backend}',backend_envs[backend]) for backend in (1,0)}
        # Force a native completed-DMA lease to remain live until the waiter
        # explicitly yields. Immediate-zero rejection must fail deterministically.
        source,args,payload = sources[1]
        target = source/'apps/arceos/s4-window-bench/src/bounded.rs'
        correct = target.read_bytes()
        needle = b'        // Do not confuse completion delivery with final resource retirement.\n'
        if correct.count(needle) != 1:
            raise EvidenceError('ambiguous retirement sensitivity mutation')
        target.write_bytes(correct.replace(needle,needle+b'        if snapshot.dma_bytes != 0 { return Err("immediate-retirement-check mutant".into()); }\n'))
        try:
            commit(source,payload,output,backend_envs[1],'retirement-mutant')
            run_measurement(output/'retirement-negative',source,args,backend_envs[1],0,1,1,events,expected_failure=True)
        finally:
            target.write_bytes(correct)
            commit(source,payload,output,backend_envs[1],'retirement-restore')
        execute('retirement-restored-build',['cargo','xtask','arceos','build',*args],output,source,backend_envs[1])
        frozen = json.loads((output/'runner-inputs/manifest.json').read_text(encoding='utf-8'))
        if any(sha256(path) != frozen[name] for name,path in inputs().items()):
            raise EvidenceError('inputs changed during construction; fixed workflow will restart before measurement')
        runs = []
        for phase,repetitions in ((0,1),(1,3),(2,5)):
            for repetition in range(1,repetitions+1):
                for backend in ((0,1) if repetition%2 else (1,0)):
                    source,args,_ = sources[backend]
                    label = f'phase-{phase}-rep-{repetition}-backend-{backend}'
                    runs.append(run_measurement(output/label,source,args,backend_envs[backend],phase,repetition,backend,events))
        for backend,(source,_,payload) in sources.items():
            status = execute(f'final-status-{backend}',['git','status','--porcelain'],output,source,env,30)
            if any(row[3:] not in ('Cargo.lock','.arceos.toml') for row in status.splitlines()):
                raise EvidenceError('S4 source changed during measurement')
            identities = {r['qemu']['kernel_sha256'] for r in runs if r['backend'] == backend}
            if len(identities) != 1:
                raise EvidenceError('backend binary identity changed across repetitions')
        dump(output/'environment.json',common.inventory())
        dump(output/'acceptance.json',dict(status='passed',stage='S4',protocol=PROTOCOL,runs=runs,
            note='Performance data collected; final independent review and report are separate delivery checks.'))


def snapshot(output: Path) -> None:
    manifest = {}
    for name,path in inputs().items():
        target = output/'runner-inputs'/name
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(path,target)
        manifest[name] = sha256(target)
    dump(output/'runner-inputs/manifest.json',manifest)


def watch(wsl_user: str | None) -> int:
    def signature():
        return tuple((name,sha256(path)) for name,path in sorted(inputs().items()))
    for attempt in range(1,11):
        before = signature()
        argv = [sys.executable,str(Path(__file__).resolve()),'run']
        if wsl_user:
            argv += ['--wsl-user',wsl_user]
        print(f'[watch] S4 attempt {attempt}/10',flush=True)
        code = subprocess.run(argv,cwd=PROJECT,check=False).returncode
        if code == 0 and signature() == before:
            return 0
        if code == 0:
            print('[watch] Inputs changed after this snapshot; repeating fixed S4 workflow.',flush=True)
            continue
        print('[watch] S4 failed; waiting up to 30 minutes for corrected S4 inputs. Ctrl+C stops.',flush=True)
        deadline = time.monotonic()+1800
        while time.monotonic() < deadline:
            if signature() != before:
                time.sleep(3)
                break
            time.sleep(1)
        else:
            return code
    return 1


def main() -> int:
    if len(sys.argv)>1 and sys.argv[1]=='qemu-proxy':
        return common.qemu_proxy(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('run','watch'))
    parser.add_argument('--wsl-user')
    args = parser.parse_args()
    if args.action == 'watch':
        return watch(args.wsl_user)
    output = BUNDLE/'results/s4'/dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
    output.mkdir(parents=True)
    try:
        snapshot(output)
        if os.name == 'nt':
            path = Path(__file__).resolve()
            linux = '/mnt/'+path.drive[0].lower()+path.as_posix()[2:]
            argv = ['wsl.exe','-d','Debian']+(['--user',args.wsl_user] if args.wsl_user else [])
            shell = 'if [ -f "$HOME/.cargo/env" ]; then . "$HOME/.cargo/env"; fi; exec '+shlex.join(['python3',linux,'run'])
            execute('wsl-run',[*argv,'--exec','bash','-lc',shell],output,PROJECT,timeout=14400)
        else:
            run_linux(output)
    except (RuntimeError,OSError,EvidenceError,ValueError) as error:
        dump(output/'status.json',dict(status='failed_or_blocked',actual_acceptance=False,error=str(error)))
        print(f'S4 NOT ACCEPTED: {error}\nEvidence: {output}',file=sys.stderr,flush=True)
        return 1
    print(f'Evidence: {output}',flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
