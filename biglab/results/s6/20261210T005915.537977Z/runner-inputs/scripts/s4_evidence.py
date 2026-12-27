"""Validate S4 observations and derive latency statistics from bounded bins."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import re
import struct

from s1_evidence import EvidenceError

SEED = 0x5334494F5F323032
HEADER = b'ARCEOS_S4_DATA_DISK_V1\n'
START = 128 * 512
LENGTH = 16 * 1048576
CONFIRM = [0, 1, *range(5, 20)]
HISTOGRAM_TEST = 'quantiles_preserve_rank_and_boundaries_without_storing_samples'


def bin_bounds(index: int) -> tuple[int, int]:
    if not isinstance(index, int) or not 0 <= index < 2049:
        raise EvidenceError('invalid histogram bin')
    if index == 0:
        return 0, 0
    exponent, part = divmod(index - 1, 32)
    base = 1 << exponent
    return base + (base * part + 31) // 32, min((1 << 64)-1, base + (base * (part+1)+31)//32-1)


def histogram(record: dict, expected_count: int) -> dict:
    count, total, maximum = (record[k] for k in ('count', 'sum', 'max'))
    bins = record['bins']
    if count != expected_count or any(not isinstance(v, int) or v < 0 for v in (count, total, maximum)):
        raise EvidenceError('invalid histogram totals or sample count')
    if [i for i, _ in bins] != sorted({i for i, _ in bins}) or any(not isinstance(n,int) or n <= 0 for _, n in bins):
        raise EvidenceError('histogram bins are unordered, duplicate or empty')
    if sum(n for _, n in bins) != count:
        raise EvidenceError('histogram count does not equal bins')
    bounds = [(bin_bounds(i), n) for i, n in bins]
    if not sum(a*n for (a, _), n in bounds) <= total <= sum(b*n for (_, b), n in bounds):
        raise EvidenceError('histogram sum outside its bin bounds')
    if not count and maximum != 0:
        raise EvidenceError('empty histogram has a nonzero maximum')
    if count and not bounds[-1][0][0] <= maximum <= bounds[-1][0][1]:
        raise EvidenceError('histogram maximum outside its last bin')
    result = dict(count=count, mean_ns=total/count if count else None, max_ns=maximum)
    for percent in (50, 95, 99):
        seen, target = 0, (count*percent+99)//100
        result[f'p{percent}_ns'] = None
        for (_, upper), n in bounds:
            seen += n
            if seen >= target:
                result[f'p{percent}_ns'] = upper
                break
    return result


def expected_ids(phase: int, backend: int) -> list[int]:
    return [0] if backend == 0 else [6] if phase == 0 else list(range(20)) if phase == 1 else CONFIRM


def validate_log(text: str, phase: int, repetition: int, backend: int) -> list[dict]:
    if 'S4_FAIL' in text or re.search(r'(?i)\bpanic(?:ked)?\b', text) or len(re.findall(r'^S4_PASS\s*$', text, re.M)) != 1:
        raise EvidenceError('S4 application did not finish successfully exactly once')
    if len(re.findall(r'^S4_SCHEMA version=2 retirement=1\s*$',text,re.M)) != 1:
        raise EvidenceError('missing retirement-aware measurement schema')
    if phase == 0 and backend == 1:
        probe = re.findall(r'^S4_RETIRE_PROBE held=4096 yields=(\d+) final_bytes=0 final_requests=0\s*$',text,re.M)
        if len(probe) != 1 or int(probe[0]) <= 0:
            raise EvidenceError('controlled delayed-retirement probe did not execute')
    expected_count = [128, 1024, 10240][phase]
    config = re.findall(r'^S4_CONFIG phase=(\d+) repetition=(\d+) backend=(\d+) axtest=(\d+) warm=(\d+) measured=(\d+)\s*$', text, re.M)
    if config != [tuple(map(str, (phase, repetition, backend, 0, [32,256,1024][phase], expected_count)))]:
        raise EvidenceError('phase configuration or actual axtest cfg mismatch')
    rows = [json.loads(line) for line in re.findall(r'^S4_CASE (\{[^\r\n]+\})\s*$', text, re.M)]
    if sorted(r['case'] for r in rows) != expected_ids(phase, backend):
        raise EvidenceError('missing, duplicate or unexpected measured cases')
    for row in rows:
        scenario, variant = divmod(row['case'], 5)
        values = dict(phase=phase, repetition=repetition, backend=backend, requests=expected_count,
            bytes=65536 if scenario == 0 else 4096, window=[1,1,2,4,8][variant],
            quota_limit=(8192 if scenario == 3 else 1048576) if backend else None, blocking=variant == 0,
            compute=scenario == 2, errors=0, failed=0, inflight_end=0,
            device_reads=expected_count,device_read_sectors=expected_count*(65536 if scenario == 0 else 4096)//512,
            device_writes=0,device_failures=0,device_inflight_end=0)
        if any(row.get(k) != v for k, v in values.items()):
            raise EvidenceError('workload configuration/accounting mismatch')
        if not 0 < row['io_finish_ns'] <= row['wall_ns']:
            raise EvidenceError('invalid elapsed duration')
        for name in ('e2e', 'admission', 'completion'):
            row[name+'_derived'] = histogram(row[name], expected_count if backend or name == 'e2e' else 0)
        if backend:
            if not 0 <= row['retirement_ns'] <= row['wall_ns'] or row['retirement_yields'] < 0:
                raise EvidenceError('invalid resource retirement observation')
            if row['quota_end'] != 0 or not 0 < row['dma_peak'] <= row['quota_limit']:
                raise EvidenceError('DMA quota exceeded or retained')
            if not 0 < row['requests_peak'] <= row['window'] or not 0 <= row['waiters_peak'] <= 64:
                raise EvidenceError('window/request/waiter limit exceeded')
            if row['admission']['sum'] + row['completion']['sum'] != row['e2e']['sum']:
                raise EvidenceError('time decomposition does not add up')
        elif any(row[k] is not None for k in ('dma_peak', 'requests_peak', 'waiters_peak', 'quota_end', 'polls', 'wakes')):
            raise EvidenceError('unavailable original-path measurements must be null')
        target = expected_count*4 if scenario == 2 else 0
        if row['peer_target'] != target or row['peer_chunks'] != target or not 0 <= row['peer_during_io'] <= target:
            raise EvidenceError('compute job performed unequal work')
        if target and (row['peer_max_gap_ns'] <= 0 or row['peer_checksum'] != compute_checksum(target)):
            raise EvidenceError('compute progress/checksum mismatch')
        for name in ('e2e','admission','completion'):
            for percent in (50,95,99):
                if row[name].get(f'p{percent}') != row[name+'_derived'][f'p{percent}_ns']:
                    raise EvidenceError('guest quantile differs from independently reconstructed bins')
        row['mib_s'] = expected_count*row['bytes']*1e9/row['wall_ns']/1048576
        row['iops'] = expected_count*1e9/row['wall_ns']
    return rows


_CHECKSUMS: dict[int, int] = {}
def compute_checksum(chunks: int) -> int:
    if chunks not in _CHECKSUMS:
        # Each chunk is a 7-bit rotate followed by an addition, repeated 1024
        # times. Validate the real work once per sample count, outside timing.
        value, mask = 0, (1 << 64)-1
        for _ in range(chunks):
            for word in range(1024):
                value = (((value << 7) | (value >> 57)) + (word ^ 0x5334434F4D505554)) & mask
        _CHECKSUMS[chunks] = value
    return _CHECKSUMS[chunks]


def pattern_chunk(offset: int, size: int = 1048576) -> bytes:
    return b''.join(struct.pack('<Q', SEED ^ (offset//8 + word)) for word in range(size//8))


def verify_image(path: Path, phase: int, repetition: int, backend: int) -> dict:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        if stream.read(len(HEADER)+3) != HEADER + f'{phase}{repetition}{backend}'.encode():
            raise EvidenceError('image identity/phase mismatch')
        stream.seek(START)
        for offset in range(START, START+LENGTH, 1048576):
            actual = stream.read(1048576)
            if actual != pattern_chunk(offset):
                raise EvidenceError('host readback differs from the fixed S4 dataset')
            digest.update(actual)
    return dict(verified_bytes=LENGTH, sha256=digest.hexdigest(), errors=0)
