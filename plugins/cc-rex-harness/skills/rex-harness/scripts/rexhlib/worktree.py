from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional, Sequence


LISTED_FILES = 10
REMOVED = ".removed-"


class WorktreeError(Exception):
    pass


class Refused(WorktreeError):
    pass


def _git(cwd: str, *args: str, held: Sequence[int] = ()) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", cwd, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "LC_ALL": "C"},
            pass_fds=held,
        )
    except OSError as error:
        raise WorktreeError(f"git を実行できません: {error}")
    if result.returncode != 0:
        raise WorktreeError(result.stderr.strip() or f"git {args[0]} が終了コード {result.returncode} で失敗しました")
    return result.stdout.strip()


def _succeeds(cwd: str, *args: str) -> bool:
    try:
        _git(cwd, *args)
        return True
    except WorktreeError:
        return False


def canonical(path: str) -> str:
    resolved = os.path.realpath(path)
    if sys.platform != "darwin" or not os.path.isdir(resolved):
        return resolved
    folder = os.open(resolved, os.O_RDONLY)
    try:
        return os.fsdecode(fcntl.fcntl(folder, fcntl.F_GETPATH, b"\0" * 1024).rstrip(b"\0"))
    finally:
        os.close(folder)


def _common_dir(cwd: str) -> str:
    return canonical(_git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"))


def location(cwd: str, branch: str) -> str:
    _git(cwd, "check-ref-format", "--branch", branch)
    common = _common_dir(cwd)
    if os.path.basename(common) == ".git":
        repository = os.path.dirname(common)
    else:
        repository = canonical(_git(cwd, "rev-parse", "--show-toplevel"))
    return canonical(os.path.join(f"{repository}.rexh", branch))


def branch_exists(cwd: str, branch: str) -> bool:
    return _succeeds(cwd, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")


def ensure(cwd: str, path: str, branch: str, base: Optional[str]) -> None:
    if os.path.lexists(path):
        _check_reusable(cwd, path, branch)
        return
    _succeeds(cwd, *_detach_command(removal_place(path)))
    _forget_missing(cwd, path)
    if branch_exists(cwd, branch):
        _git(cwd, "worktree", "add", path, branch)
    else:
        start = _git(cwd, "rev-parse", "--verify", "--end-of-options", f"{base or 'HEAD'}^{{commit}}")
        _git(cwd, "worktree", "add", "--no-track", "-b", branch, path, start)


def _is_registered(cwd: str, folder: str) -> bool:
    return f"worktree {folder}" in _git(cwd, "worktree", "list", "--porcelain").splitlines()


def _forget_missing(cwd: str, folder: str, held: Sequence[int] = ()) -> None:
    if not os.path.lexists(folder) and _is_registered(cwd, folder):
        _git(cwd, "worktree", "remove", folder, held=held)


def removal_place(path: str) -> str:
    return os.path.join(os.path.dirname(path), REMOVED + os.path.basename(path))


def is_being_removed(folder: str) -> bool:
    return any(part.startswith(REMOVED) for part in Path(folder).parts)


def _detach_command(folder: str) -> Sequence[str]:
    return (f"--git-dir={folder}/.git", "update-ref", "--no-deref", "HEAD", "HEAD")


def _check_reusable(cwd: str, path: str, branch: str) -> None:
    if not os.path.isdir(path) or not _succeeds(path, "rev-parse") or _common_dir(path) != _common_dir(cwd):
        raise WorktreeError(f"{path} は、このリポジトリの worktree ではない")
    lock = Path(_git(path, "rev-parse", "--path-format=absolute", "--git-path", "locked"))
    if lock.exists() and lock.read_text().strip() == "initializing":
        raise WorktreeError(f"{path} は作成の途中で止まった worktree。中身を確かめて消してからやり直す")
    if not _succeeds(path, "symbolic-ref", "--quiet", "HEAD") or _git(path, "symbolic-ref", "HEAD") != f"refs/heads/{branch}":
        raise WorktreeError(f"{path} で branch {branch} が checkout されていない")


def remove(cwd: str, path: str, branch: str, discard_ignored: bool, lock: int) -> None:
    moved = removal_place(path)
    if not any(os.path.lexists(folder) or _is_registered(cwd, folder) for folder in (path, moved)):
        raise Refused(f"{path} はもうありません")
    try:
        if os.path.lexists(path):
            _check_reusable(cwd, path, branch)
            _check_disposable(cwd, path, discard_ignored)
            _clear_moved(cwd, moved, discard_ignored, lock)
            _git(cwd, "worktree", "move", path, moved, held=[lock])
        _clear_moved(cwd, moved, discard_ignored, lock)
        _forget_missing(cwd, path, held=[lock])
    except WorktreeError as error:
        raise Refused(f"worktree を消しません: {error}")
    _remove_empty_parents(path)


def _clear_moved(cwd: str, moved: str, discard_ignored: bool, lock: int) -> None:
    if os.path.lexists(moved):
        try:
            _delete_moved(cwd, moved, discard_ignored, lock)
        except (WorktreeError, OSError) as error:
            raise WorktreeError(f"消しかけの worktree を {moved} に残しています。{error}")
    _forget_missing(cwd, moved, held=[lock])


def _delete_moved(cwd: str, moved: str, discard_ignored: bool, lock: int) -> None:
    if os.listdir(moved):
        top = canonical(_git(moved, "rev-parse", "--show-toplevel"))
        if top != canonical(moved) or _common_dir(moved) != _common_dir(cwd):
            raise WorktreeError("このリポジトリの worktree として読めません")
        _check_disposable(cwd, moved, discard_ignored, expected=("! ", "# ", "1 .D "))
        _git(cwd, *_detach_command(moved), held=[lock])
        _git(moved, "clean", "-ffdqX", held=[lock])
    for entry in sorted(os.scandir(moved), key=lambda entry: entry.name == ".git"):
        if entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path)
        else:
            os.unlink(entry.path)
    os.rmdir(moved)


def _check_disposable(cwd: str, folder: str, discard_ignored: bool, expected: tuple[str, ...] = ("! ", "# ")) -> None:
    options = ("--porcelain=v2", "--ignored", "--untracked-files=normal")
    status = _git(folder, "-c", "core.quotePath=false", "status", *options).split("\n")
    if any(line and not line.startswith(expected) for line in status):
        raise Refused(f"{folder} に commit していない変更があります")
    tracked = _git(folder, "ls-files", "-v").splitlines()
    if any(line[0] == "S" or line[0].islower() for line in tracked):
        raise Refused(f"{folder} に、git が変更を調べないファイルがあります（assume-unchanged か skip-worktree）")
    if not _succeeds(cwd, "merge-base", "--is-ancestor", _git(folder, "rev-parse", "HEAD"), "HEAD"):
        raise Refused(f"{folder} の commit が {cwd} の HEAD に含まれていません")
    ignored = [line[2:] for line in status if line.startswith("! ")]
    if discard_ignored or not ignored:
        return
    names = [f"  {name}" for name in ignored[:LISTED_FILES]]
    if len(ignored) > LISTED_FILES:
        names.append(f"  ほか {len(ignored) - LISTED_FILES} 件")
    raise Refused(
        f"{folder} に、git が無視しているファイルがあります。中身を確かめ、消してよければ --discard-ignored を付けてください\n"
        + "\n".join(names)
    )


def _remove_empty_parents(path: str) -> None:
    folder = os.path.dirname(path)
    while folder != os.path.dirname(folder):
        try:
            os.rmdir(folder)
        except OSError:
            return
        if folder.endswith(".rexh"):
            return
        folder = os.path.dirname(folder)
