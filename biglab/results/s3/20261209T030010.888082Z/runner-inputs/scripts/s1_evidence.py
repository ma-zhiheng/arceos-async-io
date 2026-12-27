"""Validate S1 evidence. Synthetic checks never count as QEMU acceptance."""
from __future__ import annotations

import hashlib
import re
import struct
from pathlib import Path


class EvidenceError(ValueError):
    """A required observed postcondition is absent or inconsistent."""


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def validate_log(text: str, trace: str, protocol: dict) -> dict:
    if re.search(r'(?i)\bpanic(?:ked)?\b|S1_FAIL|\bS1_SKIP(?:PED)?\b', text):
        raise EvidenceError('guest reported failure or skipped required work')
    if len(re.findall(r'^S1_PASS\s*$', text, re.M)) != 1:
        raise EvidenceError('exactly one complete S1_PASS marker is required')
    records = {}
    for name in ('CONFIG', 'RUNTIME', 'MEMORY', 'DATA'):
        rows = re.findall(r'^S1_' + name + r' ([^\r\n]+)', text, re.M)
        if len(rows) != 1:
            raise EvidenceError(f'expected one {name} record')
        records[name.lower()] = dict(re.findall(r'(\w+)=([^\s]+)', rows[0]))
    config = records['config']
    expected = {
        'device': 'nvme', 'role': 'isolated-data', 'block_size': protocol['block_size'],
        'disk_bytes': protocol['data_disk_mib'] * 1024 * 1024,
        'io_bytes': protocol['io_bytes'], 'active_bytes': protocol['active_bytes'],
        'start_lba': protocol['start_lba'],
        'window': protocol['original_pipeline_windows'], 'mode': 'original-sync',
    }
    for name, value in expected.items():
        if config.get(name) != str(value):
            raise EvidenceError(f'unexpected guest configuration: {name}')
    phases = {}
    for row in re.findall(r'^S1_IO ([^\r\n]+)', text, re.M):
        values = dict(re.findall(r'(\w+)=([^\s]+)', row))
        phase = values.pop('phase', '')
        if phase in phases or phase not in ('read', 'write'):
            raise EvidenceError('missing, duplicate or unknown I/O phase')
        try:
            values = {key: int(value) for key, value in values.items()}
            if values['calls'] != protocol['active_bytes'] // protocol['io_bytes']:
                raise EvidenceError('wrong number of measured operations')
            if values['bytes'] != protocol['active_bytes']:
                raise EvidenceError('wrong measured byte count')
            if not 0 < values['p50_ns'] <= values['p99_ns'] <= values['io_sum_ns'] <= values['wall_ns']:
                raise EvidenceError('inconsistent latency or time totals')
        except (ValueError, KeyError) as error:
            raise EvidenceError(f'invalid I/O record: {error}') from error
        values['validated_wall_mib_s'] = values['bytes'] / 1048576 / (values['wall_ns'] / 1e9)
        phases[phase] = values
    if set(phases) != {'read', 'write'}:
        raise EvidenceError('both read and write measurements are required')
    try:
        runtime = {key: int(value) for key, value in records['runtime'].items()}
        calls = protocol['active_bytes'] // protocol['io_bytes']
        sectors = protocol['active_bytes'] // 512
        if runtime['reads'] < calls or runtime['writes'] < calls:
            raise EvidenceError('device request counts do not cover the workload')
        if runtime['read_sectors'] < sectors or runtime['write_sectors'] < sectors:
            raise EvidenceError('device sector counts do not cover the workload')
        if runtime['submitted'] != runtime['completed'] or runtime['completed'] < 2 * calls:
            raise EvidenceError('accepted requests were not all completed')
        if runtime['failed'] != 0 or runtime['inflight'] != 0:
            raise EvidenceError('failed or outstanding requests remain')
        if int(records['data']['verified_bytes']) != protocol['active_bytes'] or int(records['data']['errors']) != 0:
            raise EvidenceError('full data verification did not pass')
        records['memory'] = {key: int(value) for key, value in records['memory'].items()}
    except (ValueError, KeyError) as error:
        raise EvidenceError(f'invalid accounting record: {error}') from error
    irq_events = len(re.findall(r'\bpci_nvme_irq_(?:msix|pin)\b', trace))
    if irq_events == 0:
        raise EvidenceError('no raised NVMe IRQ was observed in QEMU trace')
    records.update(phases=phases, runtime=runtime, raised_nvme_irqs=irq_events)
    return records


def verify_data_image(path: Path, protocol: dict) -> dict:
    if path.stat().st_size != protocol['data_disk_mib'] * 1048576:
        raise EvidenceError('data image size changed')
    start = protocol['start_lba'] * protocol['block_size']
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        header = protocol['header'].encode()
        if stream.read(len(header)) != header:
            raise EvidenceError('data-disk identity changed')
        stream.seek(start)
        for offset in range(start, start + protocol['active_bytes'], protocol['io_bytes']):
            actual = stream.read(protocol['io_bytes'])
            expected = b''.join(struct.pack('<Q', protocol['seed'] ^ word)
                                for word in range(offset // 8, (offset + protocol['io_bytes']) // 8))
            if actual != expected:
                raise EvidenceError(f'host readback mismatch at byte {offset}')
            digest.update(actual)
    return {'verified_bytes': protocol['active_bytes'], 'extent_sha256': digest.hexdigest()}


def validate_qemu_record(record: dict, protocol: dict) -> None:
    args = record['argv']
    for option, value in (('-m', f"{protocol['guest_memory_mib']}M"), ('-smp', str(protocol['vcpus']))):
        if option not in args or args[args.index(option) + 1] != value:
            raise EvidenceError(f'actual QEMU {option} does not match the protocol')
    if not record.get('kernel_sha256') or record.get('max_rss_kib', 0) <= 0:
        raise EvidenceError('missing actual kernel identity or QEMU resource measurement')
