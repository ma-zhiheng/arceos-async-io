"""Independently reconstruct S4 evidence from raw logs, images and source patches."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import s4
from s1_evidence import EvidenceError, sha256, validate_qemu_record
from s4_evidence import validate_log, verify_image, expected_ids, HISTOGRAM_TEST


def review(output: Path) -> dict:
    acceptance = json.loads((output/'acceptance.json').read_text(encoding='utf-8'))
    if acceptance['status'] != 'passed' or acceptance['protocol'] != s4.PROTOCOL:
        raise EvidenceError('S4 protocol or acceptance mismatch')
    resume_plan = None
    resume_journal = None
    if 'resume' in acceptance:
        record = acceptance['resume']
        resume_journal = (s4.BUNDLE/record['journal']).resolve()
        if not resume_journal.is_relative_to((s4.BUNDLE/'results/s4-resume').resolve()):
            raise EvidenceError('resume journal outside S4 recovery records')
        if sha256(resume_journal/'resume.json') != record['sha256']:
            raise EvidenceError('resume journal hash mismatch')
        resume_plan = json.loads((resume_journal/'resume.json').read_text(encoding='utf-8'))
        if resume_plan['status'] != 'passed' or resume_plan['evidence'] != output.resolve().relative_to(s4.BUNDLE.resolve()).as_posix():
            raise EvidenceError('resume journal belongs to another or unfinished run')
        if sha256(resume_journal/'s4_resume.py') != resume_plan['driver_sha256']:
            raise EvidenceError('resume driver snapshot hash mismatch')
        if sha256(output/'runner-inputs/manifest.json') != resume_plan['original_manifest_sha256']:
            raise EvidenceError('resume used a different original input manifest')
    manifest = json.loads((output/'runner-inputs/manifest.json').read_text(encoding='utf-8'))
    current = s4.inputs()
    if set(manifest) != set(current):
        raise EvidenceError('current input file set differs from the measured snapshot')
    formatting_only = []
    for name,digest in manifest.items():
        saved = output/'runner-inputs'/name
        if sha256(saved) != digest:
            raise EvidenceError('runner input snapshot corrupted: '+name)
        if sha256(current[name]) == digest:
            continue
        # Only a previously adopted exact rustfmt output is equivalent.
        relative = None
        for prefix,target in (('s4/app/','apps/arceos/s4-window-bench/'),('s4/metrics/','components/s4-bench-metrics/')):
            if name.startswith(prefix):
                relative = target+name[len(prefix):]
        tested = output/'backend-1/formatted-files'/relative if relative else None
        if tested and tested.is_file() and current[name].read_bytes() == tested.read_bytes():
            formatting_only.append(name)
        else:
            raise EvidenceError('current input differs from measured implementation: '+name)
    commands = 0
    command_paths = list(output.rglob('*.command.json'))
    if resume_journal:
        command_paths += list(resume_journal.glob('*.command.json'))
    for path in command_paths:
        record = json.loads(path.read_text(encoding='utf-8'))
        log = path.with_name(path.name.replace('.command.json','.log'))
        if record.get('log_sha256') != sha256(log):
            raise EvidenceError('command log hash mismatch: '+str(path))
        allowed_failure = (path.name == 'tests-red.command.json' or path.name.startswith(('base-','upstream-'))
            or (path.parent.name == 'retirement-negative' and path.name == 'run.command.json'))
        if record['exit_code'] != 0 and not allowed_failure:
            raise EvidenceError('unexpected failed command: '+str(path))
        commands += 1
    negative = output/'retirement-negative'
    negative_log = (negative/'run.log').read_text(encoding='utf-8')
    negative_meta = json.loads((negative/'run.command.json').read_text(encoding='utf-8'))
    negative_record = json.loads((negative/'qemu.resources.json').read_text(encoding='utf-8'))
    if negative_meta['exit_code'] not in (1,101) or 'S4_FAIL immediate-retirement-check mutant' not in negative_log:
        raise EvidenceError('controlled native retirement regression did not fail deterministically')
    validate_qemu_record(negative_record,s4.PROTOCOL)
    patches = []
    checks = 0
    test_log = (output/'backend-1/tests.log').read_text(encoding='utf-8')
    red_log = (output/'backend-1/tests-red.log').read_text(encoding='utf-8')
    if 'ok: s4-bench-metrics' not in test_log or not re.search(r'test [^\r\n]*'+HISTOGRAM_TEST+r' \.\.\. ok',test_log):
        raise EvidenceError('real histogram host test is missing')
    red_meta = json.loads((output/'backend-1/tests-red.command.json').read_text(encoding='utf-8'))
    if red_meta['exit_code'] == 0:
        raise EvidenceError('mutation failure did not propagate to the outer command')
    if not re.search(r'test [^\r\n]*'+HISTOGRAM_TEST+r' \.\.\. FAILED',red_log):
        raise EvidenceError('histogram mutation sensitivity proof missing')
    for backend in (0,1):
        directory = output/f'backend-{backend}'
        for package in ('metrics','app'):
            log = (directory/f'clippy-{package}.log').read_text(encoding='utf-8')
            summary = re.findall(r'passed checks: (\d+), failed checks: (\d+), skipped checks: (\d+)',log)
            if len(summary)!=1 or int(summary[0][0])<=0 or summary[0][1:]!=('0','0') or 'all clippy checks passed' not in log:
                raise EvidenceError('missing or incomplete Clippy matrix')
            checks += int(summary[0][0])
        if (directory/'core-diff.log').read_text(encoding='utf-8').strip():
            raise EvidenceError('frozen production core differs from its required baseline')
        source = json.loads((directory/'source.json').read_text(encoding='utf-8'))
        patch = directory/'implementation.patch'
        if sha256(patch) != source['patch_sha256']:
            raise EvidenceError('patch hash mismatch')
        for name,digest in source['files'].items():
            if sha256(directory/'formatted-files'/name) != digest:
                raise EvidenceError('tested source hash mismatch: '+name)
        with tempfile.TemporaryDirectory(prefix='s4-patch-') as temp:
            root = Path(temp)
            for path in (directory/'upstream-files').rglob('*'):
                if path.is_file():
                    target = root/path.relative_to(directory/'upstream-files')
                    target.parent.mkdir(parents=True,exist_ok=True)
                    shutil.copy2(path,target)
            subprocess.run(['git','-c','core.autocrlf=false','apply','--check','--whitespace=error',str(patch.resolve())],cwd=root,check=True,capture_output=True)
            subprocess.run(['git','-c','core.autocrlf=false','apply',str(patch.resolve())],cwd=root,check=True,capture_output=True)
            for name in source['files']:
                if (root/name).read_bytes() != (directory/'formatted-files'/name).read_bytes():
                    raise EvidenceError('patch cannot reproduce tested bytes: '+name)
        import tomllib
        from s3_evidence import validate_locked_entries
        key = lambda p:(p['name'],p['version'],p.get('source','workspace'))
        before,after = [{key(p):p for p in tomllib.loads((directory/name).read_text(encoding='utf-8'))['package']}
            for name in ('Cargo.lock.before','Cargo.lock.after')]
        validate_locked_entries(before,after)
        patches.append(dict(backend=backend,files=len(source['files']),sha256=sha256(patch)))
    for prefix in ('apps/arceos/s4-window-bench/src','components/s4-bench-metrics'):
        shared = output/'backend-1/formatted-files'/prefix
        for path in shared.rglob('*'):
            if path.is_file():
                counterpart = output/'backend-0/formatted-files'/path.relative_to(output/'backend-1/formatted-files')
                if path.read_bytes() != counterpart.read_bytes():
                    raise EvidenceError('two backends do not use identical benchmark/metrics source')
    environments = json.loads((output/'build-environments.json').read_text(encoding='utf-8'))
    if environments['0']['target_dir'] == environments['1']['target_dir']:
        raise EvidenceError('source backends share an incompatible Cargo/std target cache')
    all_rows,identities = [],{0:set(),1:set()}
    boot_identities = {0:set(),1:set()}
    expected_runs = [(phase,rep,backend) for phase,count in ((0,1),(1,3),(2,5))
                     for rep in range(1,count+1) for backend in (0,1)]
    actual_runs = [(r['phase'],r['repetition'],r['backend']) for r in acceptance['runs']]
    if sorted(actual_runs) != sorted(expected_runs):
        raise EvidenceError('independent boot repetition matrix incomplete')
    if resume_plan:
        expected_labels = sorted(f'phase-{p}-rep-{r}-backend-{b}' for p,r,b in expected_runs)
        if sorted(resume_plan['reused']+resume_plan['rerun']) != expected_labels:
            raise EvidenceError('resume plan did not account for each whole boot exactly once')
    for phase,rep,backend in expected_runs:
        directory = output/f'phase-{phase}-rep-{rep}-backend-{backend}'
        original = json.loads((directory/'validation.json').read_text(encoding='utf-8'))
        text = (directory/'run.log').read_text(encoding='utf-8')
        rows = validate_log(text,phase,rep,backend)
        if rows != original['rows'] or original['log_sha256'] != sha256(directory/'run.log'):
            raise EvidenceError('derived case data differ from raw observations')
        resources = json.loads((directory/'qemu.resources.json').read_text(encoding='utf-8'))
        validate_qemu_record(resources,s4.PROTOCOL)
        if resources != original['qemu']:
            raise EvidenceError('QEMU resource evidence mismatch')
        if phase and any(arg == '-trace' for arg in resources['argv']):
            raise EvidenceError('timed measurement enabled IRQ tracing')
        if phase == 0 and not original['irq_trace_events']:
            raise EvidenceError('missing diagnostic IRQ evidence')
        image = directory/'images-data/s1-data.img'
        if verify_image(image,phase,rep,backend) != original['readback']:
            raise EvidenceError('independent host readback mismatch')
        for row in rows:
            row['source_log'] = (directory/'run.log').relative_to(output).as_posix()
            row['qemu_rss_kib'] = resources['max_rss_kib']
            all_rows.append(row)
        identities[backend].add(resources['kernel_sha256'])
        boot_identities[backend].add(json.dumps({k:v['sha256'] for k,v in resources['boot_artifacts'].items()},sort_keys=True))
    if any(len(v)!=1 for v in identities.values()) or any(len(v)!=1 for v in boot_identities.values()):
        raise EvidenceError('backend kernel changed between boots')
    if resume_plan and resume_plan['boot_artifact_sha256'] != {str(k):json.loads(next(iter(v))) for k,v in boot_identities.items()}:
        raise EvidenceError('resumed boot artifacts differ from pre-interruption boots')
    result = dict(status='passed',commands_verified=commands,clippy_checks=checks,independent_boots=len(expected_runs),
        confirmed_configurations=len(expected_ids(2,0))+len(expected_ids(2,1)),confirmation_repetitions=5,retirement_regression='native delayed-lease mutation detected; normal diagnostic probe passed',
        expected_failure_boots=1,
        samples_per_confirmation_case=10240,patches=patches,formatting_only=formatting_only,
        kernel_sha256={str(k):next(iter(v)) for k,v in identities.items()},
        boot_artifact_sha256={str(k):json.loads(next(iter(v))) for k,v in boot_identities.items()},rows=all_rows)
    if resume_plan:
        result['resume'] = dict(journal=acceptance['resume']['journal'],
            reused_boots=len(resume_plan['reused']),rerun_boots=len(resume_plan['rerun']),
            archived=resume_plan['archived'],started_utc=resume_plan['started_utc'],finished_utc=resume_plan['finished_utc'])
    s4.dump(output/'review.json',result)
    return result


def adopt(output: Path) -> None:
    for directory,target in (('apps/arceos/s4-window-bench','s4/app'),('components/s4-bench-metrics','s4/metrics')):
        source = output/'backend-1/formatted-files'/directory
        for path in source.rglob('*'):
            if path.is_file():
                shutil.copy2(path,s4.BUNDLE/target/path.relative_to(source))
    for backend,name in ((0,'s4-original-bench.patch'),(1,'s4-window-bench.patch')):
        shutil.copy2(output/f'backend-{backend}/implementation.patch',s4.BUNDLE/'patches'/name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('evidence',type=Path)
    parser.add_argument('--adopt-tested-sources',action='store_true')
    args = parser.parse_args()
    result = review(args.evidence)
    if args.adopt_tested_sources:
        adopt(args.evidence)
    print(json.dumps({k:v for k,v in result.items() if k!='rows'},indent=2))
    return 0


if __name__=='__main__':
    raise SystemExit(main())
