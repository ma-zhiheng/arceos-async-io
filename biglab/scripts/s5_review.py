"""Independently reconstruct S5 from original logs, images and source patches."""
from __future__ import annotations
import argparse
import datetime as dt
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import tomllib

import s5
from s1_evidence import EvidenceError,sha256,validate_qemu_record
from s3_evidence import validate_locked_entries,validate_std_tests
from s5_evidence import CONTROL_TESTS,PRESSURE_TEST,validate_log,verify_image,configuration,calibrate


def review(output:Path)->dict:
    accepted=json.loads((output/'acceptance.json').read_text(encoding='utf-8'))
    if accepted['status']!='passed' or accepted['protocol']!=s5.PROTOCOL:
        raise EvidenceError('S5 acceptance/protocol mismatch')
    manifest=json.loads((output/'runner-inputs/manifest.json').read_text(encoding='utf-8'))
    current=s5.inputs()
    if set(manifest)!=set(current):raise EvidenceError('S5 current input set changed')
    formatting=[]
    for name,digest in manifest.items():
        if sha256(output/'runner-inputs'/name)!=digest:raise EvidenceError('S5 frozen input corrupted: '+name)
        if sha256(current[name])==digest:continue
        relative=None
        for prefix,target in [('s5/app/','apps/arceos/s5-feedback-bench/'),('s5/controller/','components/s5-window-control/'),('s4/metrics/','components/s4-bench-metrics/')]:
            if name.startswith(prefix):relative=target+name[len(prefix):]
        saved=output/'build/formatted-files'/relative if relative else None
        if saved and saved.is_file() and current[name].read_bytes()==saved.read_bytes():formatting.append(name)
        else:raise EvidenceError('S5 current implementation differs from tested inputs: '+name)
    commands=0
    for path in output.rglob('*.command.json'):
        record=json.loads(path.read_text(encoding='utf-8'));log=path.with_name(path.name.replace('.command.json','.log'))
        if record.get('log_sha256')!=sha256(log):raise EvidenceError('S5 command log hash mismatch: '+str(path))
        code=record.get('exit_code')
        allowed=(path.name.startswith(('base-','upstream-')) and code in (0,128)) or (
            path.name=='tests-red.command.json' and code in (1,101)) or (
            path.parent.name=='shrink-negative' and path.name=='run.command.json' and code in (1,101))
        if code!=0 and not allowed:raise EvidenceError('unexpected or incomplete command: '+str(path))
        commands+=1
    build=output/'build';checks=0
    for package in ('metrics','controller','app'):
        log=(build/f'clippy-{package}.log').read_text(encoding='utf-8')
        matrix=re.findall(r'passed checks: (\d+), failed checks: (\d+), skipped checks: (\d+)',log)
        if len(matrix)!=1 or int(matrix[0][0])<=0 or matrix[0][1:]!=('0','0') or 'all clippy checks passed' not in log:
            raise EvidenceError('S5 strict Clippy matrix incomplete')
        checks+=int(matrix[0][0])
    normal=(build/'tests.log').read_text(encoding='utf-8');validate_std_tests(normal)
    for name in CONTROL_TESTS:
        if not re.search(r'test [^\r\n]*'+name+r' \.\.\. ok',normal):raise EvidenceError('S5 host test missing: '+name)
    red=(build/'tests-red.log').read_text(encoding='utf-8')
    if not re.search(r'test [^\r\n]*'+PRESSURE_TEST+r' \.\.\. FAILED',red):raise EvidenceError('S5 pressure mutation sensitivity missing')
    negative=output/'shrink-negative'
    if 'S5_SHRINK_MUTANT' not in (negative/'run.log').read_text(encoding='utf-8'):raise EvidenceError('native shrink mutation sensitivity missing')
    validate_qemu_record(json.loads((negative/'qemu.resources.json').read_text(encoding='utf-8')),s5.PROTOCOL)
    if (build/'core-diff.log').read_text(encoding='utf-8').strip():raise EvidenceError('S5 changed fixed S3 production core')
    key=lambda p:(p['name'],p['version'],p.get('source','workspace'))
    before,after=[{key(p):p for p in tomllib.loads((build/n).read_text(encoding='utf-8'))['package']} for n in ('Cargo.lock.before','Cargo.lock.after')]
    validate_locked_entries(before,after)
    metadata=json.loads((build/'source.json').read_text(encoding='utf-8'))
    normalized=build/'implementation.patch'
    if sha256(normalized)!=metadata['patch_sha256']:raise EvidenceError('S5 helper patch hash differs')
    # execute() returns universal-newline text but records stdout as raw bytes.
    # Git's original bytes retain CRLF in the tested manifests; preserve both
    # artifacts and reconstruct from the hash-verified command stdout.
    patch=build/'patch.log'
    if patch.read_text(encoding='utf-8').encode()!=normalized.read_bytes():
        raise EvidenceError('S5 helper patch is not the exact newline-normalized Git output')
    for name,digest in metadata['files'].items():
        if sha256(build/'formatted-files'/name)!=digest:raise EvidenceError('tested source differs: '+name)
    with tempfile.TemporaryDirectory(prefix='s5-patch-') as temp:
        root=Path(temp)
        for path in (build/'upstream-files').rglob('*'):
            if path.is_file():
                target=root/path.relative_to(build/'upstream-files');target.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(path,target)
        for args in (['--check','--whitespace=error'],[]):
            subprocess.run(['git','-c','core.autocrlf=false','-c',
                'core.whitespace=blank-at-eol,blank-at-eof,space-before-tab,cr-at-eol',
                'apply',*args,str(patch.resolve())],cwd=root,check=True,capture_output=True)
        for name in metadata['files']:
            if (root/name).read_bytes()!=(build/'formatted-files'/name).read_bytes():raise EvidenceError('patch cannot reconstruct S5 bytes: '+name)
    frozen=json.loads((output/'frozen-config.json').read_text(encoding='utf-8'));freeze=json.loads((output/'freeze-record.json').read_text(encoding='utf-8'))
    if frozen!=accepted['frozen'] or freeze!=accepted['freeze'] or sha256(output/'frozen-config.json')!=freeze['config_sha256']:
        raise EvidenceError('S5 configuration changed after freezing')
    if sha256(output/'runner-inputs/manifest.json')!=freeze['runner_manifest_sha256']:
        raise EvidenceError('S5 freeze belongs to a different input snapshot')
    if s5.PROTOCOL['training_seed']==s5.PROTOCOL['evaluation_seed']:raise EvidenceError('held-out seed is not independent')
    expected=[('diagnostic',0,1)]+[(f'training-{i}',1,i) for i in range(1,4)]+[(f'evaluation-{i}',2,i) for i in range(1,6)]
    actual=[(r['config']['stage'],r['config']['repetition']) for r in accepted['runs']]
    if actual!=[(stage,rep) for _,stage,rep in expected]:raise EvidenceError('S5 independent-boot matrix differs')
    runs=[];identity=set();training=[];evaluation_starts=[];training_ends=[]
    for label,stage,rep in expected:
        directory=output/label;config=configuration(stage,rep,s5.PROTOCOL,frozen if stage==2 else None)
        saved=json.loads((directory/'validation.json').read_text(encoding='utf-8'));text=(directory/'run.log').read_text(encoding='utf-8')
        derived=validate_log(text,config)
        if any(derived[k]!=saved[k] for k in ('config','phases','epochs','sequences')) or saved['log_sha256']!=sha256(directory/'run.log'):
            raise EvidenceError('S5 derived observations differ from raw logs: '+label)
        resource=json.loads((directory/'qemu.resources.json').read_text(encoding='utf-8'));validate_qemu_record(resource,s5.PROTOCOL)
        if resource!=saved['qemu']:raise EvidenceError('S5 actual QEMU resources differ')
        argv=resource['argv']
        if argv.count('-drive')!=2 or sum(v.startswith('nvme,') for v in argv)!=2 or sum('cache=writeback' in v for v in argv)!=2:
            raise EvidenceError('S5 actual device/cache setup changed')
        if stage and '-trace' in argv:raise EvidenceError('S5 timed boot enabled IRQ tracing')
        if not stage:
            irqs=len(re.findall(r'pci_nvme_irq_(?:msix|pin)\b',(directory/'irq.trace').read_text(encoding='utf-8')))
            if irqs!=saved['irq_events'] or irqs<=0:raise EvidenceError('S5 native IRQ evidence missing')
        if verify_image(directory/'images-data/s1-data.img',config)!=saved['readback']:
            raise EvidenceError('S5 independent host data readback differs')
        identity.add(json.dumps({k:v['sha256'] for k,v in resource['boot_artifacts'].items()},sort_keys=True))
        command=json.loads((directory/'run.command.json').read_text(encoding='utf-8'))
        began=dt.datetime.fromisoformat(command['started_utc'])
        if stage==1:
            training.append(derived);training_ends.append(began+dt.timedelta(seconds=command['elapsed_seconds']))
        elif stage==2:evaluation_starts.append(began)
        derived.update(source_log=(directory/'run.log').relative_to(output).as_posix(),qemu=resource,log_sha256=saved['log_sha256'])
        runs.append(derived)
    if len(identity)!=1:raise EvidenceError('S5 benchmark binary changed across diagnostic/training/evaluation')
    if calibrate(training,s5.PROTOCOL)!=frozen:raise EvidenceError('S5 frozen parameters were not derived solely from training')
    if [r['log_sha256'] for r in runs if r['config']['stage']==1]!=freeze['training_log_sha256']:
        raise EvidenceError('S5 calibration training logs differ from frozen sources')
    when=dt.datetime.fromisoformat(freeze['created_utc'])
    if not max(training_ends)<=when<=min(evaluation_starts):raise EvidenceError('S5 freeze did not precede evaluation')
    result=dict(status='passed',stage='S5',commands_verified=commands,clippy_checks=checks,
        regression_tests_passed=sum(map(int,re.findall(r'test result: ok\. (\d+) passed;',normal))),
        controller_host_tests=len(CONTROL_TESTS),independent_boots=9,expected_failure_boots=1,
        training_boots=3,evaluation_boots=5,evaluation_modes=[1,2,4,8,10,11],
        evaluation_requests=sum(p['requests'] for r in runs if r['config']['stage']==2 for p in r['phases']),
        patch_files=len(metadata['files']),patch_sha256=sha256(patch),normalized_helper_patch_sha256=sha256(normalized),
        patch_transport='byte-preserved Git stdout; CRLF recognized as line endings; no other whitespace relaxation',formatting_only=formatting,
        boot_artifact_sha256=json.loads(next(iter(identity))),frozen=frozen,freeze=freeze,runs=runs)
    s5.dump(output/'review.json',result);return result


def adopt(output):
    for source,target in [('apps/arceos/s5-feedback-bench','s5/app'),('components/s5-window-control','s5/controller')]:
        directory=output/'build/formatted-files'/source
        for path in directory.rglob('*'):
            if path.is_file():shutil.copy2(path,s5.BUNDLE/target/path.relative_to(directory))
    shutil.copy2(output/'build/patch.log',s5.BUNDLE/'patches/s5-feedback.patch')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('evidence',type=Path);parser.add_argument('--adopt-tested-sources',action='store_true');args=parser.parse_args()
    result=review(args.evidence)
    if args.adopt_tested_sources:adopt(args.evidence)
    print(json.dumps({k:v for k,v in result.items() if k!='runs'},indent=2))
