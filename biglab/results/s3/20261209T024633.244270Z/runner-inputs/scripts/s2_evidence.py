"""Validate actual S2 output; host examples are never guest acceptance."""
from __future__ import annotations

import re

from s1_evidence import EvidenceError


def validate_s2_log(text: str, trace: str, protocol: dict) -> dict:
    if re.search(r'(?i)\bpanic(?:ked)?\b|S2_FAIL|\bS2_SKIP(?:PED)?\b', text):
        raise EvidenceError('guest failed or skipped required S2 work')
    if len(re.findall(r'^S2_PASS\s*$', text, re.M)) != 1:
        raise EvidenceError('one complete S2_PASS is required')
    records = {}
    for name in ('AUTH', 'CONFIG', 'PROGRESS', 'RUNTIME', 'DATA'):
        rows = re.findall(r'^S2_' + name + r' ([^\r\n]+)', text, re.M)
        if len(rows) != 1:
            raise EvidenceError(f'one {name} record is required')
        records[name.lower()] = dict(re.findall(r'(\w+)=([^\s]+)', rows[0]))
    expected = dict(device='nvme', role='isolated-data', block_size=protocol['block_size'],
                    disk_bytes=protocol['data_disk_mib'] * 1048576,
                    io_bytes=protocol['io_bytes'], active_bytes=protocol['active_bytes'],
                    start_lba=protocol['start_lba'], batch=protocol['batch_requests'],
                    mode='async-batch', axtest=0)
    for key, value in expected.items():
        if records['config'].get(key) != str(value):
            raise EvidenceError(f'wrong S2 configuration: {key}')
    try:
        for name in ('auth', 'progress', 'runtime', 'data'):
            records[name] = {k: int(v) for k, v in records[name].items()}
        auth, progress, runtime, data = (records[k] for k in ('auth', 'progress', 'runtime', 'data'))
        if any(auth[k] != 1 for k in ('readonly', 'cached_owner', 'direct_owner')) or auth['invalid_plans'] < 7 or auth['rejected_device_io'] != 0:
            raise EvidenceError('authorization/rejection contract did not pass')
        if not 0 < progress['executor_owner'] == progress['compute_owner'] == progress['io_owner']:
            raise EvidenceError('compute and I/O did not use one executor owner')
        if progress['pending'] <= 0 or progress['wakes'] <= 0 or progress['pending_chunks'] <= 0:
            raise EvidenceError('actual Pending/wake/peer progress evidence is missing')
        if not progress['pending'] <= progress['polls'] or not progress['pending_chunks'] <= progress['compute_chunks'] or progress['compute_done'] != 1:
            raise EvidenceError('inconsistent coroutine progress or unfinished peer')
        calls = protocol['active_bytes'] // protocol['io_bytes']
        sectors = protocol['active_bytes'] // 512
        if runtime['reads'] != calls or runtime['writes'] != calls or runtime['read_sectors'] != sectors or runtime['write_sectors'] != sectors:
            raise EvidenceError('device counters do not cover the exact workload')
        if runtime['submitted'] != runtime['completed'] or runtime['completed'] < 2 * calls or runtime['failed'] != 0 or runtime['inflight'] != 0:
            raise EvidenceError('accepted I/O did not retire successfully')
        if data['verified_bytes'] != protocol['active_bytes'] or data['ordered_results'] != 2 * calls or data['errors'] != 0:
            raise EvidenceError('ordered result/data validation is incomplete')
        phases = {}
        for row in re.findall(r'^S2_IO ([^\r\n]+)', text, re.M):
            values = dict(re.findall(r'(\w+)=([^\s]+)', row))
            phase = values.pop('phase')
            if phase in phases or phase not in ('write', 'read'):
                raise EvidenceError('unknown or duplicate I/O phase')
            values = {k: int(v) for k, v in values.items()}
            if values['calls'] != calls or values['batches'] * protocol['batch_requests'] != calls or values['bytes'] != protocol['active_bytes'] or values['wall_ns'] <= 0:
                raise EvidenceError('wrong batched workload or measurement')
            values['wall_mib_s'] = values['bytes'] / 1048576 / (values['wall_ns'] / 1e9)
            phases[phase] = values
        if set(phases) != {'write', 'read'}:
            raise EvidenceError('both data directions are required')
    except (ValueError, KeyError) as error:
        raise EvidenceError(f'invalid S2 record: {error}') from error
    irqs = len(re.findall(r'\bpci_nvme_irq_(?:msix|pin)\b', trace))
    if irqs == 0:
        raise EvidenceError('no raised NVMe IRQ was recorded')
    return dict(**records, phases=phases, raised_nvme_irqs=irqs)


GROUP_TEST = 'async_group_drains_ordered_results_across_out_of_order_failure_and_notifications'
BATCH_TEST = 'async_batch_admission_is_atomic_cancellation_safe_and_wakes_for_enough_space'


def validate_std_tests(text: str) -> dict:
    if 'all std tests passed' not in text or 'ok: ax-block' not in text:
        raise EvidenceError('project std runner did not pass the affected block package')
    for name in (GROUP_TEST, BATCH_TEST):
        if not re.search(r'test [^\r\n]*' + name + r' \.\.\. ok', text):
            raise EvidenceError(f'the required deterministic test did not execute: {name}')
    return {'status': 'passed', 'required_tests': [GROUP_TEST, BATCH_TEST]}
