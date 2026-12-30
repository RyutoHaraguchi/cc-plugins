from __future__ import annotations

import fcntl
import itertools
import sys
import tempfile
import time
import unittest
from dataclasses import dataclass, field
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "rex-harness" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from rexhlib import inbox, model  # noqa: E402
from rexhlib.engine import Engine  # noqa: E402
from rexhlib.rexio import RexError, RexNotFound  # noqa: E402
from rexhlib.store import Store  # noqa: E402


LIMIT = 15


def eventually(check):
    limit = time.monotonic() + LIMIT
    while time.monotonic() < limit:
        value = check()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("時間内に条件が成り立たなかった")


class FakeClock:
    def __init__(self):
        self.time = 1_000_000.0
        self.script = iter(())

    def now(self):
        return self.time

    def sleep(self, seconds):
        self.time += seconds
        next(self.script, lambda: None)()


class StoreCase(unittest.TestCase):
    file_numbers = itertools.count()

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

    def launch(self, task_id):
        self.store.record_launch(self.store.claim_launch(self.store.task(task_id), None), f"block:{task_id}")

    def close_tab(self, task_id):
        self.store.mark_closed(task_id, self.store.task(task_id)["attempt"])

    def import_report(self, task_id, kind="done", body="報告"):
        entry = inbox.Entry(f"{next(self.file_numbers)}.json", kind, body)
        self.store.import_report(self.store.task(task_id), entry)

    def report_failure(self, task_id, body):
        self.import_report(task_id, model.FAIL, body)
        self.store.raise_attention(self.store.task(task_id), model.FAILED, body)

    def read_request(self, task_id):
        notices = self.store.undelivered_notices(self.store.task(task_id)["run_id"])
        self.store.mark_delivered([row["id"] for row in notices if row["task_id"] == task_id])

    def answer(self, task_id, body):
        self.read_request(task_id)
        self.store.answer(self.store.check_answer(task_id), body)

    def approve(self, task_id):
        self.read_request(task_id)
        self.store.approve(self.store.check_approve(task_id))

    def reject(self, task_id, body):
        self.read_request(task_id)
        self.store.reject(self.store.check_reject(task_id), body)

    def state(self, task_id):
        task = self.store.task(task_id)
        return (task["state"], task["reason"]) if task["reason"] else task["state"]

    def notices(self, run_id=None):
        return [(row["task_id"], row["kind"]) for row in self.store.undelivered_notices(run_id or self.run_id)]


class Crash(BaseException):
    pass


class Endless(Exception):
    pass


@dataclass
class Tab:
    emissions = itertools.count()

    label: str
    command: list
    cwd: str
    env: dict
    state: str = model.QUIET
    message: str = ""
    alive: bool = True
    received: list = field(default_factory=list)
    terminal: object = None

    def __setattr__(self, name, value):
        if name == "state":
            self.updated_at = f"{next(self.emissions):09d}"
        super().__setattr__(name, value)

    def records(self):
        return [{"state": self.state, "msg": self.message, "updated_at": self.updated_at}]


class FakeRex:
    def __init__(self):
        self.tabs = {}
        self.down = False
        self.crash_at = None
        self.fail_at = {}
        self.launches = 0
        self.session = "session:main"

    def _enter(self, call):
        if self.down:
            raise RexError("rex に接続できない")
        if call in self.fail_at:
            raise self.fail_at.pop(call)
        if self.crash_at == f"before {call}":
            self.crash_at = None
            raise Crash

    def _leave(self, call):
        if self.crash_at == f"after {call}":
            self.crash_at = None
            raise Crash

    def current_session(self):
        self._enter("current_session")
        return self.session

    def sessions(self):
        self._enter("sessions")
        return [self.session] if self.session else []

    def find(self, label):
        self._enter("find")
        return next((block_id for block_id, tab in self.tabs.items() if tab.label == label), None)

    def launch(self, *, session, cwd, label, title, env, command):
        self._enter("launch")
        self.launches += 1
        block_id = f"block:{self.launches}"
        self.tabs[block_id] = Tab(label, command, cwd, env)
        self._leave("launch")
        return block_id

    def observe(self, block_id):
        self._enter("observe")
        tab = self.tabs.get(block_id)
        if tab is None or not tab.alive:
            return model.Observation(model.GONE)
        return model.classify(tab.records())

    def send(self, block_id, text):
        self._enter("send")
        if block_id not in self.tabs:
            raise RexNotFound(block_id)
        self.tabs[block_id].received.append(text)
        self._leave("send")

    def capture(self, block_id):
        self._enter("capture")
        return self.tabs[block_id].terminal.capture()

    def press(self, block_id, key):
        self._enter("press")
        self.tabs[block_id].terminal.press(key)

    def close(self, block_id):
        self._enter("close")
        self.tabs.pop(block_id, None)
        self._leave("close")


class EngineCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.rex = FakeRex()
        self.exit_codes = []
        self.verified = []
        self.engine = self.start_engine()

    def start_engine(self, run_id=None):
        return Engine(
            self.store,
            self.rex,
            run_id or self.run_id,
            clock=self.clock,
            spawn=self.verify_now,
            is_running=lambda home, verification_id: False,
            find_agent_session=self.find_agent_session,
        )

    def find_agent_session(self, codex_home, workspace, launched_at, known):
        self.assertGreater(launched_at, 0)
        return "codex-session"

    def verify_now(self, home, verification_id):
        self.assertTrue(self.store.claim_verification(verification_id, 1))
        self.verified.append(verification_id)
        exit_code = self.exit_codes.pop(0) if self.exit_codes else 0
        self.store.finish_verification(verification_id, exit_code)

    def drive(self, seconds=1, engine=None):
        for _ in range(int(seconds)):
            (engine or self.engine).tick()
            self.clock.sleep(1)

    def limit_wait(self, seconds):
        def stop():
            raise Endless(f"{seconds} 秒たっても wait が終わらない")

        self.clock.script = iter([*[lambda: None] * seconds, stop])

    def hold_wait_lock(self, run_id):
        lock = open(self.store.home / "locks" / f"wait-{run_id}.lock", "a")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        return lock

    def tab(self, task_id):
        label = f"rexh:{task_id}:{self.store.task(task_id)['attempt']}"
        return next((tab for tab in self.rex.tabs.values() if tab.label == label), None)

    def work(self, task_id):
        self.tab(task_id).state = model.WORKING
        self.drive()

    def prompt(self, task_id, message):
        self.tab(task_id).state, self.tab(task_id).message = model.BLOCKED, message

    def inbox(self, task_id):
        return inbox.folder(self.store.home, task_id, self.store.task(task_id)["attempt"])

    def report(self, task_id, kind="done", body="報告"):
        inbox.write(self.store.home, task_id, self.store.task(task_id)["attempt"], kind, body)

    def rest(self, task_id, seconds=8):
        self.tab(task_id).state = model.QUIET
        self.drive(seconds)

    def complete(self, task_id):
        self.work(task_id)
        self.report(task_id)
        self.rest(task_id)

    def deliver(self):
        notices = self.notices()
        self.store.mark_delivered([row["id"] for row in self.store.undelivered_notices(self.run_id)])
        return notices
