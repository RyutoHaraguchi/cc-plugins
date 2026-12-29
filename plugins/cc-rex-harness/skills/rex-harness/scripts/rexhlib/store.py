from __future__ import annotations

import fcntl
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence

from . import model
from .inbox import Entry

SCHEMA_VERSION = 1
SCHEMA = f"""
CREATE TABLE runs (
  id TEXT PRIMARY KEY CHECK (id NOT GLOB '*[^a-z0-9]*'),
  name TEXT NOT NULL,
  cwd TEXT NOT NULL,
  env TEXT NOT NULL,
  session_id TEXT NOT NULL,
  created_at REAL NOT NULL
);
CREATE TABLE tasks (
  id TEXT PRIMARY KEY CHECK (id NOT GLOB '*[^a-z0-9]*'),
  run_id TEXT NOT NULL REFERENCES runs(id),
  name TEXT NOT NULL,
  spec TEXT NOT NULL,
  agent TEXT NOT NULL CHECK (agent IN ('claude', 'codex')),
  model TEXT,
  style TEXT NOT NULL,
  edits INTEGER NOT NULL CHECK (edits IN (0, 1)),
  workspace TEXT NOT NULL,
  branch TEXT,
  base TEXT,
  prepare TEXT,
  verify TEXT,
  verify_timeout REAL NOT NULL,
  state TEXT NOT NULL CHECK (state IN ({", ".join(f"'{state}'" for state in model.TRANSITIONS)})),
  reason TEXT,
  detail TEXT,
  note TEXT,
  rejections INTEGER NOT NULL DEFAULT 0,
  attempt INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  CHECK ((state = '{model.ATTENTION}') = (reason IS NOT NULL))
);
CREATE INDEX tasks_by_run ON tasks(run_id);
CREATE TABLE deps (
  task_id TEXT NOT NULL REFERENCES tasks(id),
  depends_on TEXT NOT NULL REFERENCES tasks(id),
  integrated_at REAL,
  announced_at REAL,
  PRIMARY KEY (task_id, depends_on)
);
CREATE TABLE attempts (
  task_id TEXT NOT NULL REFERENCES tasks(id),
  n INTEGER NOT NULL,
  block_id TEXT,
  agent_session_id TEXT,
  turn TEXT NOT NULL CHECK (turn IN ('starting', 'running', 'ended')),
  turn_deadline REAL,
  claimed_at REAL NOT NULL,
  launched_at REAL,
  closing_at REAL,
  closed_at REAL,
  PRIMARY KEY (task_id, n)
);
CREATE TABLE reports (
  id INTEGER PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(id),
  attempt INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('done', 'ask', 'fail')),
  body TEXT NOT NULL,
  created_at REAL NOT NULL,
  handled_at REAL
);
CREATE INDEX reports_by_task ON reports(task_id, attempt);
CREATE TABLE imported_files (
  task_id TEXT NOT NULL REFERENCES tasks(id),
  attempt INTEGER NOT NULL,
  name TEXT NOT NULL,
  PRIMARY KEY (task_id, attempt, name)
);
CREATE TABLE outbox (
  id INTEGER PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(id),
  attempt INTEGER NOT NULL,
  body TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('queued', 'sending', 'sent', 'unknown')),
  created_at REAL NOT NULL
);
CREATE INDEX outbox_by_task ON outbox(task_id, attempt);
CREATE TABLE verifications (
  id INTEGER PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(id),
  attempt INTEGER NOT NULL,
  starts INTEGER NOT NULL DEFAULT 0,
  spawned_at REAL,
  pid INTEGER,
  command TEXT,
  created_at REAL NOT NULL,
  started_at REAL,
  exit_code INTEGER,
  timed_out INTEGER NOT NULL DEFAULT 0,
  log_path TEXT NOT NULL,
  finished_at REAL
);
CREATE INDEX verifications_by_task ON verifications(task_id, attempt);
CREATE TABLE notices (
  id INTEGER PRIMARY KEY,
  run_id TEXT NOT NULL REFERENCES runs(id),
  task_id TEXT NOT NULL REFERENCES tasks(id),
  kind TEXT NOT NULL,
  body TEXT NOT NULL,
  created_at REAL NOT NULL,
  delivered_at REAL
);
CREATE INDEX notices_undelivered ON notices(run_id) WHERE delivered_at IS NULL;
"""


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


class Stale(Exception):
    pass


def default_home() -> Path:
    configured = os.environ.get("REXH_HOME")
    return Path(os.path.abspath(configured)) if configured else Path.home() / ".local" / "state" / "rexh"


def _new_id(prefix: str) -> str:
    return prefix + secrets.token_hex(4)


class Store:
    def __init__(self, home: Path, now: Callable[[], float] = time.time):
        self.home = Path(home)
        self.now = now
        self._prepare_home()
        self._db = sqlite3.connect(str(self.home / "ledger.db"), timeout=30, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._create_schema()

    def _prepare_home(self) -> None:
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.home.stat().st_mode & 0o777 != 0o700:
            self.home.chmod(0o700)
        for name in ("logs", "prompts", "locks", "inbox", "rejected"):
            (self.home / name).mkdir(mode=0o700, exist_ok=True)

    def _schema_version(self) -> int:
        return self._db.execute("PRAGMA user_version").fetchone()[0]

    def _create_schema(self) -> None:
        if self._schema_version() == 0:
            with open(self.home / "locks" / "schema.lock", "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if self._schema_version() == 0:
                    self._db.execute("PRAGMA journal_mode = WAL")
                    self._db.executescript(f"BEGIN IMMEDIATE; {SCHEMA} PRAGMA user_version = {SCHEMA_VERSION}; COMMIT;")
        if self._schema_version() != SCHEMA_VERSION:
            raise RuntimeError(f"unsupported ledger version: {self.home / 'ledger.db'}")

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _write(self) -> Iterator[None]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def _one(self, sql: str, *args: Any) -> Optional[sqlite3.Row]:
        return self._db.execute(sql, args).fetchone()

    def _all(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        return self._db.execute(sql, args).fetchall()

    def _insert(self, table: str, **values: Any) -> int:
        columns = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        return self._db.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(values.values())).lastrowid

    def run(self, run_id: str) -> sqlite3.Row:
        row = self._one("SELECT * FROM runs WHERE id = ?", run_id)
        if row is None:
            raise NotFound(f"run {run_id} はありません")
        return row

    def runs(self) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM runs ORDER BY rowid")

    def task(self, task_id: str) -> sqlite3.Row:
        row = self._one("SELECT * FROM tasks WHERE id = ?", task_id)
        if row is None:
            raise NotFound(f"task {task_id} はありません")
        return row

    def tasks(self, run_id: str, *states: str) -> list[sqlite3.Row]:
        wanted = states or tuple(model.TRANSITIONS)
        marks = ", ".join("?" for _ in wanted)
        return self._all(
            f"SELECT * FROM tasks WHERE run_id = ? AND state IN ({marks}) ORDER BY rowid", run_id, *wanted
        )

    def dependencies(self, task_id: str) -> list[sqlite3.Row]:
        return self._all(
            "SELECT tasks.*, deps.integrated_at FROM deps JOIN tasks ON tasks.id = deps.depends_on"
            " WHERE deps.task_id = ? ORDER BY tasks.rowid",
            task_id,
        )

    def dependents(self, task_id: str) -> list[sqlite3.Row]:
        return self._all(
            "SELECT tasks.*, deps.integrated_at FROM deps JOIN tasks ON tasks.id = deps.task_id"
            " WHERE deps.depends_on = ? ORDER BY tasks.rowid",
            task_id,
        )

    def attempt(self, task_id: str, n: int) -> sqlite3.Row:
        row = self._one("SELECT * FROM attempts WHERE task_id = ? AND n = ?", task_id, n)
        if row is None:
            raise NotFound(f"task {task_id} の試行 {n} はありません")
        return row

    def attempts(self, task_id: str) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM attempts WHERE task_id = ? ORDER BY n", task_id)

    def reports(self, task_id: str) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM reports WHERE task_id = ? ORDER BY id", task_id)

    def dependency_results(self, task_id: str) -> list[sqlite3.Row]:
        return self._all(
            "SELECT tasks.name, reports.body FROM deps JOIN tasks ON tasks.id = deps.depends_on"
            " JOIN reports ON reports.id = (SELECT max(id) FROM reports"
            "  WHERE task_id = tasks.id AND attempt = tasks.attempt AND kind = 'done')"
            " WHERE deps.task_id = ? ORDER BY tasks.rowid",
            task_id,
        )

    def inputs(self, task_id: str) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM outbox WHERE task_id = ? ORDER BY id", task_id)

    def verifications(self, task_id: str) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM verifications WHERE task_id = ? ORDER BY id", task_id)

    def pending_report(self, task: Mapping[str, Any]) -> Optional[sqlite3.Row]:
        return self._one(
            "SELECT * FROM reports WHERE task_id = ? AND attempt = ? AND handled_at IS NULL ORDER BY id DESC LIMIT 1",
            task["id"],
            task["attempt"],
        )

    def has_input(self, task: Mapping[str, Any], state: str) -> bool:
        return bool(
            self._one(
                "SELECT 1 FROM outbox WHERE task_id = ? AND attempt = ? AND state = ?", task["id"], task["attempt"], state
            )
        )

    def create_run(self, name: str, cwd: str, env: Mapping[str, str], session_id: str) -> str:
        run_id = _new_id("r")
        with self._write():
            self._insert(
                "runs",
                id=run_id,
                name=name,
                cwd=cwd,
                env=json.dumps(dict(env)),
                session_id=session_id,
                created_at=self.now(),
            )
        return run_id

    def set_run_session(self, run_id: str, session_id: str) -> None:
        with self._write():
            self._db.execute("UPDATE runs SET session_id = ? WHERE id = ?", (session_id, run_id))

    def add_task(
        self,
        run_id: str,
        *,
        name: str,
        spec: str,
        agent: str,
        workspace: str,
        after: Sequence[str] = (),
        model_name: Optional[str] = None,
        style: str = "none",
        edits: bool = True,
        branch: Optional[str] = None,
        base: Optional[str] = None,
        prepare: Optional[str] = None,
        verify: Optional[str] = None,
        verify_timeout: float = 600,
    ) -> str:
        task_id = _new_id("t")
        with self._write():
            self.run(run_id)
            for dependency_id in after:
                dependency = self.task(dependency_id)
                if dependency["run_id"] != run_id:
                    raise NotFound(f"task {dependency_id} は run {run_id} にありません")
                if dependency["state"] == model.CANCELLED:
                    raise Conflict(f"task {dependency_id} は取り消し済みなので、依存先にできません")
            self._insert(
                "tasks",
                id=task_id,
                run_id=run_id,
                name=name,
                spec=spec,
                agent=agent,
                model=model_name,
                style=style,
                edits=int(edits),
                workspace=workspace,
                branch=branch,
                base=base,
                prepare=prepare,
                verify=verify,
                verify_timeout=verify_timeout,
                state=model.WAITING,
                created_at=self.now(),
            )
            for dependency_id in dict.fromkeys(after):
                self._insert("deps", task_id=task_id, depends_on=dependency_id)
        return task_id

    def _move(self, task_id: str, target: str, reason: Optional[str] = None, detail: Optional[str] = None) -> None:
        model.check_transition(self.task(task_id)["state"], target)
        self._db.execute(
            "UPDATE tasks SET state = ?, reason = ?, detail = ? WHERE id = ?", (target, reason, detail, task_id)
        )

    def _expect(self, seen: Mapping[str, Any]) -> sqlite3.Row:
        current = self.task(seen["id"])
        if any(current[key] != seen[key] for key in ("state", "reason", "attempt")):
            raise Stale(seen["id"])
        return current

    def _notify(self, task: Mapping[str, Any], kind: str, body: str) -> None:
        self._insert(
            "notices", run_id=task["run_id"], task_id=task["id"], kind=kind, body=body, created_at=self.now()
        )

    def _raise_attention(self, task: Mapping[str, Any], reason: str, detail: str) -> None:
        self._move(task["id"], model.ATTENTION, reason, detail)
        self._notify(task, reason, detail)

    def _handle_reports(self, task: Mapping[str, Any]) -> None:
        self._db.execute(
            "UPDATE reports SET handled_at = ? WHERE task_id = ? AND attempt = ? AND handled_at IS NULL",
            (self.now(), task["id"], task["attempt"]),
        )

    def _set_turn(self, task: Mapping[str, Any], turn: str) -> None:
        self._db.execute(
            "UPDATE attempts SET turn = ? WHERE task_id = ? AND n = ?", (turn, task["id"], task["attempt"])
        )

    def _set_deadline(self, task: Mapping[str, Any], seconds: float) -> None:
        self._db.execute(
            "UPDATE attempts SET turn_deadline = ? WHERE task_id = ? AND n = ?",
            (self.now() + seconds, task["id"], task["attempt"]),
        )

    def _queue_input(self, task: Mapping[str, Any], body: str) -> None:
        self._insert(
            "outbox", task_id=task["id"], attempt=task["attempt"], body=body, state="queued", created_at=self.now()
        )

    def unmet_dependencies(self, task: Mapping[str, Any]) -> list[sqlite3.Row]:
        return [
            dependency
            for dependency in self.dependencies(task["id"])
            if dependency["state"] != model.DONE or self._needs_integration(task, dependency)
        ]

    @staticmethod
    def _needs_integration(task: Mapping[str, Any], dependency: Mapping[str, Any]) -> bool:
        may_hold_changes = dependency["edits"] or dependency["branch"]
        elsewhere = dependency["workspace"] != task["workspace"]
        return bool(may_hold_changes and elsewhere and dependency["integrated_at"] is None)

    def folder_holders(self, task: Mapping[str, Any]) -> list[sqlite3.Row]:
        if not task["edits"]:
            return []
        holders = self._all(
            "SELECT * FROM tasks WHERE id != ? AND edits = 1 AND attempt > 0 AND ("
            " state NOT IN ('done', 'cancelled') OR EXISTS ("
            "  SELECT 1 FROM verifications WHERE task_id = tasks.id AND pid IS NOT NULL AND finished_at IS NULL))"
            " ORDER BY rowid",
            task["id"],
        )
        return [holder for holder in holders if model.folders_overlap(holder["workspace"], task["workspace"])]

    def unfinished_in(self, workspace: str) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM tasks WHERE workspace = ? AND state NOT IN ('done', 'cancelled') ORDER BY rowid", workspace
        )

    def claim_launch(self, seen: Mapping[str, Any], agent_session_id: Optional[str]) -> Optional[sqlite3.Row]:
        with self._write():
            task = self._expect(seen)
            if self.unmet_dependencies(task) or self.folder_holders(task):
                return None
            self._move(task["id"], model.LAUNCHING)
            self._db.execute("UPDATE tasks SET attempt = attempt + 1 WHERE id = ?", (task["id"],))
            self._insert(
                "attempts",
                task_id=task["id"],
                n=task["attempt"] + 1,
                agent_session_id=agent_session_id,
                turn=model.STARTING,
                claimed_at=self.now(),
            )
            return self.task(task["id"])

    def record_launch(self, seen: Mapping[str, Any], block_id: str) -> None:
        with self._write():
            task = self._expect(seen)
            self._move(task["id"], model.RUNNING)
            now = self.now()
            deadline = now + (model.PREPARE_SECONDS if task["prepare"] else model.START_SECONDS)
            self._db.execute(
                "UPDATE attempts SET block_id = ?, launched_at = ?, turn_deadline = ?"
                " WHERE task_id = ? AND n = ?",
                (block_id, now, deadline, task["id"], task["attempt"]),
            )

    def record_block(self, seen: Mapping[str, Any], block_id: str) -> None:
        with self._write():
            self._db.execute(
                "UPDATE attempts SET block_id = ? WHERE task_id = ? AND n = ?", (block_id, seen["id"], seen["attempt"])
            )

    def record_agent_session(self, task_id: str, attempt: int, session_id: str) -> None:
        with self._write():
            self._db.execute(
                "UPDATE attempts SET agent_session_id = ? WHERE task_id = ? AND n = ?", (session_id, task_id, attempt)
            )

    def known_agent_sessions(self) -> set[str]:
        return {
            row["agent_session_id"]
            for row in self._all("SELECT agent_session_id FROM attempts WHERE agent_session_id IS NOT NULL")
        }

    def set_turn(self, seen: Mapping[str, Any], turn: str) -> None:
        with self._write():
            self._set_turn(self._expect(seen), turn)

    def raise_attention(self, seen: Mapping[str, Any], reason: str, detail: str, turn: Optional[str] = None) -> None:
        with self._write():
            task = self._expect(seen)
            if turn is not None:
                self._set_turn(task, turn)
            if reason in (model.FAILED, model.EXITED):
                self._handle_reports(task)
            self._raise_attention(task, reason, detail)

    def resume(self, seen: Mapping[str, Any], turn: str) -> None:
        with self._write():
            task = self._expect(seen)
            if task["state"] in (model.VERIFYING, model.APPROVAL):
                self._db.execute(
                    "UPDATE reports SET handled_at = NULL WHERE id = ("
                    " SELECT max(id) FROM reports WHERE task_id = ? AND attempt = ? AND kind = 'done')",
                    (task["id"], task["attempt"]),
                )
            self._move(task["id"], model.RUNNING)
            self._set_turn(task, turn)
            self._set_deadline(task, model.START_SECONDS if turn == model.STARTING else model.DONE_REPORT_SECONDS)

    def take_question(self, seen: Mapping[str, Any], turn: str) -> None:
        with self._write():
            task = self._expect(seen)
            question = self.pending_report(task)
            self._handle_reports(task)
            self._set_turn(task, turn)
            self._move(task["id"], model.ASKING)
            self._notify(task, model.ASK, question["body"])

    def finish_turn(self, seen: Mapping[str, Any]) -> None:
        with self._write():
            task = self._expect(seen)
            report = self.pending_report(task)
            self._handle_reports(task)
            self._set_turn(task, model.ENDED)
            if not task["verify"]:
                self._move(task["id"], model.APPROVAL)
                self._notify(task, model.APPROVAL, report["body"])
                return
            self._move(task["id"], model.VERIFYING)
            verification_id = self._insert(
                "verifications", task_id=task["id"], attempt=task["attempt"], log_path="", created_at=self.now()
            )
            log_path = self.home / "logs" / f"verify-{task['id']}-{task['attempt']}-{verification_id}.log"
            self._db.execute("UPDATE verifications SET log_path = ? WHERE id = ?", (str(log_path), verification_id))

    def begin_send(self, seen: Mapping[str, Any]) -> str:
        with self._write():
            task = self._expect(seen)
            queued = self._all(
                "SELECT * FROM outbox WHERE task_id = ? AND attempt = ? AND state = 'queued' ORDER BY id",
                task["id"],
                task["attempt"],
            )
            self._db.execute(
                "UPDATE outbox SET state = 'sending' WHERE task_id = ? AND attempt = ? AND state = 'queued'",
                (task["id"], task["attempt"]),
            )
            self._handle_reports(task)
            self._set_turn(task, model.STARTING)
            self._set_deadline(task, model.START_SECONDS)
            return "\n\n".join(row["body"] for row in queued)

    def _settle_send(self, task: Mapping[str, Any], state: str) -> None:
        self._db.execute(
            "UPDATE outbox SET state = ? WHERE task_id = ? AND attempt = ? AND state = 'sending'",
            (state, task["id"], task["attempt"]),
        )

    def end_send(self, seen: Mapping[str, Any]) -> None:
        with self._write():
            self._settle_send(self._expect(seen), "sent")

    def abandon_send(self, seen: Mapping[str, Any], reason: str, detail: str) -> None:
        with self._write():
            task = self._expect(seen)
            self._settle_send(task, "unknown")
            self._raise_attention(task, reason, detail)

    def import_report(self, seen: Mapping[str, Any], entry: Entry) -> None:
        with self._write():
            task = self._expect(seen)
            key = (task["id"], task["attempt"], entry.name.encode("utf-8", "backslashreplace").decode())
            added = self._db.execute(
                "INSERT OR IGNORE INTO imported_files (task_id, attempt, name) VALUES (?, ?, ?)", key
            )
            if added.rowcount == 0:
                return
            if entry.problem is not None:
                self._notify_once(
                    task, model.REPORT_REJECTED, f"{entry.problem}。報告として扱わず、{self.home / 'rejected'} に移した"
                )
            elif entry.kind == model.READY:
                self._db.execute(
                    "UPDATE attempts SET turn_deadline = ? WHERE task_id = ? AND n = ? AND turn = 'starting'",
                    (self.now() + model.START_SECONDS, task["id"], task["attempt"]),
                )
            elif task["state"] in (model.VERIFYING, model.APPROVAL):
                if entry.kind != model.DONE:
                    self._add_report(task, entry, handled_at=self.now())
                    self._notify_once(task, model.REPORT_LATE, entry.body)
            else:
                self._add_report(task, entry, handled_at=None)
                if entry.kind == model.DONE:
                    self._set_deadline(task, model.DONE_REPORT_SECONDS)

    def _add_report(self, task: Mapping[str, Any], entry: Entry, handled_at: Optional[float]) -> None:
        self._insert(
            "reports",
            task_id=task["id"],
            attempt=task["attempt"],
            kind=entry.kind,
            body=entry.body,
            created_at=self.now(),
            handled_at=handled_at,
        )

    def _notify_once(self, task: Mapping[str, Any], kind: str, body: str) -> None:
        waiting = self._one(
            "SELECT 1 FROM notices WHERE task_id = ? AND kind = ? AND delivered_at IS NULL", task["id"], kind
        )
        if waiting is None:
            self._notify(task, kind, body)

    def _require(self, task: Mapping[str, Any], allowed: bool, action: str) -> None:
        if not allowed:
            label = model.STATE_LABELS[task["state"]]
            reason = f"、{model.REASON_LABELS[task['reason']]}" if task["reason"] else ""
            raise Conflict(f"task {task['id']} は{action}できる状態ではありません（{label}{reason}）")

    def answer(self, task_id: str, body: str) -> None:
        with self._write():
            task = self.task(task_id)
            self._require(task, task["state"] == model.ASKING, "回答")
            self._move(task_id, model.RUNNING)
            self._queue_input(task, body)

    def check_approve(self, task_id: str) -> sqlite3.Row:
        task = self.task(task_id)
        self._require(task, task["state"] == model.APPROVAL, "承認")
        return task

    def approve(self, task_id: str) -> None:
        with self._write():
            self._move(self.check_approve(task_id)["id"], model.DONE)

    def reject(self, task_id: str, body: str) -> None:
        with self._write():
            task = self.task(task_id)
            allowed = task["state"] == model.APPROVAL or task["reason"] == model.VERIFY_FAILED
            self._require(task, allowed, "差し戻し")
            self._db.execute("UPDATE tasks SET rejections = 0 WHERE id = ?", (task_id,))
            self._move(task_id, model.RUNNING)
            self._queue_input(task, body)

    def check_retry(self, task_id: str) -> sqlite3.Row:
        task = self.task(task_id)
        self._require(
            task, task["state"] == model.ATTENTION and task["reason"] != model.DEPENDENCY_CANCELLED, "やり直し"
        )
        return task

    def retry(self, seen: Mapping[str, Any], note: Optional[str]) -> None:
        with self._write():
            task = self.check_retry(seen["id"])
            if task["attempt"] != seen["attempt"]:
                raise Stale(seen["id"])
            self._move(task["id"], model.WAITING)
            self._handle_reports(task)
            self._db.execute("UPDATE tasks SET rejections = 0, note = ? WHERE id = ?", (note, task["id"]))

    def check_cancel(self, task_id: str) -> sqlite3.Row:
        task = self.task(task_id)
        self._require(task, model.CANCELLED in model.TRANSITIONS[task["state"]], "取り消し")
        return task

    def cancel(self, seen: Mapping[str, Any]) -> list[sqlite3.Row]:
        with self._write():
            task = self.check_cancel(seen["id"])
            if task["attempt"] != seen["attempt"]:
                raise Stale(seen["id"])
            self._move(task["id"], model.CANCELLED)
            stranded = [row for row in self.dependents(task["id"]) if row["state"] == model.WAITING]
            for dependent in stranded:
                self._raise_attention(
                    dependent, model.DEPENDENCY_CANCELLED, f"依存先の {task['id']}（{task['name']}）が取り消された"
                )
            return stranded

    def mark_closing(self, seen: Mapping[str, Any]) -> None:
        with self._write():
            self._db.execute(
                "UPDATE attempts SET closing_at = ? WHERE task_id = ? AND n = ?",
                (self.now(), seen["id"], seen["attempt"]),
            )

    def mark_closed(self, task_id: str, attempt: int) -> None:
        with self._write():
            self._db.execute(
                "UPDATE attempts SET closed_at = ? WHERE task_id = ? AND n = ?", (self.now(), task_id, attempt)
            )

    def finished_with_open_tab(self, run_id: str) -> list[sqlite3.Row]:
        return self._all(
            "SELECT tasks.* FROM tasks JOIN attempts ON attempts.task_id = tasks.id AND attempts.n = tasks.attempt"
            " WHERE tasks.run_id = ? AND tasks.state IN ('done', 'cancelled') AND attempts.closed_at IS NULL",
            run_id,
        )

    def integrate(self, task_id: str, into: Iterable[str] = ()) -> list[sqlite3.Row]:
        with self._write():
            task = self.task(task_id)
            self._require(task, task["state"] == model.DONE, "統合を記録")
            dependents = {row["id"]: row for row in self.dependents(task_id)}
            chosen = list(dict.fromkeys(into))
            for dependent_id in chosen:
                if dependent_id not in dependents:
                    raise NotFound(f"task {dependent_id} は {task_id} の後続ではありません")
                if dependents[dependent_id]["state"] != model.WAITING:
                    raise Conflict(f"task {dependent_id} はもう待機していません")
            targets = [
                row for row in dependents.values() if row["state"] == model.WAITING and (not chosen or row["id"] in chosen)
            ]
            if not targets:
                raise Conflict(f"task {task_id} には、まだ始まっていない後続がありません")
            for row in targets:
                self._db.execute(
                    "UPDATE deps SET integrated_at = coalesce(integrated_at, ?) WHERE task_id = ? AND depends_on = ?",
                    (self.now(), row["id"], task_id),
                )
            return targets

    def announce_integrations(self, run_id: str) -> None:
        with self._write():
            for task in self.tasks(run_id, model.DONE):
                waiting = self._all(
                    "SELECT tasks.id, tasks.name, tasks.workspace, deps.integrated_at"
                    " FROM deps JOIN tasks ON tasks.id = deps.task_id"
                    " WHERE deps.depends_on = ? AND deps.announced_at IS NULL"
                    " AND tasks.state = 'waiting' ORDER BY tasks.rowid",
                    task["id"],
                )
                pending = [
                    row
                    for row in waiting
                    if self._needs_integration(row, {**dict(task), "integrated_at": row["integrated_at"]})
                ]
                if not pending:
                    continue
                names = "、".join(f"{row['id']}（{row['name']}）" for row in pending)
                source = f"branch {task['branch']}（{task['workspace']}）" if task["branch"] else task["workspace"]
                self._notify(task, model.INTEGRATE, f"{source} の変更を、後続の作業場所へ取り込む。後続: {names}")
                for row in pending:
                    self._db.execute(
                        "UPDATE deps SET announced_at = ? WHERE task_id = ? AND depends_on = ?",
                        (self.now(), row["id"], task["id"]),
                    )

    def undelivered_notices(self, run_id: str) -> list[sqlite3.Row]:
        return self._all(
            "SELECT notices.*, tasks.name AS task_name, tasks.state AS task_state"
            " FROM notices JOIN tasks ON tasks.id = notices.task_id"
            " WHERE notices.run_id = ? AND notices.delivered_at IS NULL ORDER BY notices.id",
            run_id,
        )

    def mark_delivered(self, notice_ids: Iterable[int]) -> None:
        with self._write():
            self._db.executemany(
                "UPDATE notices SET delivered_at = ? WHERE id = ?", [(self.now(), notice_id) for notice_id in notice_ids]
            )

    def verification(self, verification_id: int) -> sqlite3.Row:
        row = self._one("SELECT * FROM verifications WHERE id = ?", verification_id)
        if row is None:
            raise NotFound(f"検証 {verification_id} はありません")
        return row

    def current_verification(self, task: Mapping[str, Any]) -> sqlite3.Row:
        return self._one(
            "SELECT * FROM verifications WHERE task_id = ? AND attempt = ? ORDER BY id DESC LIMIT 1",
            task["id"],
            task["attempt"],
        )

    def unfinished_verifications(self) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM verifications WHERE finished_at IS NULL AND pid IS NOT NULL ORDER BY id")

    def verification_wanted(self, verification_id: int) -> bool:
        return bool(
            self._one(
                "SELECT 1 FROM verifications JOIN tasks ON tasks.id = verifications.task_id"
                " WHERE verifications.id = ? AND tasks.state = 'verifying'"
                " AND verifications.id = (SELECT max(id) FROM verifications WHERE task_id = tasks.id)",
                verification_id,
            )
        )

    def claim_verification(self, verification_id: int, pid: int) -> bool:
        with self._write():
            if not self.verification_wanted(verification_id):
                return False
            claimed = self._db.execute(
                "UPDATE verifications SET pid = ? WHERE id = ? AND pid IS NULL AND finished_at IS NULL",
                (pid, verification_id),
            )
            return claimed.rowcount == 1

    def restart_verification(self, verification_id: int, lost_pid: Optional[int]) -> None:
        with self._write():
            self._db.execute(
                "UPDATE verifications SET pid = NULL, started_at = NULL, starts = starts + 1, spawned_at = ?"
                " WHERE id = ? AND pid IS ? AND finished_at IS NULL",
                (self.now(), verification_id, lost_pid),
            )

    def start_verification(self, verification_id: int, command: Optional[str]) -> None:
        with self._write():
            self._db.execute(
                "UPDATE verifications SET started_at = ?, command = ? WHERE id = ?",
                (self.now(), command, verification_id),
            )

    def unfinished_commands(self) -> list[str]:
        return [
            row["command"]
            for row in self._all("SELECT command FROM verifications WHERE finished_at IS NULL AND command IS NOT NULL")
        ]

    def finish_verification(self, verification_id: int, exit_code: Optional[int], timed_out: bool = False) -> None:
        with self._write():
            self._db.execute(
                "UPDATE verifications SET exit_code = ?, timed_out = ?, finished_at = ?"
                " WHERE id = ? AND finished_at IS NULL",
                (exit_code, int(timed_out), self.now(), verification_id),
            )

    def settle_verification(self, seen: Mapping[str, Any], failure: Optional[str]) -> None:
        with self._write():
            task = self._expect(seen)
            if failure is None:
                self._move(task["id"], model.DONE)
            elif task["rejections"] < model.MAX_SEND_BACKS:
                self._db.execute("UPDATE tasks SET rejections = rejections + 1 WHERE id = ?", (task["id"],))
                self._move(task["id"], model.RUNNING)
                self._queue_input(task, failure)
            else:
                self._raise_attention(task, model.VERIFY_FAILED, failure)
