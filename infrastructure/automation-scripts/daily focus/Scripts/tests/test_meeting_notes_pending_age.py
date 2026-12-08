import datetime as dt
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "meeting_notes.py"
sys.path.insert(0, str(SCRIPT.parent))
spec = importlib.util.spec_from_file_location("meeting_notes_pending_age", SCRIPT)
meeting_notes = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = meeting_notes
spec.loader.exec_module(meeting_notes)


class FrozenDateTime(dt.datetime):
    current = dt.datetime(2026, 12, 7, 16, 0, 0)

    @classmethod
    def now(cls, tz=None):
        return cls.current if tz is None else cls.current.replace(tzinfo=tz)


class PendingAgeTests(unittest.TestCase):
    def run_pending(self, entry, now, date):
        FrozenDateTime.current = now
        content = f"# Call\n{meeting_notes.TRANSCRIPT_MISSING_PLACEHOLDER}"
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(meeting_notes.dt, "datetime", FrozenDateTime), \
             patch.object(meeting_notes, "send_to"):
            meeting_notes.process_meeting(
                entry, Path(tmp) / "call.md", content, date,
                meeting_notes.Channel("token", "chat"), meeting_notes.Channel("token", "chat"),
                dry_run=False,
            )

    def test_early_call_starts_timer_at_first_observation(self):
        entry = {}
        observed = dt.datetime(2026, 12, 7, 16)
        self.run_pending(entry, observed, dt.date(2026, 12, 7))
        self.assertEqual(entry["status"], "pending")
        self.assertEqual(entry["pending_since"], "2026-12-07 16:00:00")

    def test_late_call_does_not_inherit_age_from_meeting_date(self):
        entry = {}
        observed = dt.datetime(2026, 12, 7, 16)
        self.run_pending(entry, observed, dt.date(2026, 12, 1))
        self.assertEqual(entry["status"], "pending")

    def test_abandonment_occurs_after_24_hours_from_observation(self):
        entry = {"pending_since": "2026-12-06 15:00:00", "status": "pending"}
        self.run_pending(entry, dt.datetime(2026, 12, 7, 15, 0, 1), dt.date(2026, 12, 1))
        self.assertEqual(entry["status"], "abandoned")

    def test_ready_transcript_is_processed_after_abandonment(self):
        entry = {
            "status": "abandoned", "date": "2026-12-01", "summary": {"title": "Call"},
            "todo_items": [], "todo_ids": [], "completed_result": {},
        }
        content = "# Call\n## Транскрипт\n" + ("разговор " * 100)
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(meeting_notes, "format_completed_report", return_value=""), \
             patch.object(meeting_notes, "format_shareable_message", return_value="summary"), \
             patch.object(meeting_notes, "send_to"), \
             patch.object(meeting_notes, "log"):
            meeting_notes.process_meeting(
                entry, Path(tmp) / "call.md", content, dt.date(2026, 12, 1),
                meeting_notes.Channel("token", "chat"), meeting_notes.Channel("token", "chat"),
                dry_run=False,
            )
        self.assertEqual(entry["status"], "sent")


if __name__ == "__main__":
    unittest.main()
