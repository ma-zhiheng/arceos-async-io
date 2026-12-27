"""Host protocol checks; synthetic input never counts as guest execution."""
import copy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from s1_evidence import EvidenceError
from s2_evidence import BATCH_TEST, GROUP_TEST, validate_s2_log, validate_std_tests

PROTOCOL = json.loads((Path(__file__).resolve().parents[1] / 's2/protocol.json').read_text())


class S2EvidenceTests(unittest.TestCase):
    def test_same_executor_actual_pending_and_full_batch_results_are_mandatory(self):
        output = '''S2_CONFIG device=nvme role=isolated-data block_size=512 disk_bytes=134217728 io_bytes=65536 active_bytes=16777216 start_lba=128 batch=4 mode=async-batch axtest=0
S2_AUTH readonly=1 invalid_plans=7 cached_owner=1 direct_owner=1 rejected_device_io=0
S2_PROGRESS executor_owner=7 compute_owner=7 io_owner=7 polls=100 pending=50 wakes=40 compute_chunks=300 pending_chunks=200 checksum=123 compute_done=1
S2_RUNTIME reads=256 writes=256 read_sectors=32768 write_sectors=32768 submitted=513 completed=513 failed=0 inflight=0
S2_DATA verified_bytes=16777216 ordered_results=512 errors=0
S2_IO phase=write batches=64 calls=256 bytes=16777216 wall_ns=1000000
S2_IO phase=read batches=64 calls=256 bytes=16777216 wall_ns=1000000
S2_PASS
'''
        trace = 'pci_nvme_irq_msix raising MSI-X IRQ vector 1\n'
        validate_s2_log(output, trace, PROTOCOL)
        for old, new in [('pending=50', 'pending=0'), ('pending_chunks=200', 'pending_chunks=0'),
                         ('compute_owner=7', 'compute_owner=8'), ('axtest=0', 'axtest=1'),
                         ('ordered_results=512', 'ordered_results=511'), ('completed=513', 'completed=512'),
                         ('rejected_device_io=0', 'rejected_device_io=1'), ('S2_PASS', 'S2_SKIPPED')]:
            with self.subTest(old=old):
                with self.assertRaises(EvidenceError):
                    validate_s2_log(output.replace(old, new), trace, PROTOCOL)
        with self.assertRaises(EvidenceError):
            validate_s2_log(output + 'S2_FAIL example\n', trace, PROTOCOL)
        text = f'test x::{GROUP_TEST} ... ok\ntest x::{BATCH_TEST} ... ok\nok: ax-block\nall std tests passed\n'
        validate_std_tests(text)
        with self.assertRaises(EvidenceError):
            validate_std_tests(text.replace(f'test x::{BATCH_TEST} ... ok', 'running 0 tests'))


if __name__ == '__main__':
    unittest.main()
