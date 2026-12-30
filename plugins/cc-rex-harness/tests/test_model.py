import unittest

import support  # noqa: F401
from rexhlib import model
from rexhlib.model import Situation, decide


class Transitions(unittest.TestCase):
    def test_every_target_is_a_known_state(self):
        for targets in model.TRANSITIONS.values():
            self.assertLessEqual(targets, set(model.TRANSITIONS))

    def test_a_move_missing_from_the_table_raises(self):
        for source, target in (
            (model.WAITING, model.RUNNING),
            (model.LAUNCHING, model.CANCELLED),
            (model.RUNNING, model.DONE),
            (model.DONE, model.RUNNING),
            (model.CANCELLED, model.WAITING),
        ):
            with self.subTest(source=source, target=target), self.assertRaises(model.InvalidTransition):
                model.check_transition(source, target)

    def test_unfinished_states_except_launching_can_be_cancelled(self):
        cancellable = {state for state, targets in model.TRANSITIONS.items() if model.CANCELLED in targets}
        self.assertEqual(cancellable, set(model.TRANSITIONS) - model.FINAL - {model.LAUNCHING})


class Classify(unittest.TestCase):
    def test_blocked_and_working_outrank_resting_records(self):
        cases = [
            ([], "quiet"),
            ([{"state": "done"}], "quiet"),
            ([{"state": "idle"}], "quiet"),
            ([{"state": "error"}], "quiet"),
            ([{"state": "done"}, {"state": "working"}], "working"),
            ([{"state": "working"}, {"state": "idle"}], "working"),
            ([{"state": "working"}, {"state": "blocked"}, {"state": "done"}], "blocked"),
        ]
        for records, expected in cases:
            with self.subTest(records=records):
                self.assertEqual(model.classify(records).state, expected)

    def test_keeps_the_message_of_the_winning_record(self):
        records = [{"state": "working", "msg": "作業"}, {"state": "blocked", "msg": "許可?"}]
        self.assertEqual(model.classify(records).message, "許可?")


    def test_a_prompt_without_a_message_shows_its_id(self):
        blocked = {"state": "blocked", "id": "startup/trust"}
        self.assertEqual(model.classify([blocked]).message, "startup/trust")
        self.assertEqual(model.classify([{**blocked, "msg": "許可?"}]).message, "許可?")
        self.assertEqual(model.classify([{"state": "done", "id": "turn"}]).message, "")

    def test_a_prompt_is_the_same_only_while_its_record_is(self):
        record = {"state": "blocked", "id": "a", "msg": "許可?", "updated_at": "2026-12-30T15:19:35.309178+09:00"}
        prompt = model.classify([record]).prompt
        self.assertEqual(model.classify([{**record, "owner": {"pid": 1}}]).prompt, prompt)
        for change in ({"id": "b"}, {"msg": "別の許可?"}, {"updated_at": "2026-12-30T15:19:36.309178+09:00"}):
            with self.subTest(change):
                self.assertNotEqual(model.classify([{**record, **change}]).prompt, prompt)
        self.assertIsNone(model.classify([{**record, "state": "working"}]).prompt)

    def test_the_newest_of_several_prompts_is_the_one_on_screen(self):
        old = {"state": "blocked", "id": "z", "updated_at": "2026-12-30T15:19:35.309178+09:00"}
        new = {"state": "blocked", "id": "a", "updated_at": "2026-12-30T15:19:35.4+09:00"}
        for records in ([old, new], [new, old]):
            self.assertEqual(model.classify(records).message, "a")


class Decide(unittest.TestCase):
    def test_running(self):
        running, starting, ended = model.RUNNING, model.STARTING, model.ENDED
        cases = [
            ("seen working", dict(turn=starting, observed="working"), ("stay", running, None)),
            ("quiet but not settled", dict(turn=running, observed="quiet"), ("stay", running, None)),
            ("ended without report", dict(turn=running, observed="quiet", settled=True), ("raise", ended, "no_report")),
            ("ended with done", dict(turn=running, observed="quiet", settled=True, report="done"), ("finish", ended, None)),
            ("done while working", dict(turn=running, observed="working", report="done"), ("stay", running, None)),
            ("short turn", dict(turn=starting, observed="quiet", settled=True, report="done"), ("finish", ended, None)),
            ("stale quiet after input", dict(turn=starting, observed="quiet", settled=True), ("stay", starting, None)),
            ("start deadline", dict(turn=starting, observed="quiet", overdue=True), ("raise", starting, "not_started")),
            ("work beats deadline", dict(turn=starting, observed="working", overdue=True), ("stay", running, None)),
            ("question in an unseen turn", dict(turn=starting, observed="quiet", report="ask"), ("take_question", running, None)),
            ("blocked", dict(turn=running, observed="blocked"), ("raise", running, "blocked")),
            ("question beats blocked", dict(turn=running, observed="blocked", report="ask"), ("take_question", running, None)),
            ("failure", dict(turn=running, observed="working", report="fail"), ("raise", running, "failed")),
            ("gone", dict(turn=running, observed="gone"), ("raise", ended, "exited")),
            ("gone after done", dict(turn=running, observed="gone", report="done"), ("finish", ended, None)),
            ("input ready", dict(turn=ended, observed="quiet", queued_input=True), ("send", ended, None)),
            ("input held", dict(turn=ended, observed="working", queued_input=True), ("stay", running, None)),
            ("input to gone worker", dict(turn=ended, observed="gone", queued_input=True), ("raise", ended, "exited")),
            ("gone before the input", dict(turn=running, observed="gone", report="done", queued_input=True), ("raise", ended, "exited")),
            ("turn never ends", dict(turn=running, observed="working", report="done", overdue=True), ("raise", running, "turn_open")),
        ]
        for name, facts, expected in cases:
            with self.subTest(name):
                self.assertEqual(tuple(decide(Situation(state=model.RUNNING, **facts))), expected)

    def test_asking(self):
        running, ended = model.RUNNING, model.ENDED
        cases = [
            ("waits", dict(turn=running, observed="quiet", settled=True), ("stay", ended, None)),
            ("same turn goes on", dict(turn=running, observed="working"), ("stay", running, None)),
            ("answered in the tab", dict(turn=ended, observed="working"), ("resume", running, None)),
            ("works on and on", dict(turn=running, observed="working", settled=True), ("resume", running, None)),
            ("works on with an answer left", dict(turn=running, observed="working", settled=True, queued_input=True), ("stay", running, None)),
            ("gone", dict(turn=ended, observed="gone"), ("raise", ended, "exited")),
        ]
        for name, facts, expected in cases:
            with self.subTest(name):
                self.assertEqual(tuple(decide(Situation(state=model.ASKING, **facts))), expected)

    def test_attention(self):
        running, starting, ended = model.RUNNING, model.STARTING, model.ENDED
        cases = [
            ("blocked", "blocked", dict(turn=running, observed="blocked"), ("stay", running, None)),
            ("blocked", "done but still blocked", dict(turn=running, observed="blocked", report="done"), ("stay", running, None)),
            ("blocked", "done and quiet", dict(turn=running, observed="quiet", settled=True, report="done"), ("resume", ended, None)),
            ("blocked", "done and gone", dict(turn=running, observed="gone", report="done"), ("resume", ended, None)),
            ("blocked", "worked again", dict(turn=running, observed="working"), ("resume", running, None)),
            ("blocked", "another prompt", dict(turn=starting, observed="blocked", new_prompt=True), ("raise", starting, "blocked")),
            ("not_started", "late prompt", dict(turn=starting, observed="blocked", new_prompt=True), ("raise", starting, "blocked")),
            ("blocked", "trust confirmed", dict(turn=starting, observed="quiet", settled=True), ("resume", starting, None)),
            ("not_started", "late start", dict(turn=starting, observed="working"), ("resume", running, None)),
            ("not_started", "still nothing", dict(turn=starting, observed="quiet", settled=True), ("stay", starting, None)),
            ("no_report", "still quiet", dict(turn=ended, observed="quiet", settled=True), ("stay", ended, None)),
            ("no_report", "tab closed", dict(turn=ended, observed="gone"), ("raise", ended, "exited")),
            ("turn_open", "still working", dict(turn=running, observed="working", report="done"), ("stay", running, None)),
            ("turn_open", "turn over", dict(turn=running, observed="quiet", settled=True, report="done"), ("resume", ended, None)),
            ("failed", "worked again", dict(turn=ended, observed="working"), ("stay", ended, None)),
        ]
        for reason, name, facts, expected in cases:
            with self.subTest(reason=reason, name=name):
                self.assertEqual(tuple(decide(Situation(state=model.ATTENTION, reason=reason, **facts))), expected)


class Reopens(unittest.TestCase):
    def test_a_newer_report_reopens_everything_but_a_known_done(self):
        for state, reason, reports in (
            (model.RUNNING, None, set()),
            (model.ASKING, None, {"done", "ask", "fail"}),
            (model.VERIFYING, None, {"done", "ask", "fail"}),
            (model.APPROVAL, None, {"done", "ask", "fail"}),
            (model.ATTENTION, model.FAILED, {"done", "ask", "fail"}),
            (model.ATTENTION, model.NO_REPORT, {"done", "ask", "fail"}),
            (model.ATTENTION, model.BLOCKED, {"ask", "fail"}),
            (model.ATTENTION, model.TURN_OPEN, {"ask", "fail"}),
        ):
            with self.subTest(state=state, reason=reason):
                reopening = {report for report in ("done", "ask", "fail") if model.reopens(report, state, reason)}
                self.assertEqual(reopening, reports)


class FoldersOverlap(unittest.TestCase):
    def test_same_or_nested_folders_overlap(self):
        for a, b, expected in (
            ("/w/repo", "/w/repo", True),
            ("/w/repo", "/w/repo/sub", True),
            ("/w/repo/sub", "/w/repo", True),
            ("/", "/w", True),
            ("/w/repo", "/w/repo.rexh/x", False),
            ("/w/repo", "/w/other", False),
        ):
            with self.subTest(a=a, b=b):
                self.assertEqual(model.folders_overlap(a, b), expected)


if __name__ == "__main__":
    unittest.main()
