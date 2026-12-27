"""Synthetic host tests for evidence validation, not OS execution results."""
import copy
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import s1
from s1_evidence import EvidenceError, validate_log, validate_qemu_record, verify_data_image

PROTOCOL = s1.PROTOCOL


def synthetic_guest_output():
    """Protocol example used only to test acceptance/rejection rules."""
    return '''S1_CONFIG device=nvme role=isolated-data block_size=512 disk_bytes=134217728 io_bytes=65536 active_bytes=16777216 start_lba=128 window=2 mode=original-sync
S1_IO phase=write calls=256 bytes=16777216 io_sum_ns=900000 wall_ns=1000000 p50_ns=1000 p99_ns=5000
S1_IO phase=read calls=256 bytes=16777216 io_sum_ns=900000 wall_ns=1000000 p50_ns=1000 p99_ns=5000
S1_RUNTIME reads=256 writes=256 read_sectors=32768 write_sectors=32768 submitted=513 completed=513 failed=0 inflight=0
S1_MEMORY sampled_heap_max=10000 sampled_used_pages_max=20 heap_after=10000 used_pages_after=20
S1_DATA verified_bytes=16777216 errors=0
S1_PASS
'''


class EvidenceContractTests(unittest.TestCase):
    def test_complete_evidence_is_required_and_failures_are_not_hidden_by_marker(self):
        output = synthetic_guest_output()
        trace = 'pci_nvme_irq_msix raising MSI-X IRQ vector 1\n'
        result = validate_log(output, trace, PROTOCOL)
        self.assertEqual(result['raised_nvme_irqs'], 1)
        variants = [
            (output.replace('S1_PASS', ''), trace),
            (output + 'S1_FAIL simulated\n', trace),
            (output + 'S1_SKIPPED\n', trace),
            (output.replace('reads=256', 'reads=0'), trace),
            (output.replace('completed=513', 'completed=512'), trace),
            (output.replace('errors=0', 'errors=1'), trace),
            (output.replace('io_bytes=65536', 'io_bytes=4096'), trace),
            (output.replace('role=isolated-data', 'role=root'), trace),
            (output.replace('device=nvme', 'device=nvme1n1'), trace),
            (output, 'pci_nvme_irq_masked IRQ is masked\n'),
        ]
        for invalid, irq in variants:
            with self.subTest(invalid=invalid[-90:], irq=irq):
                with self.assertRaises(EvidenceError):
                    validate_log(invalid, irq, PROTOCOL)

    def test_host_readback_detects_corruption_and_page_reordering(self):
        protocol = copy.deepcopy(PROTOCOL)
        protocol.update(data_disk_mib=1, active_bytes=8192, io_bytes=4096)
        start = protocol['start_lba'] * protocol['block_size']
        expected = b''.join(struct.pack('<Q', protocol['seed'] ^ i)
                            for i in range(start // 8, (start + protocol['active_bytes']) // 8))
        with tempfile.TemporaryDirectory() as temp:
            image = Path(temp) / 'synthetic.img'
            with image.open('wb') as stream:
                stream.truncate(1048576)
                stream.seek(0)
                stream.write(protocol['header'].encode())
                stream.seek(start)
                stream.write(expected)
            self.assertEqual(verify_data_image(image, protocol)['verified_bytes'], 8192)
            for corrupted in (expected[4096:] + expected[:4096], b'X' + expected[1:]):
                with image.open('r+b') as stream:
                    stream.seek(start)
                    stream.write(corrupted)
                with self.assertRaises(EvidenceError):
                    verify_data_image(image, protocol)

    def test_configuration_is_valid_toml_and_actual_guest_budget_is_checked(self):
        import tomllib
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / 'qemu.toml'
            s1.write_qemu(path, root / 'root.img', root / 'data.img', root / 'trace.log',
                          ['pci_nvme_irq_msix'], 'S1_PASS')
            config = tomllib.loads(path.read_text())
            self.assertEqual(config['shell_check_steps'][0]['success_regex'], ['S1_PASS'])
            import re
            self.assertTrue(re.search(config['fail_regex'][0], 'kernel panicked'))
            record = {'argv': config['args'], 'kernel_sha256': 'example', 'max_rss_kib': 1}
            validate_qemu_record(record, PROTOCOL)
            record['argv'] = [value.replace('256M', '512M') for value in config['args']]
            with self.assertRaises(EvidenceError):
                validate_qemu_record(record, PROTOCOL)


if __name__ == '__main__':
    unittest.main()
