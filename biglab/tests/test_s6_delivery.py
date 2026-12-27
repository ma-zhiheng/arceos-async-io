"""Verifier sensitivity tests; synthetic artifacts are never native evidence."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from s6_delivery import verify_manifest, resolve_member
from s1_evidence import EvidenceError
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reproduce import numeric_equal
import s6_bootstrap


class DeliveryVerifier(unittest.TestCase):
    def test_checkpoint_mapping_cannot_change_control_parameters(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            evidence = root / 'results/s5/new-run'
            evidence.mkdir(parents=True)
            (root / 's6').mkdir()
            metadata = root / 's6/s3-checkpoint.json'
            metadata.write_text(json.dumps({'commit': 'new-local-commit'}), encoding='utf-8')
            mapping = dict(checkpoint_mapping=True, effective_checkpoint='new-local-commit',
                content_metadata_sha256=hashlib.sha256(metadata.read_bytes()).hexdigest())
            (evidence / 'portable-replay.json').write_text(json.dumps(mapping), encoding='utf-8')
            (evidence / 'acceptance.json').write_text(json.dumps({'protocol':
                {'s3_checkpoint': 'new-local-commit', 'period_ns': 999}}), encoding='utf-8')
            reviewer = SimpleNamespace(s5=SimpleNamespace(PROTOCOL={'s3_checkpoint': 'old-commit', 'period_ns': 500}))
            with patch.object(s6_bootstrap, 'BUNDLE', root), patch('importlib.import_module', return_value=reviewer):
                with self.assertRaises(EvidenceError):
                    s6_bootstrap.review_replay('s5', evidence)

    def test_export_replay_accepts_platform_line_endings_but_rejects_changed_values(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for suffix, original, equivalent, changed in (
                ('.json', b'{"count": 4}\r\n', b'{"count": 4}\n', b'{"count": 5}\n'),
                ('.csv', b'count,value\r\n4,2.5\r\n', b'count,value\n4,2.5\n', b'count,value\n5,2.5\n'),
            ):
                left, right = root / ('a' + suffix), root / ('b' + suffix)
                left.write_bytes(original)
                right.write_bytes(equivalent)
                self.assertTrue(numeric_equal(left, right))
                right.write_bytes(changed)
                self.assertFalse(numeric_equal(left, right))

    def test_frozen_file_change_and_missing_file_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 's6').mkdir()
            (root / 'code.rs').write_bytes(b'correct')
            manifest = dict(file_count=1, files={'code.rs': dict(bytes=7, sha256=hashlib.sha256(b'correct').hexdigest())})
            (root / 's6/submission-manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
            self.assertEqual(verify_manifest(root)['files'], 1)
            (root / 'code.rs').write_bytes(b'changed')
            with self.assertRaises(EvidenceError):
                verify_manifest(root)
            (root / 'code.rs').unlink()
            with self.assertRaises(EvidenceError):
                verify_manifest(root)

    def test_manifest_cannot_escape_its_extraction_root(self):
        with tempfile.TemporaryDirectory() as temp:
            for name in ('../escape', '/absolute', 'C:/outside', '..\\outside', ''):
                with self.subTest(name=name), self.assertRaises(EvidenceError):
                    resolve_member(Path(temp), name)


if __name__ == '__main__':
    unittest.main()
