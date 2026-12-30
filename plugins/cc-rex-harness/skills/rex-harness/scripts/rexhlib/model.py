from __future__ import annotations

import json
import os
from typing import Any, Mapping, NamedTuple, Optional, Sequence

WAITING = "waiting"
LAUNCHING = "launching"
RUNNING = "running"
ASKING = "asking"
VERIFYING = "verifying"
APPROVAL = "approval"
ATTENTION = "attention"
DONE = "done"
CANCELLED = "cancelled"

TRANSITIONS = {
    WAITING: {LAUNCHING, ATTENTION, CANCELLED},
    LAUNCHING: {RUNNING, ATTENTION},
    RUNNING: {ASKING, VERIFYING, APPROVAL, ATTENTION, CANCELLED},
    ASKING: {RUNNING, ATTENTION, CANCELLED},
    VERIFYING: {DONE, RUNNING, ATTENTION, CANCELLED},
    APPROVAL: {DONE, RUNNING, CANCELLED},
    ATTENTION: {WAITING, RUNNING, ATTENTION, CANCELLED},
    DONE: set(),
    CANCELLED: set(),
}
FINAL = frozenset({DONE, CANCELLED})
ATTEMPT_OVER = FINAL | {WAITING}
PROGRESSING = frozenset({LAUNCHING, RUNNING, VERIFYING})
NEEDS_MAIN = frozenset({ASKING, APPROVAL, ATTENTION})

STATE_LABELS = {
    WAITING: "待機",
    LAUNCHING: "起動中",
    RUNNING: "実行中",
    ASKING: "質問中",
    VERIFYING: "検証中",
    APPROVAL: "承認待ち",
    ATTENTION: "要対応",
    DONE: "完了",
    CANCELLED: "取り消し",
}

EXITED = "exited"
NOT_STARTED = "not_started"
NO_REPORT = "no_report"
TURN_OPEN = "turn_open"
FAILED = "failed"
VERIFY_FAILED = "verify_failed"
VERIFY_LOST = "verify_lost"
SEND_UNKNOWN = "send_unknown"
LAUNCH_LOST = "launch_lost"
LAUNCH_FAILED = "launch_failed"
DEPENDENCY_CANCELLED = "dependency_cancelled"

STARTING = "starting"
ENDED = "ended"

WORKING = "working"
BLOCKED = "blocked"
QUIET = "quiet"
GONE = "gone"
ACTIVE = frozenset({WORKING, BLOCKED})

ASK = "ask"
FAIL = "fail"
READY = "ready"

INTEGRATE = "integrate"
REPORT_REJECTED = "report_rejected"
REPORT_LATE = "report_late"

REASON_LABELS = {
    BLOCKED: "worker が確認待ちで止まっている",
    NOT_STARTED: "worker の作業開始を確認できない",
    NO_REPORT: "worker が報告せずにターンを終えた",
    TURN_OPEN: "完了の報告後も worker のターンが終わらない",
    EXITED: "worker が途中で終了した",
    FAILED: "worker が失敗を報告した",
    VERIFY_FAILED: "検証に通らない",
    VERIFY_LOST: "検証のプロセスが繰り返し消えた",
    SEND_UNKNOWN: "worker への入力が届いたか分からない",
    LAUNCH_LOST: "起動の途中で中断し、worker のタブが見つからない",
    LAUNCH_FAILED: "worker を起動できない",
    DEPENDENCY_CANCELLED: "依存先のタスクが取り消された",
}
NOTICE_LABELS = {
    ASK: "質問",
    APPROVAL: "承認待ち",
    INTEGRATE: "統合待ち",
    REPORT_REJECTED: "読めない報告",
    REPORT_LATE: "終わった試行から届いた報告",
    **REASON_LABELS,
}

RESUMES_ON = {
    BLOCKED: {WORKING, QUIET},
    NOT_STARTED: {WORKING},
    NO_REPORT: {WORKING},
    SEND_UNKNOWN: {WORKING},
    TURN_OPEN: {QUIET},
}
OUTLASTS_DONE = frozenset({BLOCKED, TURN_OPEN})

PROMPT_LABEL = "確認の内容: "
SETTLE_SECONDS = {QUIET: 3.0, WORKING: 30.0}
START_SECONDS = 60.0
PREPARE_SECONDS = 1800.0
DONE_REPORT_SECONDS = 600.0
MAX_SEND_BACKS = 2


class InvalidTransition(Exception):
    pass


def check_transition(source: str, target: str) -> None:
    if target not in TRANSITIONS[source]:
        raise InvalidTransition(f"{source} -> {target}")


class Observation(NamedTuple):
    state: str
    message: str = ""
    prompt: Optional[str] = None


def reopens(report: str, state: str, reason: Optional[str]) -> bool:
    if state == ATTENTION:
        return report != DONE or reason not in OUTLASTS_DONE
    return state in (ASKING, VERIFYING, APPROVAL)


def classify(records: Sequence[Mapping[str, Any]]) -> Observation:
    blocked = [record for record in records if record.get("state") == BLOCKED]
    if blocked:
        newest = max(blocked, key=lambda record: record.get("updated_at") or "")
        prompt = json.dumps([newest.get(key) for key in ("updated_at", "id", "msg")], ensure_ascii=False)
        return Observation(BLOCKED, newest.get("msg") or newest.get("id") or "", prompt)
    messages = {record.get("state"): record.get("msg") or "" for record in records}
    if WORKING in messages:
        return Observation(WORKING, messages[WORKING])
    return Observation(QUIET, next((text for text in messages.values() if text), ""))


class Situation(NamedTuple):
    state: str
    turn: str
    observed: str
    settled: bool = False
    overdue: bool = False
    report: Optional[str] = None
    queued_input: bool = False
    reason: Optional[str] = None
    new_prompt: bool = False


STAY = "stay"
RESUME = "resume"
TAKE_QUESTION = "take_question"
FINISH = "finish"
SEND = "send"
RAISE = "raise"


class Decision(NamedTuple):
    action: str
    turn: str
    reason: Optional[str] = None


def _next_turn(now: Situation) -> str:
    if now.observed == GONE:
        return ENDED
    started = now.observed == WORKING or (now.turn == STARTING and now.report is not None)
    turn = RUNNING if started else now.turn
    if turn == RUNNING and now.observed == QUIET and now.settled:
        return ENDED
    return turn


def decide(now: Situation) -> Decision:
    turn = _next_turn(now)
    if now.state == ASKING:
        return _decide_asking(now, turn)
    if now.state == ATTENTION:
        return _decide_attention(now, turn)
    return _decide_running(now, turn)


def _decide_asking(now: Situation, turn: str) -> Decision:
    working_on = now.observed == WORKING and now.settled and not now.queued_input
    answered_in_tab = now.turn == ENDED and now.observed == WORKING
    if answered_in_tab or working_on:
        return Decision(RESUME, RUNNING)
    if now.observed == GONE:
        return Decision(RAISE, turn, EXITED)
    return Decision(STAY, turn)


def _decide_attention(now: Situation, turn: str) -> Decision:
    if now.reason not in RESUMES_ON:
        return Decision(STAY, now.turn)
    if now.new_prompt:
        return Decision(RAISE, turn, BLOCKED)
    if now.observed == GONE:
        return Decision(RESUME, turn) if now.report else Decision(RAISE, turn, EXITED)
    if now.observed in RESUMES_ON[now.reason] and (now.observed != QUIET or now.settled):
        return Decision(RESUME, turn)
    return Decision(STAY, turn)


def _decide_running(now: Situation, turn: str) -> Decision:
    if now.report == ASK:
        return Decision(TAKE_QUESTION, turn)
    if now.report == FAIL:
        return Decision(RAISE, turn, FAILED)
    if now.observed == GONE:
        finished = now.report and not now.queued_input
        return Decision(FINISH, turn) if finished else Decision(RAISE, turn, EXITED)
    if now.observed == BLOCKED:
        return Decision(RAISE, turn, BLOCKED)
    if turn == ENDED:
        if now.queued_input:
            return Decision(SEND, turn)
        return Decision(FINISH, turn) if now.report else Decision(RAISE, turn, NO_REPORT)
    if turn == STARTING and now.overdue:
        return Decision(RAISE, turn, NOT_STARTED)
    if now.report and now.overdue:
        return Decision(RAISE, turn, TURN_OPEN)
    return Decision(STAY, turn)


def folders_overlap(a: str, b: str) -> bool:
    return a == b or a.startswith(b.rstrip(os.sep) + os.sep) or b.startswith(a.rstrip(os.sep) + os.sep)


def worker_label(task_id: str, attempt: int) -> str:
    return f"rexh:{task_id}:{attempt}"
