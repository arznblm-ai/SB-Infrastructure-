import importlib.util
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


SCRIPTS = Path(__file__).parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


helper = load("krisp_test_helper", SCRIPTS / "krisp_to_obsidian.py")
capture = load("krisp_test_capture", SCRIPTS / "krisp_audio_capture.py")


class AudioMatchingTests(unittest.TestCase):
    def test_read_callinfo_preserves_start_after_name_resolution(self):
        tz = ZoneInfo("Europe/Moscow")
        updates = [
            {"date": {"$$date": int(datetime(2026, 12, 6, 11, 32, tzinfo=tz).timestamp() * 1000)}, "data": {
                "callId": "767c0240-7830-4c16-a307-e3b4c4a9fb9e",
                "asrStreamId": "ef6f7a98-67d8-42d4-b5c6-9f2bf7473398",
                "callName": "11:31 AM - Yandex Telemost meeting December 6",
                "meetingDuration": 3322,
                "usageStartedAt": {"$$date": 1796545888426},
                "usageEndedAt": {"$$date": 1796549210134},
            }},
            {"date": {"$$date": int(datetime(2026, 12, 7, 15, 28, tzinfo=tz).timestamp() * 1000)}, "data": {
                "callId": "767c0240-7830-4c16-a307-e3b4c4a9fb9e",
                "asrStreamId": "ef6f7a98-67d8-42d4-b5c6-9f2bf7473398",
                "callName": "Introductory Interview with Vlada",
                "meetingDuration": 3322,
                "usageStartedAt": {"$$date": 1796545888426},
                "usageEndedAt": {"$$date": 1796549210134},
            }},
        ]
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as fp:
            for record in updates:
                fp.write(json.dumps(record) + "\n")
            fp.flush()
            helper.KRISP_CALLINFO = Path(fp.name)
            old_lookback = helper.CALLINFO_LOOKBACK_DAYS
            helper.CALLINFO_LOOKBACK_DAYS = 100000
            try:
                calls = helper.read_callinfo()
            finally:
                helper.CALLINFO_LOOKBACK_DAYS = old_lookback
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["call_name"], "Introductory Interview with Vlada")
        self.assertEqual(calls[0]["date"].day, 6)
        self.assertEqual(calls[0]["date"], calls[0]["call_end"])
        self.assertEqual(calls[0]["call_start"], helper.parse_krisp_date({"$$date": 1796545888426}))
        self.assertEqual(calls[0]["updated_at"].day, 7)
        self.assertEqual(calls[0]["asr_stream_id"], "ef6f7a98-67d8-42d4-b5c6-9f2bf7473398")

    def test_exact_stream_id_wins_even_when_update_date_is_next_day(self):
        updated = datetime(2026, 12, 7, 13, 8, tzinfo=ZoneInfo("Europe/Moscow"))
        start = helper.parse_call_start(
            "11:31 AM - Yandex Telemost meeting December 6", updated
        )
        self.assertEqual(start, datetime(2026, 12, 6, 11, 31, tzinfo=updated.tzinfo))
        target = {
            "asr_stream_id": "ef6f7a98-67d8-42d4-b5c6-9f2bf7473398",
            "call_id": "767c0240-7830-4c16-a307-e3b4c4a9fb9e",
            "call_start": start,
            "date": updated,
            "duration_sec": 3322,
        }
        unrelated = {
            **target,
            "asr_stream_id": "another-known-stream",
            "call_id": "another-call",
            "call_start": datetime(2026, 12, 6, 11, 31, tzinfo=updated.tzinfo),
        }
        # Deliberately use a timestamp that is temporally close to both rows.
        self.assertIs(
            capture.match_call_by_time(
                start.timestamp(), [unrelated, target],
                "ef6f7a98-67d8-42d4-b5c6-9f2bf7473398",
            ),
            target,
        )

    def test_known_mismatched_ids_do_not_fall_back_to_time(self):
        start = datetime(2026, 12, 6, 11, 31, tzinfo=ZoneInfo("Europe/Moscow"))
        row = {"asr_stream_id": "different", "call_start": start, "duration_sec": 3600}
        self.assertIsNone(capture.match_call_by_time(start.timestamp(), [row], "audio-stream"))

    def test_ambiguous_stream_id_with_multiple_call_ids_is_not_guessed(self):
        rows = [
            {"asr_stream_id": "same-stream", "call_id": "call-a"},
            {"asr_stream_id": "same-stream", "call_id": "call-b"},
        ]
        self.assertIsNone(capture.match_call_by_time(0, rows, "same-stream"))

    def test_legacy_time_match_requires_recovered_call_start(self):
        start = datetime(2026, 12, 6, 11, 31, tzinfo=ZoneInfo("Europe/Moscow"))
        no_start = {"date": start, "duration_sec": 3600}
        legacy = {"call_start": start, "duration_sec": 3600}
        self.assertIsNone(capture.match_call_by_time(start.timestamp(), [no_start], "legacy-audio"))
        self.assertIs(capture.match_call_by_time(start.timestamp(), [legacy], "legacy-audio"), legacy)

    def test_overlapping_legacy_calls_are_not_guessed(self):
        start = datetime(2026, 12, 6, 11, 31, tzinfo=ZoneInfo("Europe/Moscow"))
        rows = [
            {"call_id": "a", "call_start": start, "duration_sec": 3600},
            {"call_id": "b", "call_start": start, "duration_sec": 3600},
        ]
        self.assertIsNone(capture.match_call_by_time(start.timestamp(), rows, "legacy-audio"))

    def test_generic_filename_collision_does_not_replace_another_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_dir = capture.TRANSCRIPTS_DIR
            old_asr = capture._ASR.get("last_engine")
            capture.TRANSCRIPTS_DIR = Path(tmp)
            capture._ASR["last_engine"] = "test"
            call = {
                "call_name": "Krisp audio telemost",
                "date": datetime(2026, 12, 6, 11, 31, tzinfo=ZoneInfo("Europe/Moscow")),
                "date_str": "2026-12-06",
                "call_id": "call-B",
                "app_name": "Telemost",
                "duration_sec": 0,
            }
            try:
                existing = capture.desired_note_path(helper, call)
                original = "---\nkrisp_call_id: call-A\nkrisp_stream_id: stream-A\n---\nKEEP ME\n"
                existing.write_text(original, encoding="utf-8")
                status, written = capture.write_local_note(
                    helper, call, "transcript", "stream-B", False, Path("capture.mp3")
                )
                self.assertNotEqual(written, existing)
                self.assertEqual(existing.read_text(encoding="utf-8"), original)
                self.assertIn("call-B", written.name)
                self.assertIn("krisp_stream_id: stream-B", written.read_text(encoding="utf-8"))
            finally:
                capture.TRANSCRIPTS_DIR = old_dir
                if old_asr is None:
                    capture._ASR.pop("last_engine", None)
                else:
                    capture._ASR["last_engine"] = old_asr


if __name__ == "__main__":
    unittest.main()
