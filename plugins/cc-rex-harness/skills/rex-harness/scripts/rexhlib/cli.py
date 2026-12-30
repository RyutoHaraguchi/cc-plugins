from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, NamedTuple, Optional, Sequence

from . import engine, inbox, logs, model, prompt, trust, verify, worktree
from .rexio import Rex, RexError
from .store import BranchTaken, Conflict, NotFound, Stale, Store, default_home

EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_CONFLICT = 3
EXIT_ALREADY_WAITING = 4
LOCK_ATTEMPTS = 5
LOCK_RETRY_SECONDS = 0.1
SCREEN_SECONDS = 5.0
SCREEN_POLL_SECONDS = 0.2
PASSED_ENVIRONMENT = ("CLAUDE_CONFIG_DIR", "CODEX_HOME")

LOG_TEXTS = {
    logs.TRUNCATED: "{path}（末尾の 10MB だけ残っている）",
    logs.EXPIRED: "ログは保存期間が過ぎたため残っていない",
    logs.MISSING: "{path}（ファイルが見つからない）",
}

HINTS = {
    model.ASK: "rexh answer {id} '<回答>'",
    model.APPROVAL: "成果を確かめて rexh approve {id} か rexh reject {id} '<理由>'",
    model.INTEGRATE: "取り込んだら rexh integrated {id}",
    model.BLOCKED: "タブ「{name}」でユーザーが答えると続く。続けられなければ rexh retry {id} か rexh cancel {id}",
    model.TURN_OPEN: "タブ「{name}」を確かめる。続けられなければ rexh retry {id} か rexh cancel {id}",
    model.VERIFY_FAILED: "rexh reject {id} '<直し方>'、rexh retry {id}、rexh cancel {id} のどれか",
    model.DEPENDENCY_CANCELLED: "rexh cancel {id}（必要なら依存先を変えて登録し直す）",
    model.REPORT_REJECTED: "タブ「{name}」で worker の様子を確かめる",
    model.REPORT_LATE: "rexh show {id} を見て、対応が要るか判断する",
}
TRUST_HINT = "フォルダの信頼を求める確認なので rexh allow {id} を試せる。allow が断ったら、" + HINTS[model.BLOCKED]
DEFAULT_HINT = "rexh show {id} とタブ「{name}」を見て、rexh retry {id} か rexh cancel {id}"

REPORT_REPLIES = {
    model.DONE: "完了を報告しました。ターンを終えてください",
    model.ASK: "質問を報告しました。作業を続けず、ターンを終えてください。回答はこの端末に届きます",
    model.FAIL: "失敗を報告しました。ターンを終えてください",
}


class UsageError(Exception):
    pass


class Context(NamedTuple):
    store: Store
    rex: Any
    clock: Any
    json: bool

    def show(self, data: Any, text: str) -> None:
        _print(self.json, data, text)


def _print(as_json: bool, data: Any, text: str) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2) if as_json else text, flush=True)


def _text(args: argparse.Namespace) -> str:
    text = _read(args.file) if args.file else args.text
    if not text or not inbox.plain_text(text):
        raise UsageError("文章が空です")
    return text


def _read(path: str) -> str:
    try:
        text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise UsageError(f"{path} を読めません: {error}")
    if "\0" in text:
        raise UsageError(f"{path} はテキストファイルではありません")
    return text


def _folder(path: str) -> str:
    if not os.path.isdir(path):
        raise UsageError(f"フォルダ {path} がありません")
    return worktree.canonical(path)


def _indent(text: str) -> str:
    return "\n".join(f"    {line}" if line else "" for line in text.strip().splitlines())


def _obstacles(store: Store, task: Mapping[str, Any]) -> list[str]:
    if task["state"] != model.WAITING:
        return []
    unmet = [
        f"{row['id']}（{row['name']}）の{'統合の記録' if row['state'] == model.DONE else '完了'}"
        for row in store.unmet_dependencies(task)
    ]
    if store.has_open_tab(task):
        unmet.append("前の worker のタブが閉じること")
    if store.has_running_verification(task):
        unmet.append("前の検証が止まること")
    return unmet or [
        f"フォルダを使っている {row['id']}（{row['name']}、{model.STATE_LABELS[row['state']]}、run {row['run_id']}）の完了"
        for row in store.folder_holders(task)
    ]


def _last_report(store: Store, task: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    reports = store.reports(task["id"])
    return reports[-1] if reports else None


def _task_data(store: Store, task: Mapping[str, Any]) -> dict[str, Any]:
    keys = ("id", "run_id", "name", "agent", "model", "style", "workspace", "branch", "verify", "state", "reason", "detail")
    report = _last_report(store, task)
    return {
        **{key: task[key] for key in keys},
        "edits": bool(task["edits"]),
        "attempt": task["attempt"],
        "rejections": task["rejections"],
        "depends_on": [row["id"] for row in store.dependencies(task["id"])],
        "waiting_for": _obstacles(store, task),
        "last_report": {"kind": report["kind"], "body": report["body"]} if report else None,
    }


def _state_text(task: Mapping[str, Any]) -> str:
    label = model.STATE_LABELS[task["state"]]
    return f"{label}: {model.REASON_LABELS[task['reason']]}" if task["reason"] else label


def _task_text(store: Store, task: Mapping[str, Any]) -> str:
    attempt = f"  試行 {task['attempt']}" if task["attempt"] > 1 else ""
    line = f"  {task['id']}  {task['name']}  [{_state_text(task)}]  {task['agent']}{attempt}"
    return "\n".join([line, *(f"      待っているもの: {obstacle}" for obstacle in _obstacles(store, task))])


def _hint(kind: str, body: Optional[str], task_id: str, name: str) -> str:
    asks_trust = kind == model.BLOCKED and body in trust.TOLD
    return "  → " + (TRUST_HINT if asks_trust else HINTS.get(kind, DEFAULT_HINT)).format(id=task_id, name=name)


def _run_create(ctx: Context, args: argparse.Namespace) -> None:
    cwd = _folder(args.cwd)
    session_id = ctx.rex.current_session()
    if session_id is None:
        raise UsageError("rex のタブの中で実行してください（REX_BLOCK がありません）")
    env = {name: os.environ[name] for name in PASSED_ENVIRONMENT if os.environ.get(name)}
    run_id = ctx.store.create_run(args.name, cwd, env, session_id)
    ctx.show({"run": run_id, "cwd": cwd}, f"run {run_id} を作りました（{cwd}）")


def _run_list(ctx: Context, args: argparse.Namespace) -> None:
    data, lines = [], []
    for run in ctx.store.runs():
        tasks = ctx.store.tasks(run["id"])
        finished = sum(task["state"] in model.FINAL for task in tasks)
        data.append({"run": run["id"], "name": run["name"], "cwd": run["cwd"], "tasks": len(tasks), "finished": finished})
        lines.append(f"{run['id']}  {run['name']}  {finished}/{len(tasks)}  {run['cwd']}")
    ctx.show(data, "\n".join(lines) or "run はありません")


def _worktree_path(ctx: Context, run: Mapping[str, Any], args: argparse.Namespace) -> str:
    path = worktree.location(run["cwd"], args.worktree)
    if not ctx.store.worktree_owner(path) and worktree.branch_exists(run["cwd"], args.worktree):
        raise UsageError(
            f"branch {args.worktree} は既にあります。別の名前にするか、作成済みの worktree を --workspace で指定してください"
        )
    return path


def _task_add(ctx: Context, args: argparse.Namespace) -> None:
    run = ctx.store.run(args.run)
    if not args.worktree and (args.base or args.prepare):
        raise UsageError("--base と --prepare は --worktree と一緒に使います")
    spec = _read(args.spec_file) if args.spec_file else args.spec
    if not spec.strip():
        raise UsageError("依頼文が空です")
    style = args.style or prompt.default_style(ctx.store.home)
    prompt.load_style(ctx.store.home, style)
    with _worktree_lock(ctx, fcntl.LOCK_SH):
        if args.worktree:
            workspace = _worktree_path(ctx, run, args)
        else:
            workspace = _folder(args.workspace) if args.workspace else run["cwd"]
        if worktree.is_being_removed(workspace):
            raise Conflict(f"{workspace} は worktree rm が消しかけたフォルダです。もう一度 rexh worktree rm を実行すると片付きます")
        task_id = ctx.store.add_task(
            run["id"],
            name=args.name,
            spec=spec,
            agent=args.agent,
            model_name=args.model,
            after=args.after,
            style=style,
            edits=not args.read_only,
            workspace=workspace,
            branch=args.worktree,
            base=args.base,
            prepare=args.prepare,
            verify=args.verify,
            verify_timeout=args.verify_timeout,
        )
    ctx.show(
        _task_data(ctx.store, ctx.store.task(task_id)), f"task {task_id}（{args.name}）を登録しました（{workspace}）"
    )


def _wait(ctx: Context, args: argparse.Namespace) -> int:
    run = ctx.store.run(args.run)
    with open(engine.wait_lock(ctx.store.home, run["id"]), "a") as lock:
        if not _take_lock(lock, ctx.clock, fcntl.LOCK_EX):
            return _fail(f"run {run['id']} の wait はもう動いています", EXIT_ALREADY_WAITING)
        for warning in logs.clean(ctx.store):
            print(f"rexh: {warning}", file=sys.stderr)
        _adopt_session(ctx, run)
        outcome = engine.Engine(ctx.store, ctx.rex, run["id"], clock=ctx.clock).wait()
        tasks = ctx.store.tasks(run["id"])
        ctx.show(_outcome_data(ctx.store, run, tasks, outcome), _outcome_text(ctx.store, run, tasks, outcome))
        ctx.store.mark_delivered(notice["id"] for notice in outcome.notices)
    return EXIT_FAILURE if outcome.kind == engine.REX_UNAVAILABLE else 0


@contextmanager
def _worktree_lock(ctx: Context, kind: int) -> Iterator[int]:
    with open(ctx.store.home / "locks" / "worktree.lock", "a") as lock:
        if not _take_lock(lock, ctx.clock, kind):
            raise Conflict("ほかの rexh が worktree を片付けているか、タスクを登録しています。少し待ってやり直してください")
        yield lock.fileno()


def _take_lock(lock: Any, clock: Any, kind: int) -> bool:
    for _ in range(LOCK_ATTEMPTS):
        try:
            fcntl.flock(lock, kind | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            clock.sleep(LOCK_RETRY_SECONDS)
    return False


def _adopt_session(ctx: Context, run: Mapping[str, Any]) -> None:
    try:
        current = ctx.rex.current_session()
        if current and run["session_id"] not in ctx.rex.sessions():
            ctx.store.set_run_session(run["id"], current)
    except RexError:
        return


def _outcome_data(
    store: Store, run: Mapping[str, Any], tasks: Sequence[Mapping[str, Any]], outcome: engine.Outcome
) -> dict[str, Any]:
    notices = [
        {
            "task": notice["task_id"],
            "name": notice["task_name"],
            "kind": notice["kind"],
            "body": notice["body"],
            "state": notice["task_state"],
        }
        for notice in outcome.notices
    ]
    return {
        "run": run["id"],
        "outcome": outcome.kind,
        "error": outcome.error or None,
        "others_progress": outcome.others_progress,
        "notices": notices,
        "tasks": [_task_data(store, task) for task in tasks],
    }


def _outcome_text(
    store: Store, run: Mapping[str, Any], tasks: Sequence[Mapping[str, Any]], outcome: engine.Outcome
) -> str:
    title = f"run {run['id']}（{run['name']}）"
    if outcome.kind == engine.REX_UNAVAILABLE:
        return f"{title}: rex の呼び出しに {engine.REX_FAILURE_SECONDS:g} 秒続けて失敗した。worker は止めていない\n{outcome.error}"
    if outcome.kind == engine.ALL_DONE:
        cancelled = sum(task["state"] == model.CANCELLED for task in tasks)
        summary = f"全タスク終了（完了 {len(tasks) - cancelled}、取り消し {cancelled}）" if cancelled else "全タスク完了"
        return f"{title}: {summary}\n\n" + "\n".join(_result_text(store, task) for task in tasks)
    if outcome.kind == engine.STALLED:
        unresolved = [_unresolved_text(store, task) for task in tasks if task["state"] not in model.FINAL]
        return f"{title}: 進められるタスクがない\n\n" + ("\n".join(unresolved) or "  タスクが登録されていない")
    notices = "\n\n".join(_notice_text(notice) for notice in outcome.notices)
    states = "\n".join(_task_text(store, task) for task in tasks)
    order = (
        "ほかのタスクが進むので、先に wait を裏で起動し直してから対応する"
        if outcome.others_progress
        else "ほかに進むタスクはないので、対応してから wait を裏で起動し直す"
    )
    return f"{title}: main の対応が必要。{order}\n\n{notices}\n\n現在の状態:\n{states}"


def _notice_text(notice: Mapping[str, Any]) -> str:
    parts = [f"[{model.NOTICE_LABELS[notice['kind']]}] {notice['task_id']}（{notice['task_name']}）"]
    if notice["body"].strip():
        parts.append(_indent(notice["body"]))
    parts.append(_hint(notice["kind"], notice["body"], notice["task_id"], notice["task_name"]))
    return "\n".join(parts)


def _result_text(store: Store, task: Mapping[str, Any]) -> str:
    report = _last_report(store, task)
    line = _task_text(store, task)
    return f"{line}\n{_indent(report['body'])}" if report and task["state"] == model.DONE else line


def _unresolved_text(store: Store, task: Mapping[str, Any]) -> str:
    line = _task_text(store, task)
    if task["state"] == model.WAITING:
        holders = [] if store.unmet_dependencies(task) else store.folder_holders(task)
        return "\n".join([line, *(_release_hint(row) for row in holders if row["run_id"] != task["run_id"])])
    report = _last_report(store, task)
    body = task["detail"] if task["reason"] else report and report["body"]
    kind = task["reason"] or (model.ASK if task["state"] == model.ASKING else task["state"])
    return "\n".join([line, *([_indent(body)] if body else []), _hint(kind, body, task["id"], task["name"])])


def _release_hint(holder: Mapping[str, Any]) -> str:
    resume = f"rexh wait --run {holder['run_id']}"
    if holder["state"] in model.FINAL:
        return f"  → {resume} を動かすと、{holder['id']} のタブが閉じてフォルダが空く"
    return (
        f"  → run {holder['run_id']} は別の指揮。rexh status --run {holder['run_id']} で確かめ、"
        f"続けるなら {resume}、手放すなら rexh cancel {holder['id']}"
    )


def _status(ctx: Context, args: argparse.Namespace) -> None:
    data, sections = [], []
    for run in [ctx.store.run(args.run)] if args.run else ctx.store.runs():
        tasks = ctx.store.tasks(run["id"])
        if not args.run and all(task["state"] in model.FINAL for task in tasks):
            continue
        data.append({"run": run["id"], "name": run["name"], "tasks": [_task_data(ctx.store, task) for task in tasks]})
        lines = [_task_text(ctx.store, task) for task in tasks] or ["  タスクが登録されていない"]
        sections.append("\n".join([f"run {run['id']}（{run['name']}）", *lines]))
    ctx.show(data, "\n\n".join(sections) or "動いている run はありません")


def _show(ctx: Context, args: argparse.Namespace) -> None:
    store, task = ctx.store, ctx.store.task(args.task)
    attempts = [
        {
            "attempt": row["n"],
            "block_id": row["block_id"],
            "agent_session_id": row["agent_session_id"],
            "closed": row["closed_at"] is not None,
            "prompt_path": str(store.home / "prompts" / f"{task['id']}-{row['n']}.md"),
        }
        for row in store.attempts(task["id"])
    ]
    reports = [{key: row[key] for key in ("attempt", "kind", "body")} for row in store.reports(task["id"])]
    inputs = [{key: row[key] for key in ("attempt", "state", "body")} for row in store.inputs(task["id"])]
    verifications = [
        {
            "attempt": row["attempt"],
            "exit_code": row["exit_code"],
            "timed_out": bool(row["timed_out"]),
            "finished": row["finished_at"] is not None,
            "log": logs.state(store.home, row),
            "log_path": str(logs.location(store.home, row)) if row["log_path"] else None,
        }
        for row in store.verifications(task["id"])
    ]
    data = {
        **_task_data(store, task),
        "spec": task["spec"],
        "attempts": attempts,
        "reports": reports,
        "inputs": inputs,
        "verifications": verifications,
    }
    lines = [_task_text(store, task), f"  作業フォルダ: {task['workspace']}"]
    if task["branch"]:
        lines.append(f"  branch: {task['branch']}")
    if task["detail"]:
        lines += ["  詳細:", _indent(task["detail"])]
    lines += ["  依頼:", _indent(task["spec"])]
    for row in attempts:
        lines.append(f"  試行 {row['attempt']}: タブ {row['block_id'] or '不明'}{'（閉じた）' if row['closed'] else ''}")
        lines.append(f"      依頼文の全文: {row['prompt_path']}")
        if row["agent_session_id"]:
            lines.append(f"      {task['agent']} の session: {row['agent_session_id']}")
    for row in reports:
        lines += [f"  報告（試行 {row['attempt']}、{row['kind']}）:", _indent(row["body"])]
    for row in inputs:
        state = {"sent": "送信済み", "unknown": "届いたか不明"}.get(row["state"], "未送信")
        lines += [f"  worker への連絡（試行 {row['attempt']}、{state}）:", _indent(row["body"])]
    for row in verifications:
        log = LOG_TEXTS.get(row["log"], "{path}").format(path=row["log_path"])
        lines.append(f"  検証（試行 {row['attempt']}、{_verification_text(row)}）: {log}")
    ctx.show(data, "\n".join(lines))


def _verification_text(row: Mapping[str, Any]) -> str:
    if not row["finished"]:
        return "実行中"
    if row["timed_out"]:
        return "時間切れ"
    return "中断" if row["exit_code"] is None else f"終了コード {row['exit_code']}"


def _confirm(ctx: Context, task_id: str, message: str) -> None:
    task = ctx.store.task(task_id)
    ctx.show(_task_data(ctx.store, task), f"task {task_id}（{task['name']}）{message}")


def _close_tab(ctx: Context, task: Mapping[str, Any]) -> None:
    try:
        engine.close_worker(ctx.store, ctx.rex, task)
    except RexError as error:
        print(f"rexh: worker のタブをまだ閉じていません。次の wait が閉じます（{error}）", file=sys.stderr)


def _take_reports_first(ctx: Context, task: Mapping[str, Any]) -> None:
    if task["attempt"] and engine.import_reports(ctx.store, task):
        raise Conflict(f"task {task['id']} に新しい報告が届いていました。wait を動かすと、その報告から扱います")


def _answer(ctx: Context, args: argparse.Namespace) -> None:
    request = ctx.store.check_answer(args.task)
    text = prompt.answer(_text(args))
    _take_reports_first(ctx, ctx.store.task(args.task))
    ctx.store.answer(request, text)
    _confirm(ctx, args.task, "への回答を記録しました。wait が worker に届けます")


def _approve(ctx: Context, args: argparse.Namespace) -> None:
    request, task = ctx.store.check_approve(args.task), ctx.store.task(args.task)
    if engine.observe_worker(ctx.store, ctx.rex, task).state in model.ACTIVE:
        raise Conflict(
            f"task {task['id']} の worker がまだ動いています。wait を動かすと、ターンが終わってからもう一度承認を求めます"
        )
    _take_reports_first(ctx, task)
    ctx.store.approve(request)
    _close_tab(ctx, task)
    _confirm(ctx, args.task, "を承認しました")


def _reject(ctx: Context, args: argparse.Namespace) -> None:
    request = ctx.store.check_reject(args.task)
    text = prompt.rejection(_text(args))
    _take_reports_first(ctx, ctx.store.task(args.task))
    ctx.store.reject(request, text)
    _confirm(ctx, args.task, "を差し戻しました。wait が worker に届けます")


def _allow(ctx: Context, args: argparse.Namespace) -> None:
    task = ctx.store.task(args.task)
    try:
        _accept_trust(ctx, task)
    except Conflict as refusal:
        raise Conflict(f"{refusal}\nタブ「{task['name']}」に確認が出ていれば、ユーザーに答えてもらってください")
    _confirm(ctx, args.task, "のフォルダの信頼に答えました。wait が動いていなければ、裏で起動してください")


def _accept_trust(ctx: Context, task: Mapping[str, Any]) -> None:
    request = ctx.store.check_allow(task["id"])
    if any(entry.kind != model.READY for entry in inbox.read(ctx.store.home, task["id"], task["attempt"])):
        raise Conflict(f"task {task['id']} の worker は、もう作業を始めています")
    block_id = ctx.store.attempt(task["id"], task["attempt"])["block_id"]

    def is_open() -> bool:
        return ctx.rex.observe(block_id).prompt == request["prompt"]

    def on_screen() -> Optional[trust.TrustPrompt]:
        return trust.read(task["agent"], ctx.rex.capture(block_id))

    if not is_open():
        raise Conflict("main に伝えた確認は、もう出ていません。wait を動かすと、いまの状態が分かります")
    if ctx.rex.observe(block_id).message != trust.REX_MESSAGES[task["agent"]]:
        raise Conflict("フォルダの信頼を求める確認ではありません")
    found = on_screen()
    _check_trust(ctx.store.run(task["run_id"])["cwd"], task, found)
    ctx.store.begin_allow(request)
    if found.select_key:
        ctx.rex.press(block_id, found.select_key)
    selected = found._replace(select_key=None)
    if not _comes_true(ctx.clock, lambda: on_screen() == selected and is_open() and on_screen() == selected):
        raise Conflict("同じ確認で「信頼する」が選ばれたことを確かめられません。enter は押していません")
    ctx.rex.press(block_id, "enter")
    if not _comes_true(ctx.clock, lambda: not is_open()):
        raise Conflict(f"enter を 1 回押しましたが、確認が {SCREEN_SECONDS:g} 秒たっても消えません")


def _check_trust(run_cwd: str, task: Mapping[str, Any], found: Optional[trust.TrustPrompt]) -> None:
    if found is None:
        raise Conflict(f"画面の下端が、{task['agent']} がフォルダの信頼を求める既知の画面と一致しません")
    if found.opened != task["workspace"] or not (task["branch"] or task["workspace"] == run_cwd):
        raise Conflict(f"開いているフォルダ {found.opened} は、run のフォルダでも、このタスク用に作った worktree でもありません")
    if found.scope != run_cwd:
        raise Conflict(f"信頼する範囲が、run のフォルダ {run_cwd} ではなく {found.scope} になります")


def _comes_true(clock: Any, check: Callable[[], bool]) -> bool:
    limit = clock.now() + SCREEN_SECONDS
    while not check():
        if clock.now() >= limit:
            return False
        clock.sleep(SCREEN_POLL_SECONDS)
    return True


def _retry(ctx: Context, args: argparse.Namespace) -> None:
    task = ctx.store.check_retry(args.task)
    _take_reports_first(ctx, task)
    unsent = [
        row["body"]
        for row in ctx.store.inputs(task["id"])
        if row["attempt"] == task["attempt"] and row["state"] != "sent"
    ]
    ctx.store.retry(task, prompt.retry_note(task, unsent, args.note))
    _close_tab(ctx, task)
    _confirm(ctx, args.task, "を待機に戻しました。wait が新しい worker を起動します")


def _cancel(ctx: Context, args: argparse.Namespace) -> None:
    stranded = ctx.store.cancel(args.task)
    task = ctx.store.task(args.task)
    _close_tab(ctx, task)
    message = "を取り消しました。フォルダの変更は戻していません" if task["attempt"] else "を取り消しました"
    if stranded:
        message += "\n要対応になった後続: " + "、".join(f"{row['id']}（{row['name']}）" for row in stranded)
    _confirm(ctx, args.task, message)


def _integrated(ctx: Context, args: argparse.Namespace) -> None:
    targets = ctx.store.integrate(args.task, args.into)
    names = "、".join(f"{row['id']}（{row['name']}）" for row in targets)
    ctx.show(
        {"task": args.task, "into": [row["id"] for row in targets]}, f"{args.task} の統合を記録しました。後続: {names}"
    )


def _worktree_remove(ctx: Context, args: argparse.Namespace) -> None:
    task = ctx.store.task(args.task)
    if not task["branch"]:
        raise UsageError(f"task {task['id']} に専用の worktree はありません")
    with _worktree_lock(ctx, fcntl.LOCK_EX) as lock:
        users = ctx.store.folder_users(task["workspace"], worktree.removal_place(task["workspace"]))
        if users:
            names = "、".join(f"{row['id']}（{row['name']}、{model.STATE_LABELS[row['state']]}）" for row in users)
            raise Conflict(f"worktree を使うタスクが残っています: {names}。完了か取り消しのタスクは、wait がタブを閉じると外れます")
        cwd = ctx.store.run(task["run_id"])["cwd"]
        worktree.remove(cwd, task["workspace"], task["branch"], args.discard_ignored, lock)
    ctx.show(
        {"task": task["id"], "removed": task["workspace"], "branch": task["branch"]},
        f"{task['workspace']} を消しました。branch {task['branch']} は残しています",
    )


def _report(args: argparse.Namespace) -> int:
    try:
        inbox.write(args.home or default_home(), args.task, args.attempt, args.kind, _text(args))
    except (UsageError, inbox.InvalidTask, inbox.TooLong) as error:
        return _fail(error, EXIT_USAGE)
    except inbox.Closed as error:
        return _fail(error, EXIT_CONFLICT)
    except OSError as error:
        return _fail(f"報告を書けません: {error}", EXIT_FAILURE)
    _print(args.json, {"task": args.task, "attempt": args.attempt, "kind": args.kind}, REPORT_REPLIES[args.kind])
    return 0


def _prepare(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="rexh __prepare")
    parser.add_argument("--task", required=True)
    parser.add_argument("--attempt", type=int, required=True)
    parser.add_argument("--run", required=True)
    parser.add_argument("command", nargs="+")
    args = parser.parse_args(argv)
    print(f"準備コマンドを実行します: {args.run}", flush=True)
    exit_code = subprocess.run(["/bin/sh", "-c", args.run]).returncode
    if exit_code != 0:
        problem = f"準備コマンドが終了コード {exit_code} で失敗した。出力はタブに残っている\n\n{args.run}"
        inbox.write(default_home(), args.task, args.attempt, model.FAIL, problem)
        return EXIT_FAILURE
    inbox.write(default_home(), args.task, args.attempt, model.READY, "")
    os.execvp(args.command[0], args.command)


def _seconds(value: str) -> float:
    seconds = float(value)
    if not 0 < seconds < float("inf"):
        raise ValueError(value)
    return seconds


def _filled(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("空の値は指定できません")
    return value


def _name(value: str) -> str:
    if not value.strip() or value != inbox.plain_text(value) or "\n" in value:
        raise ValueError(value)
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rexh", description="rex のタブで claude / codex の worker を指揮する")
    commands = parser.add_subparsers(required=True, metavar="COMMAND")
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--json", action="store_true", help="結果を JSON で出力する")

    def add(group: Any, name: str, action: Any, summary: str) -> argparse.ArgumentParser:
        command = group.add_parser(name, parents=[shared], help=summary, description=summary)
        command.set_defaults(action=action)
        return command

    def add_group(name: str, summary: str) -> Any:
        group = commands.add_parser(name, help=summary, description=summary)
        return group.add_subparsers(required=True, metavar="COMMAND")

    def add_text(command: argparse.ArgumentParser) -> None:
        text = command.add_mutually_exclusive_group(required=True)
        text.add_argument("text", nargs="?", metavar="TEXT")
        text.add_argument("--file", metavar="F", help="文章をファイルから読む（- は標準入力）")

    def add_task_command(name: str, action: Any, summary: str) -> argparse.ArgumentParser:
        command = add(commands, name, action, summary)
        command.add_argument("task", metavar="TASK")
        return command

    runs = add_group("run", "指揮の単位（run）を扱う")
    create = add(runs, "create", _run_create, "run を作る")
    create.add_argument("--name", required=True, type=_name)
    create.add_argument("--cwd", default=".", metavar="DIR", help="作業フォルダ（既定は現在のフォルダ）")
    add(runs, "list", _run_list, "run の一覧")

    task_add = add(add_group("task", "タスクを扱う"), "add", _task_add, "タスクを登録する")
    task_add.add_argument("--run", required=True)
    task_add.add_argument("--name", required=True, type=_name)
    spec = task_add.add_mutually_exclusive_group(required=True)
    spec.add_argument("--spec", metavar="TEXT", help="依頼文")
    spec.add_argument("--spec-file", metavar="F", help="依頼文のファイル（- は標準入力）")
    task_add.add_argument("--agent", required=True, choices=("claude", "codex"))
    task_add.add_argument("--model", type=_filled)
    task_add.add_argument("--after", action="append", default=[], type=_filled, metavar="TASK", help="依存先（繰り返し可）")
    task_add.add_argument("--verify", type=_filled, metavar="CMD", help="完了を確かめるコマンド。なければ main の承認を待つ")
    task_add.add_argument("--verify-timeout", type=_seconds, default=600, metavar="SEC", help="既定は 600 秒")
    task_add.add_argument("--read-only", action="store_true", help="編集しないタスク（同じフォルダで並列に動く）")
    task_add.add_argument("--style", type=_filled, metavar="NAME", help="作業流儀（none でなし）")
    place = task_add.add_mutually_exclusive_group()
    place.add_argument("--worktree", type=_filled, metavar="BRANCH", help="専用 worktree と branch を作って作業する")
    place.add_argument("--workspace", type=_filled, metavar="DIR", help="run と違うフォルダで作業する")
    task_add.add_argument("--base", type=_filled, metavar="REF", help="worktree の起点（既定は起動時の HEAD）")
    task_add.add_argument(
        "--prepare", type=_filled, metavar="CMD", help="worker を起動するたびに、その前に worktree で実行するコマンド"
    )

    add(commands, "wait", _wait, "タスクを進め、main の対応が必要になったら終了する").add_argument("--run", required=True)
    add(commands, "status", _status, "run とタスクの状態（省略時は終わっていない run すべて）").add_argument("--run")
    add_task_command("show", _show, "依頼文、報告、検証ログの場所")
    add_text(add_task_command("answer", _answer, "worker の質問に答える"))
    add_task_command("approve", _approve, "承認待ちのタスクを完了にする")
    add_text(add_task_command("reject", _reject, "理由を付けて同じ worker に差し戻す"))
    add_task_command("allow", _allow, "作業前の worker が出した、run のフォルダを信頼するかの確認に「信頼する」と答える")
    add_task_command("retry", _retry, "要対応のタスクを新しい worker でやり直す").add_argument("--note", metavar="TEXT")
    add_task_command("cancel", _cancel, "worker のタブを閉じてタスクを取り消す")
    integrated = add_task_command("integrated", _integrated, "タスクの変更を後続の作業場所に取り込んだと記録する")
    integrated.add_argument("--into", action="append", default=[], metavar="TASK", help="後続（繰り返し可）")

    remove = add(
        add_group("worktree", "専用 worktree を扱う"), "rm", _worktree_remove, "統合済みの worktree を消す（branch は残す）"
    )
    remove.add_argument("task", metavar="TASK")
    remove.add_argument("--discard-ignored", action="store_true", help="git が無視しているファイルも一緒に消す")

    for kind, summary in (
        (model.DONE, "worker 用: 完了を報告する"),
        (model.FAIL, "worker 用: 失敗を報告する"),
        (model.ASK, "worker 用: main に質問する"),
    ):
        report = add(commands, kind, None, summary)
        report.set_defaults(kind=kind)
        report.add_argument("--task", required=True)
        report.add_argument("--attempt", type=int, required=True, metavar="N")
        report.add_argument("--home", type=Path, metavar="DIR", help="台帳のフォルダ（省略時は REXH_HOME）")
        add_text(report)
    return parser


def main(argv: Optional[Sequence[str]] = None, rex: Any = None, clock: Any = engine.SystemClock) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["__verify"]:
        verify.run_detached(default_home(), int(argv[1]))
        return 0
    if argv[:1] == ["__prepare"]:
        return _prepare(argv[1:])
    args = _parser().parse_args(argv)
    if args.action is None:
        return _report(args)
    store = Store(default_home(), clock.now)
    try:
        return args.action(Context(store, rex or Rex(), clock, args.json), args) or 0
    except (Conflict, worktree.Refused) as error:
        return _fail(error, EXIT_CONFLICT)
    except (UsageError, NotFound, BranchTaken, prompt.StyleError, worktree.WorktreeError) as error:
        return _fail(error, EXIT_USAGE)
    except Stale as error:
        return _fail(f"task {error} の状態が変わりました。status を見てやり直してください", EXIT_CONFLICT)
    except RexError as error:
        return _fail(error, EXIT_FAILURE)
    except KeyboardInterrupt:
        return 130
    finally:
        store.close()


def _fail(error: Any, code: int) -> int:
    print(f"rexh: {error}", file=sys.stderr)
    return code
