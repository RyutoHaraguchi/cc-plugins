from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, NamedTuple, Optional, Sequence

from . import codex_sessions, inbox, model, prompt, verify, worktree
from .rexio import RexError, RexNotFound
from .store import Stale, Store

POLL_SECONDS = 1.0
LAUNCH_GRACE_SECONDS = 15.0
SPAWN_SECONDS = 10.0
REX_FAILURE_SECONDS = 30.0
ABANDONED_SECONDS = 60.0

NOTICES = "notices"
ALL_DONE = "all_done"
STALLED = "stalled"
REX_UNAVAILABLE = "rex_unavailable"


class SystemClock:
    now = staticmethod(time.time)
    sleep = staticmethod(time.sleep)


class Outcome(NamedTuple):
    kind: str
    notices: Sequence[Mapping[str, Any]] = ()
    error: str = ""
    others_progress: bool = False


def agent_command(task: Mapping[str, Any], attempt: Mapping[str, Any], reports: Path, text: str) -> list[str]:
    if task["agent"] == "claude":
        command = [os.environ.get("REXH_AGENT_CMD_CLAUDE", "claude"), "--permission-mode", "auto"]
        command += ["--session-id", attempt["agent_session_id"]]
    else:
        command = [os.environ.get("REXH_AGENT_CMD_CODEX", "codex"), "--approve-for-me", "--add-dir", str(reports)]
    if task["model"]:
        command += ["--model", task["model"]]
    return [*command, text]


def wait_lock(home: Path, run_id: str) -> Path:
    return home / "locks" / f"wait-{run_id}.lock"


def find_tab(store: Store, rex: Any, task: Mapping[str, Any]) -> Optional[str]:
    block_id = store.attempt(task["id"], task["attempt"])["block_id"]
    if block_id is None:
        block_id = rex.find(model.worker_label(task["id"], task["attempt"]))
        if block_id is not None:
            store.record_block(task, block_id)
    return block_id


def observe_worker(store: Store, rex: Any, task: Mapping[str, Any]) -> model.Observation:
    block_id = find_tab(store, rex, task)
    return rex.observe(block_id) if block_id else model.Observation(model.GONE)


def import_reports(store: Store, task: Mapping[str, Any]) -> bool:
    arrived = False
    for entry in inbox.read(store.home, task["id"], task["attempt"]):
        arrived |= store.import_report(task, entry)
        inbox.discard(store.home, task["id"], task["attempt"], entry)
    return arrived


def close_worker(store: Store, rex: Any, task: Mapping[str, Any]) -> None:
    if not store.has_open_tab(task):
        return
    inbox.close(store.home, task["id"], task["attempt"])
    import_reports(store, task)
    inbox.remove(store.home, task["id"], task["attempt"])
    block_id = find_tab(store, rex, task)
    if block_id:
        rex.close(block_id)
    store.mark_closed(task["id"], task["attempt"])


class Engine:
    def __init__(
        self,
        store: Store,
        rex: Any,
        run_id: str,
        clock: Any = SystemClock,
        spawn: Callable[[Path, int], None] = verify.spawn,
        is_running: Callable[[Path, int], bool] = verify.is_running,
        find_agent_session: Callable[..., Optional[str]] = codex_sessions.find,
    ):
        self.store = store
        self.rex = rex
        self.run_id = run_id
        self.clock = clock
        self.spawn = spawn
        self.is_running = is_running
        self.find_agent_session = find_agent_session
        self.observed: dict[tuple[str, int], tuple[model.Observation, float]] = {}
        self.unattended_since: dict[str, float] = {}
        self.rex_failing_since: Optional[float] = None
        self.rex_error = ""

    def wait(self) -> Outcome:
        while True:
            self.tick()
            outcome = self.outcome()
            if outcome:
                return outcome
            self.clock.sleep(POLL_SECONDS)

    def outcome(self) -> Optional[Outcome]:
        undelivered = self.store.undelivered_notices(self.run_id)
        tasks = self.store.tasks(self.run_id)
        prompts = {task["id"]: self._last_observed(task)[0].prompt for task in tasks}
        notices = [notice for notice in undelivered if notice["prompt"] in (None, prompts[notice["task_id"]])]
        if notices:
            asked = {notice["task_id"] for notice in notices if notice["kind"] == model.ASK}
            others_progress = any(self._can_progress(task) for task in tasks if task["id"] not in asked)
            return Outcome(NOTICES, notices, others_progress=others_progress)
        if self.rex_failing_since is not None:
            if self.clock.now() - self.rex_failing_since >= REX_FAILURE_SECONDS:
                return Outcome(REX_UNAVAILABLE, error=self.rex_error)
            return None
        if tasks and all(task["state"] in model.FINAL for task in tasks):
            return Outcome(ALL_DONE)
        return None if any(self._can_progress(task) for task in tasks) else Outcome(STALLED)

    def _can_progress(self, task: Mapping[str, Any]) -> bool:
        if task["state"] in model.PROGRESSING:
            return True
        if task["state"] == model.ASKING:
            return self._last_observed(task)[0].state == model.WORKING
        if task["state"] == model.ATTENTION:
            return self._last_observed(task)[0].state in model.RESUMES_ON.get(task["reason"], ())
        if task["state"] != model.WAITING or self.store.unmet_dependencies(task):
            return False
        return all(
            holder["state"] not in model.NEEDS_MAIN and not self._is_abandoned(holder["run_id"])
            for holder in self.store.folder_holders(task)
        )

    def _is_abandoned(self, run_id: str) -> bool:
        since = self.unattended_since.get(run_id)
        return since is not None and self.clock.now() - since >= ABANDONED_SECONDS

    def tick(self) -> None:
        failures = []
        for step, subject in self._steps():
            try:
                step(subject)
            except Stale:
                continue
            except RexError as error:
                failures.append(str(error))
        if not failures:
            self.rex_failing_since = None
        elif self.rex_failing_since is None:
            self.rex_failing_since = self.clock.now()
        self.rex_error = failures[0] if failures else ""

    def _steps(self) -> Iterator[tuple[Callable[[Any], None], Any]]:
        yield from ((self._watch_finished_turn, task) for task in self._tasks(model.VERIFYING, model.APPROVAL))
        yield from ((self._reap_verification, row) for row in self.store.unfinished_verifications())
        yield from ((self._recover_launch, task) for task in self._tasks(model.LAUNCHING))
        yield from ((self._follow, task) for task in self._tasks(model.RUNNING, model.ASKING, model.ATTENTION))
        yield from ((self._close_leftover_tab, task) for task in self.store.tasks_with_leftover_tab(self.run_id))
        yield from ((self._announce_integration, task) for task in self._tasks(model.DONE))
        yield from ((self._launch, task) for task in self._tasks(model.WAITING))
        yield self._watch_other_runs, self._tasks(model.WAITING)

    def _tasks(self, *states: str) -> list[Any]:
        return self.store.tasks(self.run_id, *states)

    def _watch_other_runs(self, waiting: Sequence[Mapping[str, Any]]) -> None:
        runs = {holder["run_id"] for task in waiting for holder in self.store.folder_holders(task)} - {self.run_id}
        self.unattended_since = {
            run_id: self.unattended_since.get(run_id, self.clock.now())
            for run_id in runs
            if not verify.is_locked(wait_lock(self.store.home, run_id))
        }

    def _watch_finished_turn(self, task: Mapping[str, Any]) -> None:
        if self._observe(task).state in model.ACTIVE:
            self.store.resume(task, model.RUNNING)
            return
        if not import_reports(self.store, task) and task["state"] == model.VERIFYING:
            self._check_verification(task)

    def _check_verification(self, task: Mapping[str, Any]) -> None:
        verification = self.store.current_verification(task)
        if verification["finished_at"] is None and self.is_running(self.store.home, verification["id"]):
            return
        verification = self.store.verification(verification["id"])
        if verification["finished_at"] is not None:
            self.store.settle_verification(task, self._verification_failure(task, verification))
            return
        spawned_at = verification["spawned_at"]
        if verification["pid"] is None and spawned_at and self.clock.now() - spawned_at < SPAWN_SECONDS:
            return
        if verification["starts"] >= verify.MAX_STARTS:
            self.store.raise_attention(
                task, model.VERIFY_LOST, f"検証のプロセスが {verify.MAX_STARTS} 回、結果を残さずに消えた"
            )
            return
        self._stop_verification(verification)
        self.store.restart_verification(verification["id"], verification["pid"])
        self.spawn(self.store.home, verification["id"])

    @staticmethod
    def _verification_failure(task: Mapping[str, Any], verification: Mapping[str, Any]) -> Optional[str]:
        if verification["exit_code"] == 0:
            return None
        outcome = f"終了コード {verification['exit_code']}"
        if verification["timed_out"]:
            outcome = f"制限時間の {task['verify_timeout']:g} 秒を超えた"
        return prompt.verification_failure(outcome, verification["log_path"])

    def _reap_verification(self, verification: Mapping[str, Any]) -> None:
        if self.store.verification_wanted(verification["id"]) or self.is_running(self.store.home, verification["id"]):
            return
        self._stop_verification(verification)
        self.store.finish_verification(verification["id"], None)

    @staticmethod
    def _stop_verification(verification: Mapping[str, Any]) -> None:
        if verification["command"]:
            verify.stop_command(verification["command"])

    def _recover_launch(self, task: Mapping[str, Any]) -> None:
        label = model.worker_label(task["id"], task["attempt"])
        block_id = self.rex.find(label)
        if block_id:
            self.store.record_launch(task, block_id)
        elif self.clock.now() - self.store.attempt(task["id"], task["attempt"])["claimed_at"] >= LAUNCH_GRACE_SECONDS:
            self.store.raise_attention(task, model.LAUNCH_LOST, f"タブ {label} が見つからない")

    def _follow(self, task: Mapping[str, Any]) -> None:
        if not task["attempt"]:
            return
        if self.store.has_input(task, "sending"):
            self.store.abandon_send(
                task, model.SEND_UNKNOWN, "入力の途中で wait が止まった。タブを開き、入力欄に文章が残っていないか確かめる"
            )
            return
        watched = task["state"] != model.ATTENTION or task["reason"] in model.RESUMES_ON
        observed = self._observe(task) if watched else model.Observation(model.QUIET)
        if import_reports(self.store, task):
            if task["state"] != model.RUNNING:
                return
            task = self.store.task(task["id"])
        attempt = self.store.attempt(task["id"], task["attempt"])
        report = self.store.pending_report(task)
        deadline = attempt["turn_deadline"]
        decision = model.decide(
            model.Situation(
                state=task["state"],
                reason=task["reason"],
                turn=attempt["turn"],
                observed=observed.state,
                settled=watched and self._is_settled(task, report),
                overdue=deadline is not None and self.clock.now() >= deadline,
                report=report["kind"] if report else None,
                queued_input=self.store.has_input(task, "queued"),
                new_prompt=observed.prompt is not None and observed.prompt != self.store.announced_prompt(task),
            )
        )
        self._apply(task, attempt, decision, observed, report)

    def _observe(self, task: Mapping[str, Any]) -> model.Observation:
        observed = observe_worker(self.store, self.rex, task)
        last, since = self._last_observed(task)
        since = since if observed.state == last.state else self.clock.now()
        self.observed[task["id"], task["attempt"]] = (observed, since)
        return observed

    def _last_observed(self, task: Mapping[str, Any]) -> tuple[model.Observation, float]:
        return self.observed.get((task["id"], task["attempt"]), (model.Observation(""), 0.0))

    def _is_settled(self, task: Mapping[str, Any], report: Optional[Mapping[str, Any]]) -> bool:
        observed, since = self._last_observed(task)
        if report:
            since = max(since, report["created_at"])
        return self.clock.now() - since >= model.SETTLE_SECONDS.get(observed.state, 0)

    def _apply(
        self,
        task: Mapping[str, Any],
        attempt: Mapping[str, Any],
        decision: model.Decision,
        observed: model.Observation,
        report: Optional[Mapping[str, Any]],
    ) -> None:
        turn_changed = decision.turn != attempt["turn"]
        if turn_changed and decision.turn == model.ENDED and task["agent"] == "codex":
            self._record_agent_session(task, attempt)
        if decision.action == model.STAY:
            if turn_changed:
                self.store.set_turn(task, decision.turn)
        elif decision.action == model.RESUME:
            self.store.resume(task, decision.turn)
        elif decision.action == model.TAKE_QUESTION:
            self.store.take_question(task, decision.turn)
        elif decision.action == model.FINISH:
            self.store.finish_turn(task)
        elif decision.action == model.SEND:
            self._send(task, attempt["block_id"])
        else:
            detail = report["body"] if decision.reason == model.FAILED else self._detail(decision.reason, observed)
            on_screen = observed.prompt if decision.reason == model.BLOCKED else None
            self.store.raise_attention(task, decision.reason, detail, decision.turn, on_screen)

    @staticmethod
    def _detail(reason: str, observed: model.Observation) -> str:
        return {
            model.BLOCKED: f"確認の内容: {observed.message or '（不明。タブを見る）'}",
            model.NOT_STARTED: f"{model.START_SECONDS:g} 秒たっても作業が始まらない。初回設定やエラーで止まっていることがある",
            model.NO_REPORT: observed.message,
            model.TURN_OPEN: "裏で動かしたコマンドか subagent が残っていることがある。終われば自動で検証に進む",
            model.EXITED: "タブかプロセスが終了した",
        }[reason]

    def _record_agent_session(self, task: Mapping[str, Any], attempt: Mapping[str, Any]) -> None:
        if attempt["agent_session_id"]:
            return
        found = self.find_agent_session(
            Path(json.loads(self.store.run(self.run_id)["env"]).get("CODEX_HOME") or Path.home() / ".codex"),
            task["workspace"],
            attempt["claimed_at"],
            self.store.known_agent_sessions(),
        )
        if found:
            self.store.record_agent_session(task["id"], task["attempt"], found)

    def _send(self, task: Mapping[str, Any], block_id: str) -> None:
        text = prompt.terminal_text(self.store.begin_send(task))
        try:
            self.rex.send(block_id, text)
        except RexNotFound:
            self.store.abandon_send(task, model.EXITED, "入力を送る前にタブが閉じた")
        except RexError as error:
            self.store.abandon_send(task, model.SEND_UNKNOWN, str(error))
        else:
            self.store.end_send(task)

    def _close_leftover_tab(self, task: Mapping[str, Any]) -> None:
        close_worker(self.store, self.rex, task)

    def _announce_integration(self, task: Mapping[str, Any]) -> None:
        ready = []
        for dependent in self.store.unannounced_dependents(task):
            try:
                self._prepare_workspace(dependent)
                ready.append(dependent)
            except (worktree.WorktreeError, OSError) as error:
                self.store.raise_attention(dependent, model.LAUNCH_FAILED, str(error))
        self.store.announce_integration(task, ready)

    def _prepare_workspace(self, task: Mapping[str, Any]) -> None:
        registered = task["workspace"]
        if task["branch"]:
            worktree.ensure(self.store.run(self.run_id)["cwd"], registered, task["branch"], task["base"])
        elif not os.path.isdir(registered):
            raise worktree.WorktreeError(f"作業フォルダ {registered} がない")
        actual = worktree.canonical(registered)
        if actual != registered:
            raise worktree.WorktreeError(f"作業フォルダ {registered} が、登録した後に {actual} を指すように変わった")

    def _launch(self, seen: Mapping[str, Any]) -> None:
        if not self.store.can_launch(seen):
            return
        self.rex.sessions()
        try:
            style = prompt.load_style(self.store.home, seen["style"])
        except prompt.StyleError as error:
            self.store.raise_attention(seen, model.LAUNCH_FAILED, str(error))
            return
        task = self.store.claim_launch(seen, str(uuid.uuid4()) if seen["agent"] == "claude" else None)
        if task is None:
            return
        label = model.worker_label(task["id"], task["attempt"])
        try:
            block_id = self._open_worker(task, label, style)
        except (RexError, worktree.WorktreeError, OSError) as error:
            block_id = self.rex.find(label)
            if block_id is None:
                self.store.raise_attention(task, model.LAUNCH_FAILED, str(error))
                return
        self.store.record_launch(task, block_id)

    def _open_worker(self, task: Mapping[str, Any], label: str, style: str) -> str:
        run = self.store.run(self.run_id)
        self._prepare_workspace(task)
        text = prompt.build(self.store.home, task, style, self.store.dependency_results(task["id"]))
        (self.store.home / "prompts" / f"{task['id']}-{task['attempt']}.md").write_text(text, encoding="utf-8")
        reports = inbox.create(self.store.home, task["id"], task["attempt"])
        command = agent_command(task, self.store.attempt(task["id"], task["attempt"]), reports, text)
        if task["prepare"]:
            identity = ["--task", task["id"], "--attempt", str(task["attempt"]), "--run", task["prepare"]]
            command = [str(prompt.REXH), "__prepare", *identity, "--", *command]
        return self.rex.launch(
            session=run["session_id"],
            cwd=task["workspace"],
            label=label,
            title=task["name"],
            env={**json.loads(run["env"]), "REXH_HOME": str(self.store.home)},
            command=command,
        )

