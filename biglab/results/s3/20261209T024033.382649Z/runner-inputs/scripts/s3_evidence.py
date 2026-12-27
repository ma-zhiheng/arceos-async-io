"""Validate native S3 output and independently reread each stress extent."""
from __future__ import annotations
import hashlib
from pathlib import Path
import re
import struct
from s1_evidence import EvidenceError
from s2_evidence import validate_s2_log, validate_std_tests as validate_s2_tests

GROUP_TEST = 'quota_retains_results_and_quarantine_until_last_resource_owner'
REQUIRED_TESTS = [GROUP_TEST, 'dma_payload_charge_matches_page_rounding_without_charging_address_alignment', 'quota_fifo_cancel_close_and_window_changes_preserve_bounds',
    'retained_dma_follows_cpu_prepared_inflight_completed_and_failed_release',
    'dropping_async_completion_receiver_keeps_enqueued_submission',
    'data_admission_waits_on_flush_and_rolls_back_when_cancelled',
    'flush_admission_holds_and_rolls_back_while_draining_data',
    'async_data_submit_waiting_on_full_channel_returns_dma_when_device_fails']
CASES = [(4, 1, 96), (4, 2, 96), (4, 4, 96), (4, 8, 96), (8, 4, 32)]


def validate_locked_entries(before: dict, after: dict) -> dict:
    """Permit only the documented host-test provider edge, with versions fixed."""
    changed = []
    for identity, original in before.items():
        actual = after.get(identity)
        if actual == original:
            continue
        expected = dict(original)
        expected['dependencies'] = sorted([*original.get('dependencies', []), 'ax-runtime'])
        if original['name'] != 'dma-api' or actual != expected:
            raise EvidenceError('an unexpected original locked package entry changed: ' + repr(identity))
        changed.append(dict(package='dma-api', version=original['version'],
            change='add existing workspace ax-runtime as a host-only dev dependency for synchronization interfaces'))
    return dict(original_locked_entries_unchanged=len(before)-len(changed),
                intentional_locked_entry_changes=changed)


def rows(text: str, tag: str) -> list[dict]:
    return [{k: int(v) for k, v in re.findall(r'(\w+)=(\d+)', line)}
            for line in re.findall(r'^S3_' + tag + r' ([^\r\n]+)', text, re.M)]


def one(text: str, tag: str) -> dict:
    result = rows(text, tag)
    if len(result) != 1:
        raise EvidenceError(f'exactly one S3 {tag} record is required')
    return result[0]


def validate_s3_log(text: str, trace: str, protocol: dict) -> dict:
    inherited = validate_s2_log(text, trace, protocol)
    if 'S3_FAIL' in text or len(re.findall(r'^S3_PASS\s*$', text, re.M)) != 1:
        raise EvidenceError('S3 did not complete exactly once')
    stress = rows(text, 'STRESS')
    if len(stress) != len(CASES):
        raise EvidenceError('missing fixed-window/multi-producer cases')
    try:
        for phase, (record, (producers, window, iterations)) in enumerate(zip(stress, CASES)):
            expected = dict(phase=phase, producers=producers, window=window, iterations=iterations,
                requests=producers * window * iterations * 2, per_producer=window * iterations * 2,
                quota=32768, final_bytes=0, final_requests=0, final_batches=0,
                final_waiters=0, quarantined=0, errors=0, reads=producers * window * iterations,
                writes=producers * window * iterations, failed=0, inflight=0)
            if any(record[k] != v for k, v in expected.items()):
                raise EvidenceError(f'incorrect S3 workload/accounting in phase {phase}')
            if not 0 < record['peak_bytes'] <= record['quota'] or not 0 < record['peak_requests'] <= 16:
                raise EvidenceError('shared physical-page/request quota was exceeded')
            if not 0 <= record['peak_waiters'] <= 64 or (window >= 4 and record['peak_waiters'] == 0):
                raise EvidenceError('bounded contended admission was not demonstrated')
        lifecycle = one(text, 'LIFECYCLE')
        for key, expected in dict(rounded_512_to=4096, nonpow2_12288_to=16384, delayed_result=1, cpu_escape_retained=1,
            canceled_waiter=1, canceled_accepted=1, close_wakes=1, final_bytes=0,
            final_requests=0, final_waiters=0).items():
            if lifecycle[key] != expected:
                raise EvidenceError('incomplete cancellation/result lifecycle proof')
        total = one(text, 'TOTAL')
        if total != dict(requests=sum(r['requests'] for r in stress), data_errors=0,
                         unexpected_timeouts=0, axtest=0) or total['requests'] < protocol['stress_min_requests']:
            raise EvidenceError('insufficient real normal-application stress')
        shutdown = one(text, 'SHUTDOWN')
        if shutdown['irqs_released'] <= 0 or shutdown['waiter_wakes'] <= 0:
            raise EvidenceError('native IRQ shutdown/wakeup evidence is missing')
        for key, expected in dict(accepted_terminal=1, closed=1, final_bytes=0,
            final_requests=0, final_waiters=0, quarantined=0).items():
            if shutdown[key] != expected:
                raise EvidenceError('native shutdown did not settle accepted resources')
        if shutdown['successful'] not in (0, 1):
            raise EvidenceError('invalid native shutdown race result')
    except KeyError as error:
        raise EvidenceError(f'missing S3 field {error}') from error
    return dict(regression_s2=inherited, stress=stress, lifecycle=lifecycle, total=total, shutdown=shutdown)


def validate_std_tests(text: str) -> dict:
    inherited = validate_s2_tests(text)
    if 'ok: dma-api' not in text or 'ok: axklib' not in text:
        raise EvidenceError('affected DMA package did not pass the project runner')
    for name in REQUIRED_TESTS:
        if not re.search(r'test [^\r\n]*' + name + r' \.\.\. ok', text):
            raise EvidenceError('required S3 deterministic test did not execute: ' + name)
    return dict(status='passed', required_tests=REQUIRED_TESTS, inherited=inherited)


def verify_stress_image(path: Path) -> dict:
    digest = hashlib.sha256()
    verified = 0
    start = (128 + 16 * 1024 * 1024 // 512) * 512
    with path.open('rb') as stream:
        for phase, (producers, window, iterations) in enumerate(CASES):
            for producer in range(producers):
                for lane in range(window):
                    global_lane = producer * 8 + lane
                    base = start + (phase * 64 + (global_lane * 13) % 64) * 8192
                    random = 0x5333444D415F494F ^ (phase << 32) ^ global_lane
                    last = [None, None]
                    for iteration in range(iterations):
                        random = (random ^ (random << 13)) & ((1 << 64) - 1)
                        random ^= random >> 7
                        random = (random ^ (random << 17)) & ((1 << 64) - 1)
                        last[random & 1] = iteration
                    for slot, iteration in enumerate(last):
                        if iteration is None:
                            raise EvidenceError('seeded random trace did not visit both lane slots')
                        tag = 0x5333444D415F494F ^ (phase << 56) ^ (global_lane << 40) ^ (iteration << 16)
                        expected = b''.join(struct.pack('<Q', tag ^ word) for word in range(512))
                        stream.seek(base + slot * 4096)
                        actual = stream.read(4096)
                        if actual != expected:
                            raise EvidenceError(f'S3 host readback failed at phase={phase}, producer={producer}, lane={lane}, slot={slot}')
                        digest.update(actual)
                        verified += len(actual)
    return dict(verified_bytes=verified, extent_sha256=digest.hexdigest())
