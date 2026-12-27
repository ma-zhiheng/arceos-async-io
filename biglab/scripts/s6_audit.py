"""Read-only historical evidence audit and independent S6 native review."""
from __future__ import annotations
import argparse
import importlib
import json
from pathlib import Path, PurePosixPath
import re
import sys

from s1_evidence import EvidenceError, sha256, validate_qemu_record
from s3_evidence import validate_s3_log, verify_stress_image, validate_std_tests
from s1_evidence import verify_data_image
from s5_evidence import validate_log, verify_image, configuration, CONTROL_TESTS

BUNDLE = Path(__file__).resolve().parents[1]
STAGES = {
    's1': '20261208T131130.998777Z', 's2': '20261208T134719.525675Z',
    's3': '20261209T030010.888082Z', 's4': '20261209T083105.687684Z',
    's5': '20261209T144009.589404Z',
}


def load(path):
    return json.loads(path.read_text(encoding='utf-8'))


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def commands(output):
    count = 0
    for path in sorted(output.rglob('*.command.json')):
        # Snapshots are inputs, never new command results.
        if 'runner-inputs' in path.parts:
            continue
        item = load(path)
        log = path.with_name(path.name.replace('.command.json', '.log'))
        if item.get('exit_code') != 0 or sha256(log) != item.get('log_sha256'):
            raise EvidenceError('S6 command failed or log changed: ' + str(path))
        count += 1
    if count < 20:
        raise EvidenceError('S6 command record set is incomplete')
    return count


def historical(output):
    """Run original validators, intercept only their final report write."""
    result = {}
    for stage in ('s2', 's3', 's4', 's5'):
        root = BUNDLE / 'results' / stage / STAGES[stage]
        before = sha256(root / 'review.json')
        module = importlib.import_module(stage + '_review')
        owner = module if stage in ('s2', 's3') else getattr(module, stage)
        attr = 'save' if stage in ('s2', 's3') else 'dump'
        original = getattr(owner, attr)
        captured = []
        def capture(path, value):
            if path == root / 'patch-reconstruction.json':
                save(output / (stage + '-patch-reconstruction.json'), value)
                return
            if path != root / 'review.json':
                raise EvidenceError('historical reviewer attempted unexpected write: ' + str(path))
            captured.append(value)
        setattr(owner, attr, capture)
        try:
            value = module.review(root, False) if stage in ('s2', 's3') else module.review(root)
        finally:
            setattr(owner, attr, original)
        if value.get('status') != 'passed' or len(captured) != 1 or sha256(root / 'review.json') != before:
            raise EvidenceError('historical audit did not preserve accepted review: ' + stage)
        save(output / (stage + '-revalidation.json'), value)
        result[stage] = dict(status='passed', evidence=root.relative_to(BUNDLE).as_posix(),
            accepted_review_sha256=before, revalidation_sha256=sha256(output / (stage + '-revalidation.json')))
        print('[audit] ' + stage + ' passed without modifying accepted evidence', flush=True)
    # S1 has no separate reviewer; reconstruct its three native logs and images.
    from s1_evidence import validate_log as validate_s1_log
    root = BUNDLE / 'results/s1' / STAGES['s1']
    protocol = load(BUNDLE / 's1/protocol.json')
    accepted = load(root / 'acceptance.json')
    if accepted['status'] != 'passed':
        raise EvidenceError('S1 not accepted')
    runs = []
    for i in range(1, 4):
        # Original S1 uses run-N and qemu-N names.
        text = (root / f'run-{i}.log').read_text(encoding='utf-8')
        trace = (root / f'qemu-{i}.trace').read_text(encoding='utf-8')
        value = validate_s1_log(text, trace, protocol)
        record = load(root / f'qemu-{i}.resources.json')
        validate_qemu_record(record, protocol)
        value['readback'] = verify_data_image(root / f'images-{i}/s1-data.img', protocol)
        command = load(root / f'run-{i}.command.json')
        if command['exit_code'] != 0 or command['log_sha256'] != sha256(root / f'run-{i}.log'):
            raise EvidenceError('S1 recorded run changed')
        runs.append(value)
    save(output / 's1-revalidation.json', dict(status='passed', runs=runs))
    result['s1'] = dict(status='passed', evidence=root.relative_to(BUNDLE).as_posix(),
        accepted_review_sha256=sha256(root / 'review.json'),
        revalidation_sha256=sha256(output / 's1-revalidation.json'))
    save(output / 'historical-audit.json', dict(status='passed', stages=result,
        scope='read-only revalidation; not additional native boots or performance repetitions'))
    return result


def review(output):
    output = output.resolve()
    accepted = load(output / 'acceptance.json')
    if accepted.get('status') != 'passed' or accepted.get('stage') != 'S6-native':
        raise EvidenceError('S6 native collection is incomplete')
    command_count = commands(output)
    manifest = load(output / 'runner-inputs/manifest.json')
    for name, digest in manifest.items():
        if sha256(output / 'runner-inputs' / name) != digest or sha256(BUNDLE / name) != digest:
            raise EvidenceError('S6 frozen input changed: ' + name)
    rebuilt = load(output / 'reconstruction.json')
    original = BUNDLE / 'results/s5' / STAGES['s5']
    expected = load(original / 'build/source.json')['files']
    if rebuilt['files'] != expected or rebuilt['overlays_copied'] is not False:
        raise EvidenceError('independent reconstruction source set differs')
    if rebuilt['patch_sha256'] != sha256(BUNDLE / 'patches/s5-feedback.patch'):
        raise EvidenceError('S6 used a different delivery patch')
    if rebuilt['lock_sha256'] != sha256(original / 'build/Cargo.lock.after'):
        raise EvidenceError('S6 used a different frozen lock file')
    environment = load(output / 'build-environment.json')
    if environment['target_initially_absent'] is not True or environment['axtest_flags_inherited'] is not False:
        raise EvidenceError('S6 build isolation missing')
    def isolated_boot(record, directory):
        target = PurePosixPath(environment['target'])
        if any(not PurePosixPath(item['path']).is_relative_to(target) for item in record['boot_artifacts'].values()):
            raise EvidenceError('S6 boot used an artifact outside its fresh target')
        argv = record['argv']
        drives = [argv[i + 1] for i, value in enumerate(argv[:-1]) if value == '-drive']
        suffix = '/' + directory.relative_to(BUNDLE).as_posix() + '/images-data/'
        expected = {suffix + 's1-root-fat32.img', suffix + 's1-data.img'}
        if len(drives) != 2 or sum(value.startswith('nvme,') for value in argv) != 2:
            raise EvidenceError('S6 actual NVMe device count differs')
        if any('cache=writeback' not in drive for drive in drives):
            raise EvidenceError('S6 actual host-cache configuration differs')
        actual = [drive.split('file=', 1)[1].split(',', 1)[0] for drive in drives]
        if any(not any(path.endswith(end) for path in actual) for end in expected):
            raise EvidenceError('S6 boot did not attach its newly created image files')
    normal = (output / 'tests.log').read_text(encoding='utf-8')
    validate_std_tests(normal)
    for name in CONTROL_TESTS:
        if not re.search(r'test [^\r\n]*' + name + r' \.\.\. ok', normal):
            raise EvidenceError('S6 controller test absent: ' + name)
    tests = sum(map(int, re.findall(r'test result: ok\. (\d+) passed;', normal)))
    if tests < 3194:
        raise EvidenceError('S6 core regression test count decreased')
    clippy = 0
    for path in output.glob('clippy-*.log'):
        text = path.read_text(encoding='utf-8')
        counts = re.findall(r'passed checks: (\d+), failed checks: (\d+), skipped checks: 0', text)
        if not counts or any(int(failed) for _, failed in counts):
            raise EvidenceError('S6 Clippy matrix result missing: ' + path.name)
        clippy += sum(int(passed) for passed, _ in counts)
    p3 = load(BUNDLE / 's3/protocol.json')
    directory = output / 's3-regression'
    stress = validate_s3_log((directory / 'run.log').read_text(encoding='utf-8'),
        (directory / 'irq.trace').read_text(encoding='utf-8'), p3)
    saved = load(directory / 'validation.json')
    if any(saved[k] != v for k, v in stress.items()):
        raise EvidenceError('S6 native stress derived records differ')
    if saved['host_readback'] != verify_data_image(directory / 'images-data/s1-data.img', p3):
        raise EvidenceError('S6 native baseline data differs')
    if saved['stress_readback'] != verify_stress_image(directory / 'images-data/s1-data.img'):
        raise EvidenceError('S6 native stress data differs')
    resources = load(directory / 'qemu.resources.json')
    validate_qemu_record(resources, p3)
    isolated_boot(resources, directory)
    if resources != saved['qemu']:
        raise EvidenceError('S6 stress resource record differs')
    p5 = load(BUNDLE / 's5/protocol.json')
    frozen = load(original / 'frozen-config.json')
    phases = 0
    boot_identity = []
    for label, stage in (('s5-diagnostic', 0), ('s5-frozen-smoke', 2)):
        directory = output / label
        config = configuration(stage, 1, p5, frozen if stage else None)
        value = validate_log((directory / 'run.log').read_text(encoding='utf-8'), config)
        saved = load(directory / 'validation.json')
        if any(value[k] != saved[k] for k in ('config', 'phases', 'epochs', 'sequences')):
            raise EvidenceError('S6 S5 raw-log replay differs: ' + label)
        if verify_image(directory / 'images-data/s1-data.img', config) != saved['readback']:
            raise EvidenceError('S6 S5 host readback differs: ' + label)
        record = load(directory / 'qemu.resources.json')
        validate_qemu_record(record, p5)
        isolated_boot(record, directory)
        if record != saved['qemu'] or saved['log_sha256'] != sha256(directory / 'run.log'):
            raise EvidenceError('S6 S5 boot record differs')
        if stage == 0:
            irqs = len(re.findall(r'pci_nvme_irq_(?:msix|pin)\b', (directory / 'irq.trace').read_text(encoding='utf-8')))
            if irqs <= 0 or irqs != saved['irq_events']:
                raise EvidenceError('S6 native IRQ trace missing')
        elif '-trace' in record['argv']:
            raise EvidenceError('frozen smoke unexpectedly enabled tracing')
        boot_identity.append({k: v['sha256'] for k, v in record['boot_artifacts'].items()})
        phases += len(value['phases'])
    if boot_identity[0] != boot_identity[1]:
        raise EvidenceError('S6 S5 diagnostic and frozen-smoke binaries differ')
    if sha256(output / 'upstream.bundle') != accepted['upstream_bundle_sha256']:
        raise EvidenceError('S6 upstream bundle changed')
    bundle_meta = load(output / 'upstream-bundle.json')
    if bundle_meta['bundle_sha256'] != accepted['upstream_bundle_sha256'] or bundle_meta['snapshot_boundary'] != [rebuilt['base_commit']]:
        raise EvidenceError('S6 upstream bundle shallow boundary/hash differs')
    result = dict(status='passed', stage='S6-independent-review', commands_verified=command_count,
        clippy_checks=clippy, regression_test_executions=tests, reconstructed_files=len(expected),
        stress_requests=stress['total']['requests'], native_boots=3, s5_phases=phases,
        input_manifest_sha256=sha256(output / 'runner-inputs/manifest.json'),
        acceptance_sha256=sha256(output / 'acceptance.json'),
        note='Fresh correctness checks; not a replacement or extra repetition for the frozen S4/S5 performance study.')
    save(output / 'review.json', result)
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('historical', 'native'))
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    print(json.dumps(historical(args.directory) if args.action == 'historical' else review(args.directory), indent=2))
