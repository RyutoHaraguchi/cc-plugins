from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "rex-harness" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from rexhlib import model  # noqa: E402
from rexhlib.store import Store  # noqa: E402


class FakeClock:
    def __init__(self):
        self.time = 1_000_000.0

    def now(self):
        return self.time

    def sleep(self, seconds):
        self.time += seconds


class StoreCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.clock = FakeClock()
        self.store = self.open_store()
        self.repo = str(self.root / "repo")
        Path(self.repo).mkdir()
        self.run_id = self.add_run()

    def open_store(self):
        store = Store(self.root / "home", now=self.clock.now)
        self.addCleanup(store.close)
        return store

    def add_run(self, cwd=None):
        return self.store.create_run("run", cwd or self.repo, {}, "session:main")

    def add_task(self, name="task", *, run_id=None, workspace=None, **options):
        options.setdefault("agent", "claude")
        options.setdefault("spec", f"{name} の依頼")
        return self.store.add_task(run_id or self.run_id, name=name, workspace=workspace or self.repo, **options)

    def state(self, task_id):
        task = self.store.task(task_id)
        return (task["state"], task["reason"]) if task["reason"] else task["state"]

    def notices(self, run_id=None):
        return [
            (row["task_id"], row["task_reason"] if row["kind"] == model.ATTENTION else row["kind"])
            for row in self.store.undelivered_notices(run_id or self.run_id)
        ]
