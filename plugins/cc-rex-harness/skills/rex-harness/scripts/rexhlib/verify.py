from __future__ import annotations

import fcntl
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Mapping, Optional

from . import logs
from .prompt import REXH
from .store import Store

POLL_SECONDS = 0.2
TERMINATE_SECONDS = 5.0
MAX_STARTS = 3
RUN_WHEN_TOLD = 'read -r go && exec /bin/sh -c "$0" </dev/null'


def spawn(home: Path, verification_id: int) -> None:
    with open(home / "logs" / "verify-runner.log", "ab") as errors:
        subprocess.run(
            [sys.executable, str(REXH), "__verify", str(verification_id)],
            env={**os.environ, "REXH_HOME": str(home)},
            stdin=subprocess.DEVNULL,
            stdout=errors,
            stderr=errors,
            start_new_session=True,
            check=True,
        )


def _runner_lock(home: Path, verification_id: int) -> Path:
    return home / "locks" / f"verification-{verification_id}.lock"


def is_running(home: Path, verification_id: int) -> bool:
    return is_locked(_runner_lock(home, verification_id))


def is_locked(path: Path) -> bool:
    try:
        with open(path) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def _processes() -> list[tuple[int, int, str]]:
    listing = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,lstart="], capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"}
    )
    rows = (line.split(None, 2) for line in listing.stdout.splitlines())
    return [(int(row[0]), int(row[1]), row[2].strip()) for row in rows if len(row) == 3]


def _identity(pid: int) -> Optional[str]:
    return next((f"{pid} {started}" for found, _, started in _processes() if found == pid), None)


def _descendants(pid: int) -> list[int]:
    children: dict[int, list[int]] = {}
    for child, parent, _ in _processes():
        children.setdefault(parent, []).append(child)
    found: list[int] = []
    pending = [pid]
    while pending:
        for child in children.get(pending.pop(), []):
            found.append(child)
            pending.append(child)
    return found


def _signal(send: Any, target: int, number: int) -> bool:
    try:
        send(target, number)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _stop(leader: int, process: Optional[subprocess.Popen] = None) -> None:
    strays = [pid for pid in _descendants(leader) if _group_of(pid) != leader]
    for number in (signal.SIGTERM, signal.SIGKILL):
        _signal(os.killpg, leader, number)
        for pid in strays:
            _signal(os.kill, pid, number)
        limit = time.monotonic() + TERMINATE_SECONDS
        while time.monotonic() < limit:
            running = process is not None and process.poll() is None
            if not running and not _signal(os.killpg, leader, 0) and not any(_signal(os.kill, pid, 0) for pid in strays):
                return
            time.sleep(0.05)


def _group_of(pid: int) -> Optional[int]:
    try:
        return os.getpgid(pid)
    except ProcessLookupError:
        return None


def stop_command(command: str) -> None:
    pid = int(command.split(None, 1)[0])
    if _identity(pid) == command:
        _stop(pid)


class Runner:
    def __init__(self, store: Store, verification_id: int):
        self.store = store
        self.id = verification_id

    def run(self) -> None:
        path = _runner_lock(self.store.home, self.id)
        with open(path, "a") as alive:
            fcntl.flock(alive, fcntl.LOCK_EX)
            if not self.store.claim_verification(self.id, os.getpid()):
                return
            with open(self.store.home / "locks" / "verify.lock", "a") as turn:
                exit_code, timed_out = self._execute() if self._wait_for(turn) else (None, False)
                self._truncate_log()
                self.store.finish_verification(self.id, exit_code, timed_out)
            path.unlink()

    def _truncate_log(self) -> None:
        path = logs.location(self.store.home, self.store.verification(self.id))
        try:
            logs.truncate(path)
        except OSError as error:
            print(f"検証ログ {path} を切り詰められません: {error.strerror}", file=sys.stderr, flush=True)

    def _wait_for(self, turn: Any) -> bool:
        while self.store.verification_wanted(self.id):
            try:
                fcntl.flock(turn, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                time.sleep(POLL_SECONDS)
        return False

    def _execute(self) -> tuple[Optional[int], bool]:
        for command in self.store.unfinished_commands():
            stop_command(command)
        verification = self.store.verification(self.id)
        task = self.store.task(verification["task_id"])
        with open(logs.location(self.store.home, verification), "wb") as log:
            try:
                process = subprocess.Popen(
                    ["/bin/sh", "-c", RUN_WHEN_TOLD, task["verify"]],
                    cwd=task["workspace"],
                    stdin=subprocess.PIPE,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                )
            except OSError as error:
                log.write(f"{error}\n".encode())
                return 127, False
        try:
            with process.stdin as gate:
                command = _identity(process.pid)
                if command is None:
                    raise RuntimeError(f"検証のプロセス {process.pid} を ps で確かめられません")
                self.store.start_verification(self.id, command)
                gate.write(b"\n")
            return self._watch(process, task)
        finally:
            _stop(process.pid, process)

    def _watch(self, process: subprocess.Popen, task: Mapping[str, Any]) -> tuple[Optional[int], bool]:
        limit = time.monotonic() + task["verify_timeout"]
        while True:
            try:
                return process.wait(timeout=POLL_SECONDS), False
            except subprocess.TimeoutExpired:
                pass
            if time.monotonic() >= limit:
                return None, True
            if not self.store.verification_wanted(self.id):
                return None, False


def run_detached(home: Path, verification_id: int) -> None:
    if os.fork() == 0:
        Runner(Store(home), verification_id).run()
