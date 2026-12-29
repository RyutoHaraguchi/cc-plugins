from __future__ import annotations

import fcntl
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional


class WorktreeError(Exception):
    pass


class Refused(WorktreeError):
    pass


def _git(cwd: str, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", cwd, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "LC_ALL": "C"},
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
    if f"worktree {path}" in _git(cwd, "worktree", "list", "--porcelain").splitlines():
        _git(cwd, "worktree", "remove", path)
    if branch_exists(cwd, branch):
        _git(cwd, "worktree", "add", path, branch)
    else:
        start = _git(cwd, "rev-parse", "--verify", "--end-of-options", f"{base or 'HEAD'}^{{commit}}")
        _git(cwd, "worktree", "add", "--no-track", "-b", branch, path, start)


def _check_reusable(cwd: str, path: str, branch: str) -> None:
    if not os.path.isdir(path) or not _succeeds(path, "rev-parse") or _common_dir(path) != _common_dir(cwd):
        raise WorktreeError(f"{path} は、このリポジトリの worktree ではない")
    lock = Path(_git(path, "rev-parse", "--path-format=absolute", "--git-path", "locked"))
    if lock.exists() and lock.read_text().strip() == "initializing":
        raise WorktreeError(f"{path} は作成の途中で止まった worktree。中身を確かめて消してからやり直す")
    if not _succeeds(path, "symbolic-ref", "--quiet", "HEAD") or _git(path, "symbolic-ref", "HEAD") != f"refs/heads/{branch}":
        raise WorktreeError(f"{path} で branch {branch} が checkout されていない")


def remove(cwd: str, path: str, branch: str) -> None:
    if not os.path.isdir(path):
        raise Refused(f"{path} はもうありません")
    try:
        _check_reusable(cwd, path, branch)
        if _git(path, "status", "--porcelain", "--untracked-files=all"):
            raise Refused(f"{path} に commit していない変更があります")
        tracked = _git(path, "ls-files", "-v").splitlines()
        if any(line[0] == "S" or line[0].islower() for line in tracked):
            raise Refused(f"{path} に、git が変更を調べないファイルがあります（assume-unchanged か skip-worktree）")
        if not _succeeds(cwd, "merge-base", "--is-ancestor", f"refs/heads/{branch}", "HEAD"):
            raise Refused(f"branch {branch} の commit が {cwd} の HEAD に含まれていません")
        _git(cwd, "worktree", "remove", path)
    except WorktreeError as error:
        raise Refused(f"worktree を消しません: {error}")
    _remove_empty_parents(path)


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
