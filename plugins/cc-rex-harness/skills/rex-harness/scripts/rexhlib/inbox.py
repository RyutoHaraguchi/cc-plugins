from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
import time
from pathlib import Path
from typing import Iterator, NamedTuple, Optional

from . import model

MAX_BYTES = 256 * 1024
KINDS = frozenset({model.DONE, model.ASK, model.FAIL, model.READY})

_ESCAPE_SEQUENCE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[\]PX^_].*?(?:\x1b\\|\x07|$)|[ -/]*[0-~])", re.DOTALL)
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


class InvalidTask(Exception):
    pass


class TooLong(Exception):
    pass


class Closed(Exception):
    pass


class Entry(NamedTuple):
    name: str
    kind: str = ""
    body: str = ""
    problem: Optional[str] = None


def plain_text(text: str) -> str:
    text = _ESCAPE_SEQUENCE.sub("", text.replace("\r\n", "\n"))
    return _CONTROL.sub("", text.replace("\r", "\n")).strip()


def folder(home: Path, task_id: str, attempt: int) -> Path:
    if not re.fullmatch(r"[a-z0-9]+", task_id) or attempt < 1:
        raise InvalidTask(f"task の指定が正しくありません: {task_id} {attempt}")
    return home / "inbox" / f"{task_id}-{attempt}"


def create(home: Path, task_id: str, attempt: int) -> Path:
    path = folder(home, task_id, attempt)
    path.mkdir(mode=0o700)
    return path


def _closed_folder(home: Path, task_id: str, attempt: int) -> Path:
    path = folder(home, task_id, attempt)
    return path.with_name(f"{path.name}.closed")


def close(home: Path, task_id: str, attempt: int) -> None:
    closed = _closed_folder(home, task_id, attempt)
    if os.path.lexists(closed):
        return
    try:
        folder(home, task_id, attempt).rename(closed)
    except FileNotFoundError:
        return


def remove(home: Path, task_id: str, attempt: int) -> None:
    closed = _closed_folder(home, task_id, attempt)
    if closed.is_symlink():
        closed.unlink()
    else:
        shutil.rmtree(closed, ignore_errors=True)


def write(home: Path, task_id: str, attempt: int, kind: str, body: str) -> None:
    path = folder(home, task_id, attempt)
    data = json.dumps({"kind": kind, "body": body}, ensure_ascii=False).encode("utf-8", "replace")
    if len(data) > MAX_BYTES:
        raise TooLong(f"文章が長すぎます（上限 {MAX_BYTES // 1024} KB）。要点だけを報告してください")
    name = f"{time.time_ns():020d}-{secrets.token_hex(4)}.json"
    unfinished = path / f".{name}"
    try:
        unfinished.write_bytes(data)
        unfinished.rename(path / name)
    except (FileNotFoundError, NotADirectoryError):
        raise Closed(f"task {task_id} の試行 {attempt} は終わっています。作業を止めて、ターンを終えてください")


def _open_folder(home: Path, task_id: str, attempt: int) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        return os.open(folder(home, task_id, attempt), flags)
    except FileNotFoundError:
        return os.open(_closed_folder(home, task_id, attempt), flags)


def read(home: Path, task_id: str, attempt: int) -> Iterator[Entry]:
    try:
        parent = _open_folder(home, task_id, attempt)
    except OSError:
        return
    try:
        for name in sorted(os.listdir(parent)):
            if not name.startswith("."):
                yield _read_entry(parent, name)
    finally:
        os.close(parent)


def _read_entry(parent: int, name: str) -> Entry:
    try:
        file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(file).st_mode):
                return Entry(name, problem="通常のファイルではない")
            with open(file, "rb", closefd=False) as source:
                data = source.read(MAX_BYTES + 1)
        finally:
            os.close(file)
    except OSError as error:
        return Entry(name, problem=f"開けない（{error.strerror}）")
    return Entry(name, problem="大きすぎる") if len(data) > MAX_BYTES else _parse(name, data)


def _parse(name: str, data: bytes) -> Entry:
    try:
        content = json.loads(data.decode("utf-8"))
        if not isinstance(content, dict) or set(content) != {"kind", "body"}:
            return Entry(name, problem="項目が正しくない")
        kind, body = content["kind"], content["body"]
        if not isinstance(kind, str) or kind not in KINDS or not isinstance(body, str):
            return Entry(name, problem="種類か本文が正しくない")
        body.encode("utf-8")
    except (ValueError, RecursionError):
        return Entry(name, problem="JSON として読めない")
    body = plain_text(body)
    if not body and kind != model.READY:
        return Entry(name, problem="本文が空")
    return Entry(name, kind, body)


def discard(home: Path, task_id: str, attempt: int, entry: Entry) -> None:
    try:
        parent = _open_folder(home, task_id, attempt)
    except OSError:
        return
    try:
        if entry.problem is None:
            os.unlink(entry.name, dir_fd=parent)
        else:
            rejected = home / "rejected" / f"{task_id}-{attempt}-{secrets.token_hex(4)}"
            os.rename(entry.name, rejected, src_dir_fd=parent)
    except OSError:
        return
    finally:
        os.close(parent)
