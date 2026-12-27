"""Portable, byte-checked S3 content checkpoint for historical stage replay."""
from __future__ import annotations
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

from s1_evidence import EvidenceError, sha256
from s6_audit import load, save

BUNDLE = Path(__file__).resolve().parents[1]
S3 = 'results/s3/20261209T030010.888082Z'


def git(argv, cwd, records, *, allowed=(0,), env=None):
    records.mkdir(parents=True, exist_ok=True)
    number = len(list(records.glob('bootstrap-*.command.json')))
    stem = records / f'bootstrap-{number:03d}'
    started = dt.datetime.now(dt.timezone.utc).isoformat()
    began = time.monotonic()
    result = subprocess.run(['git', *argv], cwd=cwd, env=env, capture_output=True, timeout=180)
    stem.with_suffix('.log').write_bytes(result.stdout + result.stderr)
    save(stem.with_suffix('.command.json'), dict(argv=['git', *argv], cwd=str(cwd), started_utc=started,
        elapsed_seconds=time.monotonic()-began, exit_code=result.returncode,
        log_sha256=sha256(stem.with_suffix('.log'))))
    if result.returncode not in allowed:
        raise EvidenceError('portable checkpoint Git command failed: ' + result.stderr.decode(errors='replace')[-1500:])
    return result


def unpack(bundle, boundaries, commit, source, records):
    if source.exists():
        raise EvidenceError('refusing to overwrite existing checkpoint: ' + str(source))
    source.parent.mkdir(parents=True, exist_ok=True)
    git(['init', str(source)], source.parent, records)
    git(['config', 'core.autocrlf', 'false'], source, records)
    git(['config', 'core.longpaths', 'true'], source, records)
    git(['bundle', 'unbundle', str(bundle.resolve())], source, records)
    (source / '.git/shallow').write_text(''.join(c + '\n' for c in boundaries), encoding='ascii')
    git(['checkout', '--detach', commit], source, records)
    git(['fsck', '--connectivity-only'], source, records)


def build_checkpoint(root=BUNDLE):
    output = root / 's6/bootstrap-checks'
    before = load(root / 's6/upstream-bundle.json')
    if before['bundle_sha256'] != sha256(root / 's6/upstream.bundle'):
        raise EvidenceError('upstream snapshot corrupted')
    scratch = Path(os.environ['USERPROFILE']) / 'AppData/Local/Temp' if os.name == 'nt' else Path(tempfile.gettempdir())
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='s6-checkpoint-', dir=scratch) as temp:
        directory = Path(temp)
        if directory.resolve().parent != scratch.resolve():
            raise EvidenceError('checkpoint scratch directory escaped its intended root')
        source = directory / 'source'
        base = load(root / 's3/protocol.json')['commit']
        unpack(root / 's6/upstream.bundle', before['snapshot_boundary'], base, source, output)
        patch = root / 'patches/s3-bounded-io.patch'
        args = ['-c', 'core.autocrlf=false', '-c',
            'core.whitespace=blank-at-eol,blank-at-eof,space-before-tab,cr-at-eol', 'apply']
        git([*args, '--check', '--whitespace=error', str(patch.resolve())], source, output)
        git([*args, str(patch.resolve())], source, output)
        expected = {p.relative_to(root / S3 / 'formatted-files').as_posix(): sha256(p)
            for p in (root / S3 / 'formatted-files').rglob('*') if p.is_file()}
        if {n: sha256(source / n) for n in expected} != expected or len(expected) != 28:
            raise EvidenceError('portable S3 checkpoint differs from the 28 tested files')
        shutil.copy2(root / S3 / 'Cargo.lock.after', source / 'Cargo.lock')
        git(['add', '--', *expected, 'Cargo.lock'], source, output)
        git(['-c', 'user.name=OS Lab Local', '-c', 'user.email=os-lab@localhost', '-c', 'commit.gpgsign=false',
            'commit', '-m', 'S6 portable S3 content checkpoint'], source, output)
        commit = git(['rev-parse', 'HEAD'], source, output).stdout.decode().strip()
        tree = git(['rev-parse', 'HEAD^{tree}'], source, output).stdout.decode().strip()
        git(['update-ref', 'refs/heads/s6-s3-checkpoint', commit], source, output)
        target = root / 's6/s3-checkpoint.bundle'
        git(['bundle', 'create', str(target.resolve()), 'refs/heads/s6-s3-checkpoint'], source, output)
        metadata = dict(commit=commit, tree=tree, upstream=base, snapshot_boundary=[base], files=expected,
            lock_sha256=sha256(source / 'Cargo.lock'), bundle_sha256=sha256(target),
            historical_checkpoint=load(root / 's5/protocol.json')['s3_checkpoint'],
            scope='New local commit identity, exact tested S3 source tree and lock; never represented as the historical commit.')
        save(root / 's6/s3-checkpoint.json', metadata)
    return metadata


def ensure_seed(root, home, stage, records):
    directory = home / 'os-env'
    directory.mkdir(parents=True, exist_ok=True)
    before = load(root / 's6/upstream-bundle.json')
    source1 = directory / 'tgoskits-async-io-s1'
    if not source1.exists():
        if before['bundle_sha256'] != sha256(root / 's6/upstream.bundle'):
            raise EvidenceError('upstream source bundle corrupted')
        base = load(root / 's1/protocol.json')['commit']
        unpack(root / 's6/upstream.bundle', before['snapshot_boundary'], base, source1, records)
        save(directory / (source1.name + '.s1-owner.json'), dict(commit=base, source=str(source1), files={}))
    if stage not in ('s3', 's4', 's5'):
        return dict(stage=stage, checkpoint_mapping=False)
    metadata = load(root / 's6/s3-checkpoint.json')
    source3 = directory / 'tgoskits-async-io-s3'
    if not source3.exists():
        if sha256(root / 's6/s3-checkpoint.bundle') != metadata['bundle_sha256']:
            raise EvidenceError('portable S3 bundle corrupted')
        unpack(root / 's6/s3-checkpoint.bundle', metadata['snapshot_boundary'], metadata['commit'], source3, records)
        git(['update-ref', 'refs/heads/s6-s3-checkpoint', metadata['commit']], source3, records)
        save(directory / (source3.name + '.s3-owner.json'),
            dict(base=metadata['upstream'], head=metadata['commit'], files=metadata['files']))
    historical = metadata['historical_checkpoint']
    chosen = None
    for candidate in (historical, metadata['commit']):
        if git(['cat-file', '-e', candidate + '^{commit}'], source3, records, allowed=(0, 1, 128)).returncode == 0:
            chosen = candidate
            break
    if not chosen:
        raise EvidenceError('existing S3 repository lacks a verified checkpoint; preserved without reset')
    for name, digest in metadata['files'].items():
        content = git(['show', chosen + ':' + name], source3, records).stdout
        if hashlib.sha256(content).hexdigest() != digest:
            raise EvidenceError('selected S3 checkpoint has different source bytes: ' + name)
    lock = git(['show', chosen + ':Cargo.lock'], source3, records).stdout
    if hashlib.sha256(lock).hexdigest() != metadata['lock_sha256']:
        raise EvidenceError('selected S3 checkpoint lock differs')
    return dict(stage=stage, checkpoint_mapping=chosen != historical,
        historical_checkpoint=historical, effective_checkpoint=chosen,
        content_metadata='s6/s3-checkpoint.json', content_metadata_sha256=sha256(root / 's6/s3-checkpoint.json'))


def configure(module, stage, directory, root=BUNDLE, home=None):
    home = home or Path.home()
    mapping = ensure_seed(root, home, stage, directory)
    # Prepare the same initial checkout state directly from transported Git
    # objects. Fresh replays need neither the original machine's local commit
    # nor a shell-based clone of a shallow repository.
    targets = []
    if stage == 's4':
        before = load(root / 's6/upstream-bundle.json')
        targets.append(('tgoskits-async-io-s4-g0', 's4', root / 's6/upstream.bundle',
            before['bundle_sha256'], before['snapshot_boundary'], load(root / 's4/protocol.json')['commit']))
    if stage in ('s4', 's5') and mapping['checkpoint_mapping']:
        checkpoint = load(root / 's6/s3-checkpoint.json')
        targets.append(('tgoskits-async-io-' + stage, stage, root / 's6/s3-checkpoint.bundle',
            checkpoint['bundle_sha256'], checkpoint['snapshot_boundary'], checkpoint['commit']))
    for name, owner_stage, bundle, digest, boundaries, commit in targets:
        source = home / 'os-env' / name
        if not source.exists():
            if sha256(bundle) != digest:
                raise EvidenceError('portable stage source bundle changed')
            unpack(bundle, boundaries, commit, source, directory)
            save(source.parent / (name + '.' + owner_stage + '-owner.json'), dict(head=commit, files={}))
    if stage in ('s4', 's5') and mapping['checkpoint_mapping']:
        module.PROTOCOL = dict(module.PROTOCOL, s3_checkpoint=mapping['effective_checkpoint'])
        effective = directory / 'effective-protocol.json'
        save(effective, module.PROTOCOL)
        original_inputs = module.inputs
        def mapped_inputs():
            result = original_inputs()
            result[stage + '/protocol.json'] = effective
            return result
        module.inputs = mapped_inputs
    return mapping


def review_replay(stage, evidence):
    import importlib
    from s6_audit import STAGES
    evidence = evidence.resolve()
    if not evidence.is_relative_to(BUNDLE / 'results' / stage) or evidence.name == STAGES[stage]:
        raise EvidenceError('review requires a new stage replay; use verify for frozen historical evidence')
    reviewer = importlib.import_module(stage + '_review')
    mapping_path = evidence / 'portable-replay.json'
    mapping = load(mapping_path) if mapping_path.is_file() else None
    if stage in ('s4', 's5') and mapping and mapping['checkpoint_mapping']:
        module = getattr(reviewer, stage)
        checkpoint = load(BUNDLE / 's6/s3-checkpoint.json')
        if mapping['content_metadata_sha256'] != sha256(BUNDLE / 's6/s3-checkpoint.json'):
            raise EvidenceError('portable replay checkpoint metadata changed')
        expected = dict(module.PROTOCOL, s3_checkpoint=checkpoint['commit'])
        measured = load(evidence / 'acceptance.json')['protocol']
        if measured != expected or mapping['effective_checkpoint'] != checkpoint['commit']:
            raise EvidenceError('portable replay changed more than its declared local checkpoint identity')
        files = {p.relative_to(BUNDLE / S3 / 'formatted-files').as_posix(): sha256(p)
            for p in (BUNDLE / S3 / 'formatted-files').rglob('*') if p.is_file()}
        if len(files) != 28 or checkpoint['files'] != files or checkpoint['lock_sha256'] != sha256(BUNDLE / S3 / 'Cargo.lock.after'):
            raise EvidenceError('portable checkpoint is not the tested S3 content')
        effective = evidence / 'runner-inputs' / stage / 'protocol.json'
        if load(effective) != expected:
            raise EvidenceError('effective replay protocol snapshot differs')
        module.PROTOCOL = expected
        original_inputs = module.inputs
        def mapped_inputs():
            result = original_inputs()
            result[stage + '/protocol.json'] = effective
            return result
        module.inputs = mapped_inputs
    result = reviewer.review(evidence, False) if stage in ('s2', 's3') else reviewer.review(evidence)
    if mapping:
        result['portable_checkpoint_mapping'] = mapping
        save(evidence / 'review.json', result)
    return result


if __name__ == '__main__':
    print(json.dumps(build_checkpoint(), indent=2))
