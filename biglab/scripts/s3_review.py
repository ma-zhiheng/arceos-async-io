"""Revalidate saved S3 evidence from Windows or Linux without rerunning QEMU."""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile

from s1_evidence import sha256, validate_qemu_record, verify_data_image
from s3_evidence import REQUIRED_TESTS, GROUP_TEST, validate_s3_log, validate_std_tests, verify_stress_image, validate_locked_entries

BUNDLE = Path(__file__).resolve().parents[1]


def read(path: Path) -> str:
    # Windows locale decoding can silently corrupt Chinese paths in JSON.
    return path.read_text(encoding='utf-8')


def record(path: Path) -> dict:
    return json.loads(read(path))


def save(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def canonical(relative: str) -> Path:
    if '..' in PurePosixPath(relative).parts:
        raise ValueError('unexpected source path')
    if relative.startswith('apps/arceos/s3-async-batch/'):
        return BUNDLE / 's3/app' / relative.removeprefix('apps/arceos/s3-async-batch/')
    if not relative.startswith(('fs/ax-block/', 'memory/dma-api/', 'components/axklib/', 'scripts/test/')):
        raise ValueError('source path is outside the S3 change scope')
    return BUNDLE / 's3/overlay' / relative


def review(root: Path, adopt: bool) -> dict:
    acceptance = record(root / 'acceptance.json')
    assert acceptance['status'] == 'passed' and acceptance['stage'] == 'S3', 'acceptance status'
    protocol = acceptance['protocol']
    source = record(root / 'source-inputs.json')
    files = set(source['input_file_sha256'])
    formatted = {canonical(relative).relative_to(BUNDLE).as_posix(): root / 'formatted-files' / relative for relative in files}
    manifest = record(root / 'runner-inputs/manifest.json')
    for name, digest in manifest.items():
        assert sha256(root / 'runner-inputs' / name) == digest, 'run snapshot: ' + name
        current = BUNDLE / name
        matches = sha256(current) == digest
        if name in formatted:
            matches = matches or current.read_bytes() == formatted[name].read_bytes()
        assert matches, 'current input differs from run or tested formatted source: ' + name
    runs = []
    for number in range(1, 4):
        log = root / f'run-{number}.log'
        metadata = record(root / f'run-{number}.command.json')
        assert metadata['exit_code'] == 0 and sha256(log) == metadata['log_sha256'], 'run command/log'
        trace = root / f'qemu-{number}.trace'
        observed = validate_s3_log(read(log), read(trace), protocol)
        qemu = record(root / f'qemu-{number}.resources.json')
        validate_qemu_record(qemu, protocol)
        readback = verify_data_image(root / f'images-{number}/s1-data.img', protocol)
        accepted = acceptance['runs'][number - 1]
        assert readback == accepted['host_readback'], 'host data readback'
        assert verify_stress_image(root / f'images-{number}/s1-data.img') == accepted['stress_readback'], 'stress image readback'
        assert qemu == accepted['qemu'], 'QEMU launch record'
        assert all(observed[key] == accepted[key] for key in observed), 'parsed guest evidence'
        assert observed['regression_s2']['progress']['checksum'] != 0, 'compute checksum'
        runs.append(dict(run=number, log_sha256=sha256(log), trace_sha256=sha256(trace), host_readback=readback))
    checks = {}
    for label in ('format', 'clippy-block', 'clippy-dma', 'clippy-allocator', 'clippy-app', 'std-tests-red', 'std-tests', 'app-build', 'final-source-status'):
        metadata = record(root / (label + '.command.json'))
        assert metadata['exit_code'] == (1 if label == 'std-tests-red' else 0), label + ' exit'
        assert sha256(root / (label + '.log')) == metadata['log_sha256'], label + ' log'
        checks[label] = dict(exit_code=metadata['exit_code'], log_sha256=metadata['log_sha256'])
    green = read(root / 'std-tests.log')
    validate_std_tests(green)
    red = read(root / 'std-tests-red.log')
    assert re.findall(r'^failed: (.+)$', red, re.M) == ['ax-block'], 'mutation failure scope'
    assert len(re.findall(r'^test .*' + GROUP_TEST + r' \.\.\. FAILED$', red, re.M)) >= 1, 'mutation execution'
    for name in REQUIRED_TESTS:
        assert len(re.findall(r'^test .*' + name + r' \.\.\. ok$', green, re.M)) >= 1, 'required test: ' + name
    counts = [tuple(map(int, match)) for match in re.findall(r'test result: ok\. (\d+) passed; (\d+) failed; (\d+) ignored;', green)]
    assert counts and all(failed == 0 for _, failed, _ in counts), 'normal test summaries'
    assert not read(root / 'final-source-status.log').strip(), 'final checkout is not clean'
    import tomllib
    locks = [tomllib.loads(read(root / name)) for name in ('Cargo.lock.before', 'Cargo.lock.after')]
    key = lambda package: (package['name'], package['version'], package.get('source', 'workspace'))
    before = {key(package): package for package in locks[0]['package']}
    after = {key(package): package for package in locks[1]['package']}
    lock_validation = validate_locked_entries(before, after)
    patch = root / 'implementation.patch'
    assert sha256(patch) == acceptance['patch_sha256'], 'patch identity'
    assert set(re.findall(r'^diff --git a/(.*?) b/.*$', read(patch), re.M)) == files, 'patch source scope'
    with tempfile.TemporaryDirectory(prefix='s3-patch-review-') as temporary:
        directory = Path(temporary).resolve()
        assert directory.parent == Path(tempfile.gettempdir()).resolve(), 'temporary cleanup scope'
        for number, (relative, digest) in enumerate(source['base_file_sha256'].items()):
            if digest is None:
                continue
            base = root / f'base-file-{number}.log'
            assert sha256(base) == digest, 'base bytes: ' + relative
            destination = (directory / relative).resolve()
            assert destination.is_relative_to(directory), 'base destination'
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(base.read_bytes())
        outcomes = []
        # Match the Linux source bytes without changing Windows Git defaults.
        for arguments in (['git', '-c', 'core.autocrlf=false', 'apply', '--check', '--whitespace=error', str(patch)],
                          ['git', '-c', 'core.autocrlf=false', 'apply', str(patch)]):
            result = subprocess.run(arguments, cwd=directory, capture_output=True, text=True, encoding='utf-8', errors='replace')
            outcomes.append(dict(argv=arguments, exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr))
            assert result.returncode == 0, result.stderr
        for relative in files:
            assert (directory / relative).read_bytes() == (root / 'formatted-files' / relative).read_bytes(), 'reconstructed bytes: ' + relative
        save(root / 'patch-reconstruction.json', dict(status='passed', files=len(files), commands=outcomes))
    if adopt:
        for relative in files:
            canonical(relative).write_bytes((root / 'formatted-files' / relative).read_bytes())
        destination = BUNDLE / 'patches/s3-bounded-io.patch'
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(patch, destination)
    delivered = BUNDLE / 'patches/s3-bounded-io.patch'
    assert delivered.is_file() and sha256(delivered) == acceptance['patch_sha256'], 'delivered patch'
    formatted_matches = all(canonical(relative).read_bytes() == (root / 'formatted-files' / relative).read_bytes() for relative in files)
    assert formatted_matches, 'course sources differ from tested formatted files'
    with (root / 'summary.csv').open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=['run', 'phase', 'producers', 'window', 'requests',
            'peak_bytes', 'peak_requests', 'peak_waiters', 'qemu_observed_peak_rss_kib'])
        writer.writeheader()
        for number, run in enumerate(acceptance['runs'], 1):
            for case in run['stress']:
                writer.writerow(dict(run=number, **{key: case[key] for key in ('phase','producers','window',
                    'requests','peak_bytes','peak_requests','peak_waiters')},
                    qemu_observed_peak_rss_kib=run['qemu']['max_rss_kib']))
    outcome = dict(status='passed', reviewed_utc=dt.datetime.now(dt.timezone.utc).isoformat(),
        action='Windows/Linux revalidation of actual logs, three data images, source inputs, lock entries and patch reconstruction',
        runs=runs, checks=checks, packages_passed=re.findall(r'^ok: (.+)$', green, re.M),
        passed_test_executions=sum(item[0] for item in counts), ignored_upstream_doc_tests=re.findall(r'^test .* \.\.\. ignored.*$', green, re.M),
        required_s3_test_executions={name: len(re.findall(r'^test .*' + name + r' \.\.\. ok$', green, re.M)) for name in REQUIRED_TESTS},
        mutation_detected=True,
        **lock_validation, added_locked_packages=[list(identity) for identity in after.keys() - before.keys()],
        patch_reconstructs_tested_formatted_sources=True, current_bundle_matches_tested_formatted_sources=formatted_matches,
        adopted_during_this_review=adopt, reviewer_sha256=sha256(Path(__file__)),
        patch_sha256=sha256(patch), source_files=len(files),
        note='Adoption is formatting only and byte-identical to exported tested files. Guest boot hashes compared from launch records; ELF was not reread from Windows. This is not another guest run or maintainer design review.')
    save(root / 'review.json', outcome)
    return outcome


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('evidence', type=Path)
    parser.add_argument('--adopt-tested-sources', action='store_true')
    arguments = parser.parse_args()
    result = review(arguments.evidence.resolve(), arguments.adopt_tested_sources)
    print(json.dumps({key: value for key, value in result.items() if key not in ('runs', 'checks', 'packages_passed')}, ensure_ascii=True, indent=2))
