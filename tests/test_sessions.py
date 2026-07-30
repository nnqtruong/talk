"""Session status model (#2): canonical statuses, legacy migration, corrupt-file
preservation, and the prompt/display split."""

import json
import tempfile
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sessions


def store() -> tuple[sessions.SessionStore, tempfile.TemporaryDirectory]:
    tmp = tempfile.TemporaryDirectory()
    return sessions.SessionStore(Path(tmp.name)), tmp


class StatusModel(unittest.TestCase):
    def test_complete_cancelled_failed_roundtrip(self):
        s, tmp = store()
        with tmp:
            s.append("c", "q1", [("Fable", "a"), ("Sol", "b")], status="complete")
            s.append("c", "q2", [("Fable", "partial")], status="cancelled")
            s.append("c", "q3", [("Sol", "partial")], status="failed", reason="Fable: provider died")
            record = s.load("c")
            statuses = [e["status"] for e in sessions.display_exchanges(record)]
            self.assertEqual(statuses, ["complete", "cancelled", "failed"])
            # Only the complete exchange may reach a prompt.
            prompts = sessions.prompt_exchanges(record)
            self.assertEqual([e["question"] for e in prompts], ["q1"])
            self.assertEqual(record["exchanges"][2]["reason"], "Fable: provider died")

    def test_unknown_status_rejected_on_write_and_safe_on_read(self):
        s, tmp = store()
        with tmp:
            with self.assertRaises(ValueError):
                s.append("c", "q", [("Fable", "a")], status="bogus")
            s.append("c", "q", [("Fable", "a")], status="complete")
            record = s.load("c")
            record["exchanges"][0]["status"] = "from-the-future"
            # Unknown value from a newer writer: excluded from prompts, kept for display.
            self.assertEqual(sessions.exchange_status(record["exchanges"][0]), "failed")
            self.assertEqual(sessions.prompt_exchanges(record), [])

    def test_interrupted_mirror_written_for_legacy_readers(self):
        s, tmp = store()
        with tmp:
            s.append("c", "q", [("Fable", "a")], status="failed", reason="x")
            raw = json.loads(s.path_for("c").read_text())
            self.assertTrue(raw["exchanges"][0]["interrupted"])
            s.append("c", "q2", [("Fable", "a")], status="complete")
            raw = json.loads(s.path_for("c").read_text())
            self.assertFalse(raw["exchanges"][1]["interrupted"])


class LegacyMigration(unittest.TestCase):
    """The agreed rule: missing status + interrupted true -> cancelled;
    missing status + false/absent interrupted -> complete."""

    def legacy_record(self, s: sessions.SessionStore) -> None:
        record = sessions.blank("old")
        record["exchanges"] = [
            {"generation": 0, "question": "done fine", "replies": [["Fable", "a"]],
             "interrupted": False, "at": "2026-01-01T00:00:00Z"},
            {"generation": 0, "question": "user stopped", "replies": [["Fable", "half"]],
             "interrupted": True, "at": "2026-01-01T00:01:00Z"},
            {"generation": 0, "question": "ancient, no flag", "replies": [["Sol", "b"]],
             "at": "2026-01-01T00:02:00Z"},
        ]
        s.dir.mkdir(parents=True, exist_ok=True)
        s.path_for("old").write_text(json.dumps(record), encoding="utf-8")

    def test_migration_rule(self):
        s, tmp = store()
        with tmp:
            self.legacy_record(s)
            record = s.load("old")
            shown = sessions.display_exchanges(record)
            self.assertEqual([e["status"] for e in shown],
                             ["complete", "cancelled", "complete"])
            # The stopped exchange must NOT be promoted into prompt context.
            prompts = sessions.prompt_exchanges(record)
            self.assertEqual([e["question"] for e in prompts],
                             ["done fine", "ancient, no flag"])

    def test_legacy_record_survives_a_new_append(self):
        s, tmp = store()
        with tmp:
            self.legacy_record(s)
            s.append("old", "new question", [("Fable", "new")], status="complete")
            record = s.load("old")
            self.assertEqual(len(record["exchanges"]), 4)
            self.assertEqual(sessions.exchange_status(record["exchanges"][1]), "cancelled")


class CorruptFiles(unittest.TestCase):
    def test_unreadable_record_is_preserved_not_overwritten(self):
        s, tmp = store()
        with tmp:
            s.dir.mkdir(parents=True, exist_ok=True)
            s.path_for("bad").write_text("{not json", encoding="utf-8")
            record, err = s.load_checked("bad")
            self.assertTrue(err)
            self.assertEqual(record["exchanges"], [])
            s.append("bad", "q", [("Fable", "a")], status="complete")
            backups = list(s.dir.glob("bad.unreadable-*.json.bak"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding="utf-8"), "{not json")
            self.assertEqual(len(s.load("bad")["exchanges"]), 1)

    def test_missing_file_is_not_an_error(self):
        s, tmp = store()
        with tmp:
            record, err = s.load_checked("fresh")
            self.assertEqual(err, "")
            self.assertEqual(record["exchanges"], [])


class Reasons(unittest.TestCase):
    def test_reason_is_bounded_and_redacted(self):
        long = "x" * 1000
        self.assertLessEqual(len(sessions.clean_reason(long)), sessions.REASON_LIMIT)
        redacted = sessions.clean_reason("failed with key sk-ant-abcdefghijklmnop end")
        self.assertNotIn("sk-ant", redacted)
        self.assertIn("[redacted]", redacted)
        self.assertEqual(sessions.clean_reason("plain reason"), "plain reason")


class ResetBoundary(unittest.TestCase):
    def test_reset_excludes_prior_generation_from_prompts(self):
        s, tmp = store()
        with tmp:
            s.append("c", "before", [("Fable", "a")], status="complete")
            s.new_generation("c")
            s.append("c", "after", [("Fable", "b")], status="complete")
            record = s.load("c")
            self.assertEqual([e["question"] for e in sessions.prompt_exchanges(record)],
                             ["after"])
            self.assertEqual(len(sessions.display_exchanges(record)), 2)


if __name__ == "__main__":
    unittest.main()
