"""Validator regressions. These fixtures never count as a guest run."""
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from s1_evidence import EvidenceError
from s3_evidence import CASES, REQUIRED_TESTS, validate_s3_log, validate_std_tests, verify_stress_image, validate_locked_entries

PROTOCOL = json.loads((Path(__file__).resolve().parents[1] / 's3/protocol.json').read_text(encoding='utf-8'))
S2 = '''S2_CONFIG device=nvme role=isolated-data block_size=512 disk_bytes=134217728 io_bytes=65536 active_bytes=16777216 start_lba=128 batch=4 mode=async-batch axtest=0
S2_AUTH readonly=1 invalid_plans=7 cached_owner=1 direct_owner=1 rejected_device_io=0
S2_PROGRESS executor_owner=7 compute_owner=7 io_owner=7 polls=100 pending=50 wakes=40 compute_chunks=300 pending_chunks=200 checksum=123 compute_done=1
S2_RUNTIME reads=256 writes=256 read_sectors=32768 write_sectors=32768 submitted=513 completed=513 failed=0 inflight=0
S2_DATA verified_bytes=16777216 ordered_results=512 errors=0
S2_IO phase=write batches=64 calls=256 bytes=16777216 wall_ns=1000000
S2_IO phase=read batches=64 calls=256 bytes=16777216 wall_ns=1000000
S2_PASS
'''


class S3EvidenceTests(unittest.TestCase):
    def test_only_the_intentional_host_test_provider_lock_edge_is_allowed(self):
        identity = ('dma-api', '0.10.2', 'workspace')
        old = dict(name='dma-api', version='0.10.2', dependencies=['ax-sync'])
        new = dict(old, dependencies=['ax-runtime', 'ax-sync'])
        result = validate_locked_entries({identity: old}, {identity: new})
        self.assertEqual(len(result['intentional_locked_entry_changes']), 1)
        for invalid in (dict(new, version='0.10.3'), dict(new, dependencies=['ax-runtime']),
                        dict(new, dependencies=['ax-runtime', 'ax-sync', 'some-new-package'])):
            with self.assertRaises(EvidenceError):
                validate_locked_entries({identity: old}, {identity: invalid})

    def test_caps_workload_lifetime_shutdown_and_executed_tests_are_required(self):
        lines = [S2]
        for phase, (producers, window, iterations) in enumerate(CASES):
            calls = producers * window * iterations
            lines.append(f'S3_STRESS phase={phase} producers={producers} window={window} iterations={iterations} '
                f'requests={2*calls} per_producer={2*window*iterations} quota=32768 peak_bytes=32768 '
                f'peak_requests=8 peak_waiters=24 final_bytes=0 final_requests=0 final_batches=0 '
                f'final_waiters=0 quarantined=0 errors=0 reads={calls} writes={calls} failed=0 inflight=0')
        lines += ['S3_LIFECYCLE rounded_512_to=4096 nonpow2_12288_to=16384 delayed_result=1 cpu_escape_retained=1 canceled_waiter=1 '
            'canceled_accepted=1 close_wakes=1 final_bytes=0 final_requests=0 final_waiters=0',
            'S3_TOTAL requests=13568 data_errors=0 unexpected_timeouts=0 axtest=0',
            'S3_SHUTDOWN irqs_released=6 waiter_wakes=1 accepted_terminal=1 successful=1 closed=1 '
            'final_bytes=0 final_requests=0 final_waiters=0 quarantined=0', 'S3_PASS']
        output = '\n'.join(lines) + '\n'
        trace = 'pci_nvme_irq_msix raising MSI-X IRQ vector 1\n'
        validate_s3_log(output, trace, PROTOCOL)
        for before, after in [('peak_bytes=32768', 'peak_bytes=32769'), ('peak_requests=8', 'peak_requests=17'),
            ('peak_waiters=24','peak_waiters=0'), ('rounded_512_to=4096','rounded_512_to=512'),
            ('cpu_escape_retained=1','cpu_escape_retained=0'), ('nonpow2_12288_to=16384','nonpow2_12288_to=12288'), ('close_wakes=1','close_wakes=0'),
            ('requests=13568','requests=9999'), ('axtest=0','axtest=1'), ('irqs_released=6','irqs_released=0'),
            ('waiter_wakes=1','waiter_wakes=0'), ('accepted_terminal=1','accepted_terminal=0'),
            ('final_bytes=0','final_bytes=4096'), ('S3_PASS','S3_PENDING')]:
            with self.subTest(before=before):
                with self.assertRaises(EvidenceError):
                    validate_s3_log(output.replace(before, after), trace, PROTOCOL)
        test_log = 'all std tests passed\nok: ax-block\nok: dma-api\nok: axklib\n'
        from s2_evidence import GROUP_TEST, BATCH_TEST
        for name in [*REQUIRED_TESTS, GROUP_TEST, BATCH_TEST]:
            test_log += f'test module::{name} ... ok\n'
        validate_std_tests(test_log)
        with self.assertRaises(EvidenceError):
            validate_std_tests(test_log.replace(REQUIRED_TESTS[2], 'some_other_test'))

    def test_host_readback_checks_all_final_stress_regions(self):
        with tempfile.TemporaryDirectory(prefix='s3-validator-') as temporary:
            path = Path(temporary) / 'fixture.img'
            start = (128 + 16 * 1024 * 1024 // 512) * 512
            with path.open('wb') as stream:
                for phase, (producers, window, iterations) in enumerate(CASES):
                    for producer in range(producers):
                        for lane in range(window):
                            identity = producer * 8 + lane
                            random = 0x5333444D415F494F ^ (phase << 32) ^ identity
                            for iteration in range(iterations):
                                random ^= random << 13; random &= 0xffffffffffffffff
                                random ^= random >> 7
                                random ^= random << 17; random &= 0xffffffffffffffff
                                stream.seek(start + (phase * 64 + (identity * 13) % 64) * 8192 + (random & 1) * 4096)
                                tag = 0x5333444D415F494F ^ (phase << 56) ^ (identity << 40) ^ (iteration << 16)
                                stream.write(b''.join(struct.pack('<Q', tag ^ word) for word in range(512)))
            self.assertEqual(verify_stress_image(path)['verified_bytes'], 753664)
            with path.open('r+b') as stream:
                stream.seek(start + 4 * 64 * 8192)
                stream.write(b'corrupt!')
            with self.assertRaises(EvidenceError):
                verify_stress_image(path)


if __name__ == '__main__':
    unittest.main()
