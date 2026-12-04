import datetime as dt
import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "meeting_notes.py"
sys.path.insert(0, str(SCRIPT.parent))
spec = importlib.util.spec_from_file_location("meeting_notes", SCRIPT)
meeting_notes = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = meeting_notes
spec.loader.exec_module(meeting_notes)

VAULT = Path("/Users/anton/AI AGENT FOLDER/Second Brain")
TRANSCRIPTS = VAULT / "transcripts"


class DuplicateDetectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.local_path = next(TRANSCRIPTS.glob("*05 39 PM*2026-12-03.md"))
        cls.cloud_path = next(TRANSCRIPTS.glob("*Speaker_2*2026-12-03.md"))
        cls.local = cls.local_path.read_text(encoding="utf-8")
        cls.cloud = cls.cloud_path.read_text(encoding="utf-8")
        cls.date = dt.date(2026, 12, 3)

    def pair(self, local=None, cloud=None):
        return [
            (self.local_path, local or self.local, meeting_notes.note_key(local or self.local), self.date),
            (self.cloud_path, cloud or self.cloud, meeting_notes.note_key(cloud or self.cloud), self.date),
        ]

    def test_december_3_pair_is_recognized_and_cloud_is_canonical(self):
        self.assertTrue(meeting_notes.is_local_cloud_duplicate(self.local, self.cloud))
        self.assertEqual(meeting_notes.benign_duplicate_keys(self.pair()), {"9dbfb91d-fb79-4db4-ad79-7c5aba3232ca"})

    def test_changed_call_id_is_a_real_conflict(self):
        altered = self.local.replace("9dbfb91d-fb79-4db4-ad79-7c5aba3232ca", "different-call-id", 1)
        self.assertFalse(meeting_notes.is_local_cloud_duplicate(altered, self.cloud))
        self.assertEqual(meeting_notes.benign_duplicate_keys(self.pair(local=altered)), set())

    def test_changed_minute_or_duration_is_a_real_conflict(self):
        for altered in (
            self.local.replace("17:49", "17:50", 1),
            self.local.replace("**Длительность:** 9мин", "**Длительность:** 10мин", 1),
        ):
            self.assertFalse(meeting_notes.is_local_cloud_duplicate(altered, self.cloud))
            self.assertEqual(meeting_notes.benign_duplicate_keys(self.pair(local=altered)), set())

    def test_unrelated_same_id_files_remain_a_real_conflict(self):
        unrelated = self.cloud.replace("krisp-mcp", "local-whisper-tiny", 1)
        unrelated = unrelated.replace("\n## Транскрипт\n", "\n## Транскрипт\n" + ("совсем другие слова " * 400), 1)
        self.assertFalse(meeting_notes.is_local_cloud_duplicate(self.local, unrelated))

    def test_third_file_prevents_suppressing_a_real_conflict(self):
        notes = self.pair()
        notes.append((Path("third.md"), self.cloud, notes[1][2], self.date))
        self.assertEqual(meeting_notes.benign_duplicate_keys(notes), set())


if __name__ == "__main__":
    unittest.main()
