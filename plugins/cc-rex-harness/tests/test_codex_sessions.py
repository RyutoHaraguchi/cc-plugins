import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import support  # noqa: F401

from rexhlib import codex_sessions

LAUNCHED = datetime(2026, 12, 30, 12, 0, 0).timestamp()


class Find(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()

    def record(self, session_id, *, after=1, **payload):
        started = datetime.fromtimestamp(LAUNCHED + after)
        folder = self.home / "sessions" / started.strftime("%Y/%m/%d")
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.fromtimestamp(LAUNCHED + after, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        header = {"id": session_id, "cwd": str(self.home), "timestamp": stamp, "source": "cli", **payload}
        (folder / f"rollout-{session_id}.jsonl").write_text(json.dumps({"payload": header}) + "\nmore\n")

    def find(self, known=()):
        return codex_sessions.find(self.home, str(self.home), LAUNCHED, known)

    def test_the_only_session_started_in_the_folder_after_the_launch(self):
        self.record("wanted")
        self.record("earlier", after=-60)
        self.record("elsewhere", cwd="/")
        self.record("subagent", source={"subagent": {}})
        self.assertEqual(self.find(), "wanted")

    def test_ambiguous_or_missing_sessions_stay_unknown(self):
        self.assertIsNone(self.find())
        self.record("one")
        self.record("two", after=2)
        self.assertIsNone(self.find())
        self.assertEqual(self.find(known={"one"}), "two")

    def test_unreadable_records_are_skipped(self):
        self.record("wanted")
        (next(self.home.glob("sessions/*/*/*")) / "broken.jsonl").write_text("{")
        self.assertEqual(self.find(), "wanted")


if __name__ == "__main__":
    unittest.main()
