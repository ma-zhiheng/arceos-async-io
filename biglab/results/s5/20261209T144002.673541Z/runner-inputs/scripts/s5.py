"""Build, calibrate, freeze and evaluate S5 with recorded native evidence."""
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
from s1_evidence import EvidenceError,sha256,validate_qemu_record
from s3_evidence import validate_locked_entries,validate_std_tests
from s4_evidence import START,LENGTH,pattern_chunk
from s5_evidence import CONTROL_TESTS,PRESSURE_TEST,configuration,header,validate_log,verify_image,calibrate

BUNDLE,PROJECT=common.BUNDLE,common.PROJECT
PROTOCOL=json.loads((BUNDLE/'s5/protocol.json').read_text(encoding='utf-8'))
common.PROTOCOL=PROTOCOL
dump,execute=common.dump,common.execute


def course_event(command,cwd,code,elapsed):
    adapter=PROJECT/'.ai/course-tools/.course-monitor/ai-ingest.py'
    event=dict(type='ai_command_result',tool='codex-s5-runner',cwd=str(PROJECT),command=shlex.join(command),
        exit_code=code,duration_ms=round(elapsed*1000),reason='S5 feedback evaluation; actual cwd: '+str(cwd))
    subprocess.run([sys.executable,str(adapter)],cwd=PROJECT,input=json.dumps(event,ensure_ascii=False).encode(),
        stdout=subprocess.DEVNULL,check=True)
common.course_event=course_event


def inputs():
    result={}
    for directory in ('s3/overlay','s3/app','s4/metrics','s5/overlay','s5/app','s5/controller'):
        for path in (BUNDLE/directory).rglob('*'):
            if path.is_file():result[path.relative_to(BUNDLE).as_posix()]=path
    for name in ('s5/protocol.json','scripts/s5.py','scripts/s5_evidence.py','scripts/s1.py',
                 'scripts/s1_evidence.py','scripts/s2_evidence.py','scripts/s3_evidence.py','scripts/s4_evidence.py'):
        result[name]=BUNDLE/name
    return result


def snapshot(output):
    manifest={}
    for name,path in inputs().items():
        target=output/'runner-inputs'/name;target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(path,target);manifest[name]=sha256(target)
    dump(output/'runner-inputs/manifest.json',manifest)


def source_files():
    result={}
    for directory,prefix in [('s3/overlay',''),('s3/app','apps/arceos/s3-async-batch/'),
            ('s4/metrics','components/s4-bench-metrics/'),('s5/overlay',''),
            ('s5/app','apps/arceos/s5-feedback-bench/'),('s5/controller','components/s5-window-control/')]:
        for path in (BUNDLE/directory).rglob('*'):
            if path.is_file():result[prefix+path.relative_to(BUNDLE/directory).as_posix()]=path.read_bytes()
    result['scripts/test/std_crates.csv']+=b's4-bench-metrics\ns5-window-control\n'
    return result


def save_owner(source,payload):
    head=subprocess.check_output(['git','rev-parse','HEAD'],cwd=source,text=True).strip()
    dump(source.parent/(source.name+'.s5-owner.json'),dict(head=head,files={n:sha256(source/n) for n in payload}))


def commit(source,payload,output,env,label):
    execute(label+'-stage',['git','add','--',*payload,'Cargo.lock'],output,source,env,30)
    staged=execute(label+'-staged',['git','diff','--cached','--name-only'],output,source,env,30)
    if set(staged.splitlines())-{*payload,'Cargo.lock'}:raise EvidenceError('unexpected staged S5 files; preserved')
    if staged.strip():
        execute(label+'-commit',['git','-c','user.name=OS Lab Local','-c','user.email=os-lab@localhost',
            'commit','-m','experiment: S5 bounded feedback control'],output,source,env,30)
    save_owner(source,payload)


def prepare(source,output,env):
    seed=PROTOCOL['s3_checkpoint'];payload=source_files()
    if not source.exists():
        execute('clone',['git','clone','--shared','--no-checkout',str(source.parent/'tgoskits-async-io-s3'),str(source)],output,PROJECT,env)
        execute('checkout',['git','checkout','--detach',seed],output,source,env,30)
        dump(source.parent/(source.name+'.s5-owner.json'),dict(head=seed,files={}))
    marker=source.parent/(source.name+'.s5-owner.json')
    if not marker.is_file():raise EvidenceError('existing S5 checkout without ownership marker; preserved')
    owner=json.loads(marker.read_text())
    if execute('head',['git','rev-parse','HEAD'],output,source,env,30).strip()!=owner['head']:
        raise EvidenceError('S5 checkout HEAD changed externally; preserved')
    status=execute('status',['git','status','--porcelain'],output,source,env,30)
    for row in status.splitlines():
        name=row[3:]
        if name not in {*payload,'Cargo.lock','.arceos.toml'} and not any(p.startswith(name) for p in payload if name.endswith('/')):
            raise EvidenceError('unrecognized S5 edit; preserved: '+row)
    for i,(name,content) in enumerate(payload.items()):
        execute(f'base-{i}',['git','show',seed+':'+name],output,source,env,30,acceptable_codes=(0,128))
        record=json.loads((output/f'base-{i}.command.json').read_text())
        before=(output/f'base-{i}.log').read_bytes() if record['exit_code']==0 else None
        execute(f'upstream-{i}',['git','show',PROTOCOL['commit']+':'+name],output,source,env,30,acceptable_codes=(0,128))
        original=json.loads((output/f'upstream-{i}.command.json').read_text())
        if original['exit_code']==0:
            saved=output/'upstream-files'/name;saved.parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(output/f'upstream-{i}.log',saved)
        target=source/name
        if target.exists() and target.read_bytes() not in (content,before) and sha256(target)!=owner['files'].get(name):
            raise EvidenceError('unrecognized source content; preserved: '+name)
        target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(content)
    save_owner(source,payload)
    execute('lock-before',['git','show',PROTOCOL['commit']+':Cargo.lock'],output,source,env,30)
    shutil.copy2(output/'lock-before.log',output/'Cargo.lock.before')
    return payload


def build(source,output,env):
    output.mkdir();payload=prepare(source,output,env)
    try:execute('format',['cargo','fmt','--package','s4-bench-metrics','--package','s5-window-control','--package',PROTOCOL['package']],output,source,env)
    finally:save_owner(source,payload)
    for package,label in [('s4-bench-metrics','metrics'),('s5-window-control','controller'),(PROTOCOL['package'],'app')]:
        execute('clippy-'+label,['cargo','xtask','clippy','--package',package],output,source,env)
    commit(source,payload,output,env,'implementation')
    target=source/'components/s5-window-control/src/lib.rs';correct=target.read_bytes()
    needle=b'if self.bad >= 2 && self.window > 1'
    if correct.count(needle)!=1:raise EvidenceError('ambiguous controller pressure mutation')
    target.write_bytes(correct.replace(needle,b'if false'))
    try:
        commit(source,payload,output,env,'policy-mutant')
        red=execute('tests-red',['cargo','xtask','test','--since',PROTOCOL['s3_checkpoint']],output,source,env,acceptable_codes=(1,101))
        if not re.search(r'test [^\r\n]*'+PRESSURE_TEST+r' \.\.\. FAILED',red):raise EvidenceError('pressure mutation was not caught')
    finally:
        target.write_bytes(correct);commit(source,payload,output,env,'policy-restore')
    green=execute('tests',['cargo','xtask','test','--since',PROTOCOL['commit']],output,source,env)
    validate_std_tests(green)
    for name in CONTROL_TESTS:
        if not re.search(r'test [^\r\n]*'+name+r' \.\.\. ok',green):raise EvidenceError('controller test not discovered: '+name)
    if 'ok: s5-window-control' not in green or 'ok: s4-bench-metrics' not in green:
        raise EvidenceError('S5 new host packages skipped')
    config=output/'build.toml'
    config.write_bytes(b'features = []\nlog = "Warn"\nmax_cpu_num = 1\ntarget = "riscv64gc-unknown-none-elf"\n[runtime]\ntask_stack_size = 0x80000\nscheduler_tick_ms = 5\n')
    args=['--package',PROTOCOL['package'],'--target',PROTOCOL['target'],'--smp','1','--config',str(config)]
    execute('build',['cargo','xtask','arceos','build',*args],output,source,env)
    shutil.copy2(source/'Cargo.lock',output/'Cargo.lock.after')
    import tomllib
    key=lambda p:(p['name'],p['version'],p.get('source','workspace'))
    before,after=[{key(p):p for p in tomllib.loads((output/n).read_text())['package']} for n in ('Cargo.lock.before','Cargo.lock.after')]
    locks=validate_locked_entries(before,after)
    added=sorted(p['name'] for k,p in after.items() if k not in before)
    if added!=sorted(['arceos-s3-bounded-io','arceos-s5-feedback-bench','s4-bench-metrics','s5-window-control']):
        raise EvidenceError('unexpected S5 locked packages: '+repr(added))
    core=execute('core-diff',['git','diff',PROTOCOL['s3_checkpoint'],'--','fs/ax-block','memory/dma-api','components/axklib','components/ax-task','os/arceos'],output,source,env,30)
    if core.strip():raise EvidenceError('S5 modified the frozen S3 production core')
    patch=execute('patch',['git','diff','--binary',PROTOCOL['commit'],'--',*payload],output,source,env,30)
    (output/'implementation.patch').write_bytes(patch.encode())
    for name in payload:
        saved=output/'formatted-files'/name;saved.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(source/name,saved)
    dump(output/'source.json',dict(files={n:sha256(source/n) for n in payload},patch_sha256=sha256(output/'implementation.patch'),lock=locks,added=added))
    return args,payload


def boot(output,source,args,env,config,events,negative=False):
    output.mkdir();root,data=common.create_disks(output/'images-data',output,env)
    with data.open('r+b') as stream:
        stream.write(header(config));stream.seek(START)
        for offset in range(START,START+LENGTH,1048576):stream.write(pattern_chunk(offset))
    trace=output/'irq.trace' if config['stage']==0 else None
    qemu=output/'qemu.toml';common.write_qemu(qemu,root,data,trace,events,'S5_PASS')
    qemu.write_bytes(qemu.read_bytes().replace(b'timeout = 120',b'timeout = 1800').replace(b'S1_FAIL',b'S5_FAIL'))
    resources=output/'qemu.resources.json'
    text=execute('run',['cargo','xtask','arceos','qemu',*args,'--qemu-config',str(qemu)],output,source,
        dict(env,S1_QEMU_RECORD=str(resources)),timeout=2100,acceptable_codes=(1,101) if negative else (0,))
    actual=json.loads(resources.read_text());validate_qemu_record(actual,PROTOCOL)
    if negative:
        if 'S5_SHRINK_MUTANT' not in text:raise EvidenceError('native shrink mutation did not fail at admission proof')
        result=dict(status='detected',qemu=actual,log_sha256=sha256(output/'run.log'))
    else:
        observations=validate_log(text,config)
        irqs=len(re.findall(r'pci_nvme_irq_(?:msix|pin)\b',trace.read_text())) if trace else None
        if trace and not irqs:raise EvidenceError('missing native NVMe IRQ diagnostic')
        result=dict(**observations,qemu=actual,irq_events=irqs,readback=verify_image(data,config),log_sha256=sha256(output/'run.log'))
    dump(output/'validation.json',result)
    print(f"[S5] accepted stage={config['stage']} rep={config['repetition']} negative={negative}",flush=True)
    return result


def run_linux(output):
    import fcntl
    home=Path.home()/'os-env';home.mkdir(exist_ok=True)
    with (home/'tgoskits-async-io-s5.run.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        common.bootstrap_linux(output);common.prepare_cross_compiler(output)
        env=dict(os.environ,RUSTUP_TOOLCHAIN=PROTOCOL['toolchain'],CARGO_BUILD_JOBS='2',LC_ALL='C',CARGO_TERM_COLOR='never',
            RUST_BACKTRACE='1',CARGO_TARGET_DIR=str(home/'tgoskits-s5-target'))
        sysroot=execute('sysroot',['rustc','--print','sysroot'],output,PROJECT,env,30).strip()
        env['PATH']=str(Path(sysroot)/'lib/rustlib'/(platform.machine()+'-unknown-linux-gnu')/'bin')+os.pathsep+env['PATH']
        execute('rustc-version',['rustc','-Vv'],output,PROJECT,env,30)
        execute('qemu-version',['/usr/bin/qemu-system-riscv64','--version'],output,PROJECT,env,30)
        trace_help=execute('trace-events',['/usr/bin/qemu-system-riscv64','-trace','help'],output,PROJECT,env,30)
        events=[n for n in ('pci_nvme_irq_msix','pci_nvme_irq_pin') if re.search(r'^'+n+r'\b',trace_help,re.M)]
        if not events:raise EvidenceError('native IRQ tracing unavailable')
        wrappers=output/'bin';wrappers.mkdir();wrapper=wrappers/'qemu-system-riscv64'
        wrapper.write_bytes(('#!/bin/sh\nexec '+shlex.join([sys.executable,str(Path(__file__).resolve()),'qemu-proxy','/usr/bin/qemu-system-riscv64'])+' "$@"\n').encode());wrapper.chmod(0o755)
        env['PATH']=str(wrappers)+os.pathsep+env['PATH']
        source=home/'tgoskits-async-io-s5';args,payload=build(source,output/'build',env)
        target=source/'apps/arceos/s5-feedback-bench/src/main.rs';correct=target.read_bytes()
        needle=b'volume.set_window(1)'
        if correct.count(needle)!=1:raise EvidenceError('ambiguous native shrink mutation')
        target.write_bytes(correct.replace(needle,b'volume.set_window(8)'))
        try:
            commit(source,payload,output,env,'shrink-mutant')
            boot(output/'shrink-negative',source,args,env,configuration(0,1,PROTOCOL),events,negative=True)
        finally:
            target.write_bytes(correct);commit(source,payload,output,env,'shrink-restore')
        execute('restored-build',['cargo','xtask','arceos','build',*args],output,source,env)
        frozen=json.loads((output/'runner-inputs/manifest.json').read_text())
        if any(sha256(p)!=frozen[n] for n,p in inputs().items()):raise EvidenceError('S5 inputs changed during build; restarting fixed workflow')
        runs=[boot(output/'diagnostic',source,args,env,configuration(0,1,PROTOCOL),events)]
        training=[]
        for rep in range(1,4):training.append(boot(output/f'training-{rep}',source,args,env,configuration(1,rep,PROTOCOL),events))
        config=calibrate(training,PROTOCOL);dump(output/'frozen-config.json',config)
        freeze=dict(config_sha256=sha256(output/'frozen-config.json'),created_utc=dt.datetime.now(dt.timezone.utc).isoformat(),
            training_log_sha256=[r['log_sha256'] for r in training],runner_manifest_sha256=sha256(output/'runner-inputs/manifest.json'))
        dump(output/'freeze-record.json',freeze)
        if any(sha256(p)!=frozen[n] for n,p in inputs().items()):raise EvidenceError('S5 inputs changed before evaluation; restarting workflow')
        runs+=training
        for rep in range(1,6):runs.append(boot(output/f'evaluation-{rep}',source,args,env,configuration(2,rep,PROTOCOL,config),events))
        if sha256(output/'frozen-config.json')!=freeze['config_sha256']:raise EvidenceError('configuration changed after evaluation began')
        if any(sha256(p)!=frozen[n] for n,p in inputs().items()):raise EvidenceError('S5 inputs changed during evaluation; results invalid')
        status=execute('final-status',['git','status','--porcelain'],output,source,env,30)
        if any(row[3:] not in ('Cargo.lock','.arceos.toml') for row in status.splitlines()):raise EvidenceError('live S5 source changed during evaluation')
        identity={json.dumps({k:v['sha256'] for k,v in r['qemu']['boot_artifacts'].items()},sort_keys=True) for r in runs}
        if len(identity)!=1:raise EvidenceError('S5 benchmark binary changed between native boots')
        dump(output/'environment.json',common.inventory())
        dump(output/'acceptance.json',dict(status='passed',stage='S5',protocol=PROTOCOL,frozen=config,freeze=freeze,runs=runs,
            note='Native collection passed; independent review, plots and report remain required.'))


def watch(wsl_user):
    signature=lambda:tuple((n,sha256(p)) for n,p in sorted(inputs().items()))
    for attempt in range(1,21):
        before=signature();argv=[sys.executable,str(Path(__file__).resolve()),'run']
        if wsl_user:argv+=['--wsl-user',wsl_user]
        print(f'[watch] S5 attempt {attempt}/20',flush=True)
        code=subprocess.run(argv,cwd=PROJECT,check=False).returncode
        if code==0 and signature()==before:return 0
        if code==0:continue
        print('[watch] S5 failed; preserving evidence and waiting for corrected S5 inputs.',flush=True)
        deadline=time.monotonic()+3600
        while time.monotonic()<deadline:
            if signature()!=before:time.sleep(3);break
            time.sleep(1)
        else:return code
    return 1


def main():
    if len(sys.argv)>1 and sys.argv[1]=='qemu-proxy':return common.qemu_proxy(sys.argv[2:])
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('action',choices=('run','watch'));parser.add_argument('--wsl-user');args=parser.parse_args()
    if args.action=='watch':return watch(args.wsl_user)
    output=BUNDLE/'results/s5'/dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ');output.mkdir(parents=True)
    try:
        snapshot(output)
        if os.name=='nt':
            path=Path(__file__).resolve();linux='/mnt/'+path.drive[0].lower()+path.as_posix()[2:]
            shell='if [ -f "$HOME/.cargo/env" ]; then . "$HOME/.cargo/env"; fi; exec '+shlex.join(['python3',linux,'run'])
            argv=['wsl.exe','-d','Debian']+(['--user',args.wsl_user] if args.wsl_user else [])
            execute('wsl-run',[*argv,'--exec','bash','-lc',shell],output,PROJECT,timeout=14400)
        else:run_linux(output)
    except (OSError,RuntimeError,ValueError,EvidenceError) as error:
        dump(output/'status.json',dict(status='failed_or_blocked',actual_acceptance=False,error=str(error)))
        print(f'S5 NOT ACCEPTED: {error}\nEvidence: {output}',file=sys.stderr,flush=True);return 1
    print(f'Evidence: {output}',flush=True);return 0

if __name__=='__main__':raise SystemExit(main())
