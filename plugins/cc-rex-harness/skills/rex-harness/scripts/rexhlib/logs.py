from __future__ import annotations

import fcntl
import os
from pathlib import Path
from typing import Any, Mapping, Optional

from . import config, model
from .store import Store

KEEP_BYTES = 10 * 1024 * 1024
DEFAULT_DAYS = 30
DAY_SECONDS = 86400
CUT_LINE = "（ログが 10MB を超えたため、冒頭を省略した）\n".encode()

COMPLETE = "complete"
TRUNCATED = "truncated"
EXPIRED = "expired"
MISSING = "missing"


def location(home: Path, verification: Mapping[str, Any]) -> Path:
    return home / "logs" / Path(verification["log_path"]).name


def _temporary(path: Path) -> Path:
    return path.with_name(f"{path.name}.tmp")


def truncate(path: Path) -> None:
    if not path.exists() or path.stat().st_size <= KEEP_BYTES:
        return
    kept = KEEP_BYTES - len(CUT_LINE)
    with open(path, "rb") as log, open(_temporary(path), "wb") as shorter:
        log.seek(-kept, os.SEEK_END)
        shorter.write(CUT_LINE)
        shorter.write(log.read(kept))
    os.replace(_temporary(path), path)


def state(home: Path, verification: Mapping[str, Any]) -> Optional[str]:
    if verification["finished_at"] is None:
        return None
    if not verification["log_path"]:
        return EXPIRED
    try:
        with open(location(home, verification), "rb") as log:
            return TRUNCATED if log.read(len(CUT_LINE)) == CUT_LINE else COMPLETE
    except FileNotFoundError:
        return MISSING
    except OSError:
        return None


def _keep_days(home: Path) -> int:
    days = config.read(home, "keep_logs_days", DEFAULT_DAYS)
    if type(days) is not int or days < 0:
        raise config.ConfigError(f"{config.location(home)} の keep_logs_days が 0 以上の整数ではありません")
    return days


def clean(store: Store) -> list[str]:
    lock_path = store.home / "locks" / "cleanup.lock"
    try:
        lock = open(lock_path, "a")
    except OSError as error:
        return [f"{lock_path} を開けないため、検証ログを片付けずに続けます: {error.strerror}"]
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
        days, warnings = 0, []
        try:
            days = _keep_days(store.home)
        except config.ConfigError as error:
            warnings.append(f"{error}。古い検証ログを消さずに続けます")
        for row in store.finished_verifications_with_log():
            path = location(store.home, row)
            over = row["task_state"] in model.FINAL
            try:
                if over and 0 < days and days * DAY_SECONDS <= store.now() - row["finished_at"]:
                    path.unlink(missing_ok=True)
                    _temporary(path).unlink(missing_ok=True)
                    store.record_log_removal(row["id"])
                else:
                    _temporary(path).unlink(missing_ok=True)
                    truncate(path)
            except OSError as error:
                warnings.append(f"検証ログ {path} を片付けられません: {error.strerror}")
        return warnings
