"""Recovery must preserve partial evidence and reject changed measurement inputs."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
import s4_resume
from s1_evidence import EvidenceError, sha256


class ResumeEvidence(unittest.TestCase):
    def test_changed_snapshot_or_live_input_prevents_reuse(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            saved = root/'runner-inputs/app.rs'
            saved.parent.mkdir()
            saved.write_bytes(b'original source\n')
            current = root/'app.rs'
            current.write_bytes(saved.read_bytes())
            (saved.parent/'manifest.json').write_text(json.dumps({'app.rs': sha256(saved)}))
            with patch.object(s4_resume.s4, 'inputs', return_value={'app.rs': current}):
                s4_resume.check_inputs(root)
                for path in (saved, current):
                    path.write_bytes(b'changed source\n')
                    with self.assertRaises(EvidenceError):
                        s4_resume.check_inputs(root)
                    path.write_bytes(b'original source\n')

    def test_partial_boot_never_counts_and_incomplete_command_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root/'run.log').write_text('S4_PASS\n')
            self.assertIsNone(s4_resume.completed(root, 2, 4, 1))
            (root/'validation.json').write_text(json.dumps({'log_sha256': sha256(root/'run.log')}))
            (root/'run.command.json').write_text(json.dumps({'started_utc': 'interrupted'}))
            with self.assertRaises(EvidenceError):
                s4_resume.completed(root, 2, 4, 1)
            self.assertEqual((root/'run.log').read_text(), 'S4_PASS\n')

    def test_partial_archive_is_scoped_preserved_and_collision_safe(self):
        with tempfile.TemporaryDirectory() as temp:
            bundle = Path(temp)
            output = bundle/'results/s4/run-id'
            partial = output/'phase-2-rep-4-backend-1'
            partial.mkdir(parents=True)
            (partial/'run.log').write_bytes(b'unfinished boot\n')
            with patch.object(s4_resume.s4, 'BUNDLE', bundle):
                with self.assertRaises(EvidenceError):
                    s4_resume.archive_partial(output, bundle, 'stamp')
                archived = s4_resume.archive_partial(output, partial, 'stamp')
                self.assertEqual((archived/'run.log').read_bytes(), b'unfinished boot\n')
                self.assertFalse(partial.exists())
                partial.mkdir()
                (partial/'run.log').write_bytes(b'new attempt\n')
                with self.assertRaises(EvidenceError):
                    s4_resume.archive_partial(output, partial, 'stamp')
                self.assertEqual((partial/'run.log').read_bytes(), b'new attempt\n')


if __name__ == '__main__':
    unittest.main()
