"""Freeze, package, extract and verify the complete S6 submission artifacts."""
from __future__ import annotations
import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
import zipfile

from s1_evidence import EvidenceError, sha256
from s6_audit import load, save, STAGES

BUNDLE = Path(__file__).resolve().parents[1]
EXCLUDED = {'s6/submission-manifest.json', 's6/delivery.json', 's6/package-check.json'}
FROZEN_REPORTS = {
    's4/report.md': 'fc210bc8f38447960cf2a655bc1f35b133f7c0d04a393f76bc65614687502ab8',
    's5/report.md': 'f08d25e3bfbd33f10e0039815f1b35b454de211b420476431799f6d7e3d7f287',
}


def resolve_member(root, name):
    posix = PurePosixPath(name)
    if not name or posix.is_absolute() or '..' in posix.parts or '\\' in name or ':' in name:
        raise EvidenceError('unsafe manifest member: ' + name)
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()):
        raise EvidenceError('manifest member leaves delivery root: ' + name)
    return path


def verify_manifest(root):
    manifest = load(root / 's6/submission-manifest.json')
    for name, item in manifest['files'].items():
        path = resolve_member(root, name)
        if not path.is_file() or path.stat().st_size != item['bytes'] or sha256(path) != item['sha256']:
            raise EvidenceError('frozen delivery file changed: ' + name)
    if manifest['file_count'] != len(manifest['files']):
        raise EvidenceError('manifest file count differs')
    return dict(files=len(manifest['files']), bytes=sum(p['bytes'] for p in manifest['files'].values()))


def verify(root):
    counts = verify_manifest(root)
    delivered = load(root / 's6/delivery.json')
    if delivered.get('status') != 'passed' or delivered.get('stage') != 'S6':
        raise EvidenceError('final S6 delivery has not passed')
    if delivered['manifest_sha256'] != sha256(root / 's6/submission-manifest.json'):
        raise EvidenceError('delivery receipt belongs to another frozen manifest')
    for name, digest in delivered['gates'].items():
        if sha256(resolve_member(root, name)) != digest:
            raise EvidenceError('delivery gate changed: ' + name)
    native = load(resolve_member(root, delivered['native_evidence']) / 'review.json')
    if native['status'] != 'passed' or native['native_boots'] != 3 or native['regression_test_executions'] < 3194:
        raise EvidenceError('independent native acceptance incomplete')
    if native['reconstructed_files'] != 37 or native['stress_requests'] != 13568:
        raise EvidenceError('independent source/workload coverage differs')
    historical = load(root / 's6/audit/historical-audit.json')
    if historical['status'] != 'passed' or set(historical['stages']) != set(STAGES):
        raise EvidenceError('historical evidence audit incomplete')
    for stage, record in historical['stages'].items():
        if sha256(root / record['evidence'] / 'review.json') != record['accepted_review_sha256']:
            raise EvidenceError('accepted historical review changed: ' + stage)
    for name, digest in FROZEN_REPORTS.items():
        if sha256(root / name) != digest:
            raise EvidenceError('accepted performance report changed: ' + name)
    return dict(status='passed', stage='S6-delivery-verification', **counts,
        native_evidence=delivered['native_evidence'], historical_stages=5,
        scope='Frozen artifacts verified; no new QEMU run was performed by this command.')


def course_records():
    rows = []
    index = []
    for path in sorted((BUNDLE.parent / '.ai/events').glob('*.jsonl')):
        for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not re.fullmatch(r'codex-s[1-6]-runner', record.get('tool', '')):
                continue
            rows.append(line)
            index.append(dict(source=path.relative_to(BUNDLE.parent).as_posix(), line=number,
                sha256=hashlib.sha256(line.encode()).hexdigest(), tool=record['tool']))
    target = BUNDLE / 's6/process-events.jsonl'
    target.write_text(''.join(line + '\n' for line in rows), encoding='utf-8')
    save(BUNDLE / 's6/process-index.json', dict(events=len(rows), records=index,
        scope='Actual selected course command records, original JSON fields retained. Not a transcript of every human/AI message.'))
    return len(rows)


def links():
    checked = 0
    for name in ('README.md', 'report.md', 'REPRODUCE.md', 'DEMO.md', 's6/README.md', 's6/progress.md'):
        path = BUNDLE / name
        for target in re.findall(r'\]\(([^)]+)\)', path.read_text(encoding='utf-8')):
            if '://' in target or target.startswith('#'):
                continue
            resolved = (path.parent / target.split('#')[0]).resolve()
            if not resolved.exists() and resolved != BUNDLE / 's6/delivery.json':
                raise EvidenceError('final documentation has a missing link: ' + name + ': ' + target)
            checked += 1
    return checked


def source_reconstruction(root, directory):
    source = directory / 'upstream-source'
    bundle = root / 's6/upstream.bundle'
    def run(argv):
        result = subprocess.run(argv, cwd=directory, capture_output=True, text=True, encoding='utf-8', errors='replace')
        if result.returncode:
            raise EvidenceError('extracted source reconstruction failed: ' + result.stderr[-3000:])
    commit = load(root / 's5/protocol.json')['commit']
    metadata = load(root / 's6/upstream-bundle.json')
    if metadata['bundle_sha256'] != sha256(bundle) or metadata['snapshot_boundary'] != [commit]:
        raise EvidenceError('extracted source bundle boundary/hash differs')
    run(['git', 'init', str(source)])
    run(['git', '-C', str(source), 'config', 'core.autocrlf', 'false'])
    run(['git', '-C', str(source), 'config', 'core.longpaths', 'true'])
    run(['git', '-C', str(source), 'bundle', 'unbundle', str(bundle)])
    (source / '.git/shallow').write_text(commit + '\n', encoding='ascii')
    run(['git', '-C', str(source), 'fsck', '--connectivity-only'])
    result = subprocess.run(['git', '-C', str(source), 'checkout', '--detach', commit], capture_output=True)
    if result.returncode:
        raise EvidenceError('extracted upstream bundle cannot check out frozen commit: ' + result.stderr.decode(errors='replace')[-2000:])
    patch = root / 'patches/s5-feedback.patch'
    git = ['git', '-C', str(source), '-c', 'core.autocrlf=false', '-c',
        'core.whitespace=blank-at-eol,blank-at-eof,space-before-tab,cr-at-eol', 'apply']
    run([*git, '--check', '--whitespace=error', str(patch)])
    run([*git, str(patch)])
    expected = load(root / 'results/s5' / STAGES['s5'] / 'build/source.json')['files']
    if {n: sha256(source / n) for n in expected} != expected:
        raise EvidenceError('extracted bundle and patch do not reconstruct tested source bytes')
    return dict(status='passed', files=len(expected), commit=commit, bundle_sha256=sha256(bundle))


def freeze(native, plot_check):
    native = native.resolve()
    if not native.is_relative_to(BUNDLE.resolve() / 'results/s6'):
        raise EvidenceError('native evidence must belong to this bundle')
    reviewed = load(native / 'review.json')
    if reviewed['status'] != 'passed' or reviewed['native_boots'] != 3:
        raise EvidenceError('fresh native review not passed')
    historical = load(BUNDLE / 's6/audit/historical-audit.json')
    if historical['status'] != 'passed' or len(historical['stages']) != 5:
        raise EvidenceError('five historical stages were not independently revalidated')
    plots = load(plot_check)
    if set(plots) != {'s4', 's5'} or not all(all(v['numeric_exports'].values()) for v in plots.values()):
        raise EvidenceError('numeric plotting replay not passed')
    host = load(BUNDLE / 's6/host-checks/validation.json')
    if host['status'] != 'passed' or host['python_tests'] < 17:
        raise EvidenceError('final host verifier checks not passed')
    bootstrap = load(BUNDLE / 's6/bootstrap-checks/validation.json')
    if bootstrap['status'] != 'passed' or {k: v['files'] for k, v in bootstrap['cases'].items()} != {'s5': 37, 's4-0': 7, 's4-1': 35}:
        raise EvidenceError('portable stage source preparation not passed')
    for path in (BUNDLE / 's6/host-checks').glob('*.command.json'):
        item = load(path)
        log = path.with_name(path.name.replace('.command.json', '.log'))
        if item.get('exit_code') != 0 or item.get('log_sha256') != sha256(log):
            raise EvidenceError('host verifier command failed or changed: ' + str(path))
    for name, digest in FROZEN_REPORTS.items():
        if sha256(BUNDLE / name) != digest:
            raise EvidenceError('accepted report changed before freeze: ' + name)
    shutil.copy2(native / 'upstream.bundle', BUNDLE / 's6/upstream.bundle')
    shutil.copy2(native / 'upstream-bundle.json', BUNDLE / 's6/upstream-bundle.json')
    event_count = course_records()
    checked_links = links()
    failures = []
    for path in sorted((BUNDLE / 'results').rglob('status.json')):
        failures.append(dict(path=path.relative_to(BUNDLE).as_posix(), value=load(path)))
    index = dict(stages={stage: 'results/' + stage + '/' + stamp for stage, stamp in STAGES.items()},
        native=native.relative_to(BUNDLE).as_posix(), failed_or_blocked_attempts=failures,
        expected_failures=['S2 async endpoint host mutation', 'S3 quota host mutation',
            'S4 histogram host mutation', 'S4 native retirement mutation',
            'S5 pressure controller host mutation', 'S5 native shrink mutation'],
        interruption='results/s4/20261209T083105.687684Z-interrupted',
        recovery='results/s4-resume/20261209T095355.443666Z',
        note='Failure records are retained; they do not count as passing boots or performance repetitions.')
    save(BUNDLE / 's6/evidence-index.json', index)
    gates = {native.relative_to(BUNDLE).as_posix() + '/review.json': sha256(native / 'review.json'),
        's6/audit/historical-audit.json': sha256(BUNDLE / 's6/audit/historical-audit.json'),
        plot_check.resolve().relative_to(BUNDLE).as_posix(): sha256(plot_check),
        's6/evidence-index.json': sha256(BUNDLE / 's6/evidence-index.json'),
        's6/host-checks/validation.json': sha256(BUNDLE / 's6/host-checks/validation.json'),
        's6/bootstrap-checks/validation.json': sha256(BUNDLE / 's6/bootstrap-checks/validation.json'),
        's6/s3-checkpoint.json': sha256(BUNDLE / 's6/s3-checkpoint.json'),
        **FROZEN_REPORTS}
    files = {}
    for path in sorted(BUNDLE.rglob('*')):
        if not path.is_file():
            continue
        name = path.relative_to(BUNDLE).as_posix()
        if name in EXCLUDED or name.startswith('dist/') or '__pycache__' in path.parts:
            continue
        files[name] = dict(bytes=path.stat().st_size, sha256=sha256(path))
    manifest = dict(schema=1, created_utc=dt.datetime.now(dt.timezone.utc).isoformat(),
        file_count=len(files), files=files,
        exclusions='Generated Python caches, dist archives, this manifest and final receipts; all result images and failed attempts retained.')
    save(BUNDLE / 's6/submission-manifest.json', manifest)
    dist = BUNDLE / 'dist'
    dist.mkdir(exist_ok=True)
    archive = dist / 'arceos-async-io-s6.zip'
    print(f'[package] {len(files)} files; {sum(i["bytes"] for i in files.values()) / 2**30:.2f} GiB before compression', flush=True)
    with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=3, allowZip64=True) as stream:
        for name in files:
            stream.write(BUNDLE / name, 'biglab/' + name)
        stream.write(BUNDLE / 's6/submission-manifest.json', 'biglab/s6/submission-manifest.json')
    import os
    scratch = Path(os.environ['USERPROFILE']) / 'AppData/Local/Temp' if os.name == 'nt' else Path(tempfile.gettempdir())
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='s6-pack-', dir=scratch) as temp:
        directory = Path(temp)
        if directory.resolve().parent != scratch.resolve():
            raise EvidenceError('extraction directory is outside its intended scratch root')
        with zipfile.ZipFile(archive) as stream:
            # Every name was generated above; still enforce confinement before extraction.
            for name in stream.namelist():
                resolve_member(directory, name)
            stream.extractall(directory)
        extracted = directory / 'biglab'
        verified = verify_manifest(extracted)
        reconstructed = source_reconstruction(extracted, directory)
        from s6_bootstrap import ensure_seed
        portable_seed = ensure_seed(extracted, directory / 'replay-home', 's5', directory / 'seed-command-checks')
        delivered = dict(status='passed', stage='S6', completed_utc=dt.datetime.now(dt.timezone.utc).isoformat(),
            native_evidence=native.relative_to(BUNDLE).as_posix(), native=reviewed,
            historical_stages_revalidated=5, numeric_exports_reproduced=13, documentation_links=checked_links,
            selected_actual_command_events=event_count, gates=gates,
            manifest_sha256=sha256(BUNDLE / 's6/submission-manifest.json'),
            extracted_files_verified=verified, extracted_source_reconstruction=reconstructed,
            extracted_portable_checkpoint=portable_seed,
            archive='dist/arceos-async-io-s6.zip',
            git_state='Artifacts prepared in course branch; not committed or pushed by this delivery workflow.',
            limits=['Existing SDK/toolchain and Cargo download cache reused; no fully offline dependency bootstrap.',
                'Fresh native checks are not extra S4/S5 statistical repetitions.',
                'Demo and self-check materials prepared; user understanding and course grading are not certified.'])
        save(BUNDLE / 's6/delivery.json', delivered)
        with zipfile.ZipFile(archive, 'a', compression=zipfile.ZIP_DEFLATED, compresslevel=3) as stream:
            stream.write(BUNDLE / 's6/delivery.json', 'biglab/s6/delivery.json')
        with zipfile.ZipFile(archive) as stream:
            if len(stream.namelist()) != len(set(stream.namelist())):
                raise EvidenceError('delivery archive contains duplicate members')
            (extracted / 's6/delivery.json').write_bytes(stream.read('biglab/s6/delivery.json'))
        # Run the actual public entry point in the extracted tree, not just this module.
        result = subprocess.run([__import__('sys').executable, str(extracted / 'reproduce.py'), 'verify'],
            cwd=directory, capture_output=True, text=True, encoding='utf-8', errors='replace')
        if result.returncode:
            (BUNDLE / 's6/delivery.json').unlink()
            raise EvidenceError('extracted public verification failed: ' + result.stderr[-3000:])
        receipt = dict(status='passed', archive_sha256=sha256(archive), archive_bytes=archive.stat().st_size,
            extracted_public_entry=json.loads(result.stdout), source_reconstruction=reconstructed,
            portable_checkpoint=portable_seed,
            note='Archive hash is external to avoid a self-referential archive receipt.')
        save(BUNDLE / 's6/package-check.json', receipt)
        archive.with_suffix('.zip.sha256').write_text(receipt['archive_sha256'] + '  ' + archive.name + '\n', encoding='ascii')
    print(json.dumps(dict(status='passed', archive=str(archive), bytes=archive.stat().st_size,
        sha256=sha256(archive)), indent=2), flush=True)
    return delivered


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('freeze', 'verify'))
    parser.add_argument('--native', type=Path)
    parser.add_argument('--plot-check', type=Path)
    args = parser.parse_args()
    if args.action == 'freeze':
        if not args.native or not args.plot_check:
            parser.error('freeze requires --native and --plot-check')
        freeze(args.native, args.plot_check)
    else:
        print(json.dumps(verify(BUNDLE), indent=2))
