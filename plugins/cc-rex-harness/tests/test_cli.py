import contextlib
import io
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from support import SCRIPTS, Crash, EngineCase

from rexhlib import cli, inbox, model

REXH = str(SCRIPTS / "rexh")


class CliCase(EngineCase):
    def setUp(self):
        super().setUp()
        clean = {name: value for name, value in os.environ.items() if name not in cli.PASSED_ENVIRONMENT}
        patch = mock.patch.dict(os.environ, {**clean, "REXH_HOME": str(self.store.home)}, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def rexh(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch("sys.stdin", io.StringIO(stdin)):
            try:
                code = cli.main(list(argv), rex=self.rex, clock=self.clock)
            except SystemExit as stop:
                code = stop.code
        self.err = err.getvalue()
        return code, out.getvalue()

    def ok(self, *argv, **options):
        code, out = self.rexh(*argv, "--json", **options)
        self.assertEqual(code, 0, self.err)
        return json.loads(out)

    def add(self, *options, name="task", run=None):
        spec = () if "--spec-file" in options else ("--spec", "依頼")
        agent = () if "--agent" in options else ("--agent", "claude")
        return self.ok("task", "add", "--run", run or self.run_id, "--name", name, *spec, *agent, *options)["id"]

    def wait(self, *script):
        self.clock.script = iter(script)
        return self.ok("wait", "--run", self.run_id)

    def tell(self, task_id, kind, body="報告"):
        def act():
            self.tab(task_id).state = model.WORKING
            self.assertEqual(self.rexh(kind, "--task", task_id, "--attempt", "1", body)[0], 0)
            self.tab(task_id).state = model.QUIET

        return act


class Flow(CliCase):
    def test_question_answer_rejection_approval_and_completion(self):
        run = self.ok("run", "create", "--name", "検索", "--cwd", self.repo)["run"]
        self.run_id = run
        task_id = self.add()

        asked = self.wait(self.tell(task_id, "ask", "どちら?"))
        self.assertEqual([(n["task"], n["kind"], n["body"]) for n in asked["notices"]], [(task_id, "ask", "どちら?")])

        self.assertEqual(self.wait()["outcome"], "stalled")
        self.assertEqual(self.ok("answer", task_id, "左")["state"], model.RUNNING)
        self.assertEqual(self.rexh("answer", task_id, "右")[0], 3)

        finished = self.wait(*[lambda: None] * 8, self.tell(task_id, "done", "できた"))
        self.assertIn("左", self.tab(task_id).received[0])
        self.assertEqual([n["kind"] for n in finished["notices"]], ["approval"])

        self.ok("reject", task_id, "--file", "-", stdin="見出しがない\n理由の 2 行目")
        self.wait(*[lambda: None] * 3, self.tell(task_id, "done"))
        self.assertIn("見出しがない\n理由の 2 行目", self.tab(task_id).received[1])

        self.assertEqual(self.ok("approve", task_id)["state"], model.DONE)
        result = self.wait()
        self.assertEqual((result["outcome"], result["notices"]), ("all_done", []))
        self.assertEqual(self.rex.tabs, {})
        self.assertEqual(self.rexh("done", "--task", task_id, "--attempt", "1", "x")[0], 3)

    def test_human_output_names_the_task_the_question_and_the_next_command(self):
        task_id = self.add(name="検索")
        self.clock.script = iter([self.tell(task_id, "ask", "どちら?\n理由も")])
        code, out = self.rexh("wait", "--run", self.run_id)
        self.assertEqual(code, 0)
        for part in ("質問", "検索", "どちら?", "理由も", f"rexh answer {task_id}"):
            self.assertIn(part, out)
        for command in (["wait", "--run", self.run_id], ["status"], ["show", task_id], ["run", "list"]):
            code, out = self.rexh(*command)
            self.assertEqual(code, 0)
            self.assertIn(task_id if command[0] != "run" else self.run_id, out)

    def test_retry_carries_the_failure_the_note_and_the_unsent_answer(self):
        task_id = self.add()
        self.wait(self.tell(task_id, "ask", "どちら?"))
        self.ok("answer", task_id, "左にする")
        self.rex.tabs.clear()
        self.assertEqual([n["kind"] for n in self.wait()["notices"]], ["exited"])
        self.assertEqual(self.ok("retry", task_id, "--note", "急ぎ")["state"], model.WAITING)
        self.engine.tick()
        text = self.tab(task_id).command[-1]
        for part in ("左にする", "急ぎ", "試行 1", "--attempt 2"):
            self.assertIn(part, text)
        self.assertEqual(self.rexh("done", "--task", task_id, "--attempt", "1", "x")[0], 3)

    def test_wait_finishes_a_retry_or_cancel_whose_tab_could_not_be_closed(self):
        task_id = self.add()
        following = self.add(name="following")
        self.wait(self.tell(task_id, "fail"))
        for command, claimed in (("retry", model.WAITING), ("cancel", model.CANCELLED)):
            with self.subTest(command):
                self.rex.fail_at["close"] = cli.RexError("閉じられない")
                self.assertEqual(self.ok(command, task_id)["state"], claimed)
                self.assertIn("閉じられない", self.err)
                self.assertEqual(len(self.rex.tabs), 1)
                self.engine.tick()
                self.assertEqual(len(self.rex.tabs), 1)
        self.assertEqual((self.state(following), self.store.task(task_id)["attempt"]), (model.RUNNING, 2))

    def test_a_retry_interrupted_around_the_close_ends_with_one_new_worker(self):
        for attempt, moment in enumerate(("before close", "after close"), start=1):
            with self.subTest(moment):
                task_id = self.store.tasks(self.run_id)[0]["id"] if attempt > 1 else self.add()
                self.engine.tick()
                self.report(task_id, "fail")
                self.engine.tick()
                self.rex.crash_at = moment
                with self.assertRaises(Crash):
                    self.rexh("retry", task_id)
                self.engine = self.start_engine()
                self.drive(2)
                self.assertEqual((self.state(task_id), self.store.task(task_id)["attempt"]), (model.RUNNING, attempt + 1))
                self.assertEqual(len(self.rex.tabs), 1)

    def test_retry_leaves_a_worker_that_went_on_meanwhile(self):
        task_id = self.add()
        self.engine.tick()
        self.tab(task_id).state = model.BLOCKED
        self.engine.tick()
        original = cli.prompt.retry_note

        def resume_first(*args):
            self.work(task_id)
            return original(*args)

        with mock.patch.object(cli.prompt, "retry_note", resume_first):
            self.assertEqual(self.rexh("retry", task_id)[0], 3)
        self.assertEqual((self.state(task_id), len(self.rex.tabs)), (model.RUNNING, 1))

    def test_a_tab_closed_by_a_command_is_not_reported_as_vanished(self):
        task_id = self.add()
        self.engine.tick()
        self.work(task_id)
        close = self.rex.close

        def close_while_waiting(block_id):
            self.rex.close = close
            close(block_id)
            self.engine.tick()

        self.rex.close = close_while_waiting
        self.ok("cancel", task_id)
        self.assertEqual((self.state(task_id), self.notices()), (model.CANCELLED, []))

    def test_approval_is_refused_while_the_worker_is_active(self):
        task_id = self.add()
        self.wait(self.tell(task_id, "done"), *[lambda: None] * 8)
        for active in (model.WORKING, model.BLOCKED):
            self.tab(task_id).state = active
            self.assertEqual(self.rexh("approve", task_id)[0], 3)
            self.assertEqual(self.state(task_id), model.APPROVAL)
        self.tab(task_id).state = model.QUIET
        self.assertEqual(self.ok("approve", task_id)["state"], model.DONE)
        self.assertEqual(self.rex.tabs, {})

    def reported(self, task_id):
        return [(row["kind"], row["body"]) for row in self.store.reports(task_id)]

    def send(self, task_id, kind, body):
        self.assertEqual(self.rexh(kind, "--task", task_id, "--attempt", "1", body)[0], 0)

    def test_a_report_that_arrived_meanwhile_comes_before_the_decision(self):
        cases = {
            ("done", "fail"): (["approve"], ["reject", "直す"]),
            ("done", "ask"): (["approve"], ["reject", "直す"]),
            ("done", "done"): (["approve"], ["reject", "直す"]),
            ("fail", "done"): (["retry"],),
        }
        for (first, second), commands in cases.items():
            for command in commands:
                with self.subTest(first=first, second=second, command=command[0]):
                    task_id = self.add("--read-only")
                    self.wait(self.tell(task_id, first, "一つ目"))
                    self.send(task_id, second, "二つ目")
                    self.assertEqual(self.rexh(command[0], task_id, *command[1:])[0], 3)
                    self.assertIn("wait", self.err)
                    self.assertEqual(self.rexh(command[0], task_id, *command[1:])[0], 3)
                    self.assertEqual(self.reported(task_id), [(first, "一つ目"), (second, "二つ目")])
                    told = {"fail": model.FAILED, "ask": model.ASK, "done": model.APPROVAL}[second]
                    self.assertEqual([(n["kind"], n["body"]) for n in self.wait()["notices"]], [(told, "二つ目")])
                    self.ok("cancel", task_id)

    def test_a_decision_is_refused_for_a_request_that_appeared_after_the_one_main_read(self):
        read = inbox.read
        for command in (["approve"], ["reject", "直す"]):
            for told in (False, True):
                with self.subTest(command=command[0], told=told):
                    self.run_id = self.add_run()
                    self.engine = self.start_engine()
                    task_id = self.add("--read-only")
                    self.wait(self.tell(task_id, "done", "一つ目"))
                    self.send(task_id, "done", "二つ目")

                    def wait_meanwhile(*args, told=told):
                        with mock.patch.object(inbox, "read", read):
                            self.wait() if told else self.drive(8)
                        return read(*args)

                    with mock.patch.object(inbox, "read", wait_meanwhile):
                        self.assertEqual(self.rexh(command[0], task_id, *command[1:])[0], 3)
                    self.assertIn("wait", self.err)
                    self.assertEqual(self.state(task_id), model.APPROVAL)
                    self.assertEqual([n["body"] for n in self.wait()["notices"]], [] if told else ["二つ目"])
                    self.ok(command[0], task_id, *command[1:])

    def test_an_answer_goes_only_to_the_question_main_read(self):
        read = inbox.read
        for told in (False, True):
            with self.subTest(told=told):
                self.run_id = self.add_run()
                self.engine = self.start_engine()
                task_id = self.add("--read-only")
                self.wait(self.tell(task_id, "ask", "一つ目"))
                self.send(task_id, "ask", "二つ目")

                def wait_meanwhile(*args, told=told):
                    with mock.patch.object(inbox, "read", read):
                        self.wait() if told else self.drive(8)
                    return read(*args)

                with mock.patch.object(inbox, "read", wait_meanwhile):
                    self.assertEqual(self.rexh("answer", task_id, "はい")[0], 3)
                self.assertIn("wait", self.err)
                self.assertEqual([n["body"] for n in self.wait()["notices"]], [] if told else ["二つ目"])
                self.ok("answer", task_id, "はい")

    def test_text_read_from_stdin_belongs_to_the_request_shown_before_it(self):
        for command, kind in (("answer", "ask"), ("reject", "done")):
            with self.subTest(command):
                self.run_id = self.add_run()
                self.engine = self.start_engine()
                task_id = self.add("--read-only")
                self.wait(self.tell(task_id, kind, "一つ目"))
                state = self.state(task_id)

                def type_slowly(task_id=task_id, kind=kind):
                    self.tell(task_id, kind, "二つ目")()
                    self.assertEqual([n["body"] for n in self.wait()["notices"]], ["二つ目"])
                    return "一つ目への返事"

                with mock.patch.object(cli, "_read", lambda path, type_slowly=type_slowly: type_slowly()):
                    self.assertEqual(self.rexh(command, task_id, "--file", "-")[0], 3)
                self.assertEqual(self.state(task_id), state)
                self.assertEqual(len(self.store.inputs(task_id)), 0)

    def test_a_request_not_yet_delivered_cannot_be_decided(self):
        approval, failing = self.add("--read-only"), self.add("--read-only", "--verify", "make test")
        self.exit_codes = [1, 1, 1]
        self.drive()
        for _ in range(3):
            self.complete(failing)
        self.complete(approval)
        commands = (["approve", approval], ["reject", approval, "直す"], ["reject", failing, "直す"])
        before = [self.state(approval), self.state(failing)]
        self.assertEqual(before, [model.APPROVAL, (model.ATTENTION, model.VERIFY_FAILED)])
        for command in commands:
            with self.subTest(command):
                self.assertEqual(self.rexh(*command)[0], 3)
                self.assertIn("wait", self.err)
        self.assertEqual([self.state(approval), self.state(failing)], before)
        self.wait()
        self.ok("approve", approval)
        self.ok("reject", failing, "直す")

    def test_a_report_accepted_during_the_command_is_recorded_and_told(self):
        for command, before, state in (
            (["approve"], "done", model.DONE),
            (["retry"], "fail", model.WAITING),
            (["cancel"], "done", model.CANCELLED),
        ):
            with self.subTest(command[0]):
                task_id = self.add("--read-only")
                self.wait(self.tell(task_id, before))
                original = self.store.__class__._move

                def report_first(store, *args, original=original, task_id=task_id):
                    original(store, *args)
                    inbox.write(self.store.home, task_id, 1, "fail", "壊した")

                with mock.patch.object(self.store.__class__, "_move", report_first):
                    self.assertEqual(self.ok(*command, task_id)["state"], state)
                self.assertEqual(self.reported(task_id)[-1], ("fail", "壊した"))
                told = [(n["task"], n["kind"], n["body"]) for n in self.wait()["notices"]]
                self.assertEqual(told, [(task_id, model.REPORT_LATE, "壊した")])
                if state == model.WAITING:
                    self.ok("cancel", task_id)

    def test_cancel_records_what_the_worker_had_reported(self):
        task_id = self.add()
        self.engine.tick()
        self.send(task_id, "done", "できた")
        self.assertEqual(self.ok("cancel", task_id)["state"], model.CANCELLED)
        self.assertEqual(self.reported(task_id), [("done", "できた")])
        self.assertEqual([n["kind"] for n in self.wait()["notices"]], [model.REPORT_LATE])
        self.assertEqual(self.wait()["outcome"], "all_done")

    def test_cancel_closes_the_tab_and_strands_dependents(self):
        first = self.add(name="first")
        second = self.add("--after", first, name="second")
        self.engine.tick()
        self.assertEqual(self.ok("cancel", first)["state"], model.CANCELLED)
        self.assertEqual(self.rex.tabs, {})
        self.assertEqual([(n["task"], n["kind"]) for n in self.wait()["notices"]], [(second, "dependency_cancelled")])
        self.assertEqual(self.rexh("retry", second)[0], 3)
        self.assertEqual(self.rexh("cancel", first)[0], 3)
        self.ok("cancel", second)
        self.assertEqual(self.wait()["outcome"], "all_done")


class Waiting(CliCase):
    def test_a_notice_says_whether_to_restart_wait_first(self):
        asking = self.add("--read-only")
        outcome = self.wait(lambda: None, self.tell(asking, "ask"))
        self.assertEqual((outcome["outcome"], outcome["others_progress"]), ("notices", False))
        self.ok("answer", asking, "はい")
        self.add("--read-only", name="other")
        outcome = self.wait(lambda: None, self.tell(asking, "ask"))
        self.assertEqual((outcome["outcome"], outcome["others_progress"]), ("notices", True))

    def test_a_second_wait_is_refused(self):
        self.add()
        self.hold_wait_lock(self.run_id)
        self.assertEqual(self.rexh("wait", "--run", self.run_id)[0], 4)
        self.assertEqual(self.rex.launches, 0)

    def test_a_lock_that_is_only_being_checked_does_not_refuse_the_wait(self):
        lock = self.hold_wait_lock(self.run_id)
        self.assertEqual(self.wait(lock.close)["outcome"], "stalled")

    def test_a_folder_held_by_an_abandoned_run_is_named_with_the_way_out(self):
        other_run = self.ok("run", "create", "--name", "前の指揮", "--cwd", self.repo)["run"]
        holder = self.add(run=other_run, name="holder")
        self.start_engine(other_run).tick()
        self.add()
        self.limit_wait(120)
        code, out = self.rexh("wait", "--run", self.run_id)
        self.assertEqual(code, 0)
        for part in ("進められるタスクがない", holder, other_run, f"rexh wait --run {other_run}", f"rexh cancel {holder}"):
            self.assertIn(part, out)

        self.ok("cancel", holder)
        self.assertEqual(len(self.rex.tabs), 0)
        self.engine.tick()
        self.assertEqual(len(self.rex.tabs), 1)

    def test_a_tab_left_by_a_finished_task_of_another_run_is_named_too(self):
        other_run = self.ok("run", "create", "--name", "前の指揮", "--cwd", self.repo)["run"]
        holder = self.add(run=other_run, name="holder")
        self.start_engine(other_run).tick()
        self.rex.fail_at["close"] = cli.RexError("閉じられない")
        self.ok("cancel", holder)
        self.add()
        self.limit_wait(120)
        _, out = self.rexh("wait", "--run", self.run_id)
        self.assertIn(f"rexh wait --run {other_run}", out)
        self.assertNotIn(f"rexh cancel {holder}", out)

    def test_a_notice_that_could_not_be_printed_is_delivered_later(self):
        task_id = self.add()
        self.clock.script = iter([self.tell(task_id, "ask", "どちら?")])
        broken = mock.Mock(write=mock.Mock(side_effect=BrokenPipeError))
        with mock.patch("sys.stdout", broken), self.assertRaises(BrokenPipeError):
            cli.main(["wait", "--run", self.run_id], rex=self.rex, clock=self.clock)
        self.assertEqual([n["body"] for n in self.wait()["notices"]], ["どちら?"])
        self.assertEqual(self.wait()["notices"], [])

    def test_rex_outage_ends_the_wait_with_its_reason(self):
        self.add()
        self.rex.down = True
        code, out = self.rexh("wait", "--run", self.run_id)
        self.assertEqual(code, 1)
        self.assertIn("rex に接続できない", out)

    def test_a_run_moves_to_the_current_session_when_its_own_is_gone(self):
        self.add()
        self.rex.session = "session:new"
        self.wait(*[lambda: self.rex.tabs.clear()] * 3)
        self.assertEqual(self.store.run(self.run_id)["session_id"], "session:new")

    def test_an_empty_run_does_not_wait_forever(self):
        self.assertEqual(self.wait()["outcome"], "stalled")


class Registration(CliCase):
    def test_invalid_registrations_are_refused(self):
        cancelled = self.add(name="cancelled")
        self.ok("cancel", cancelled)
        base = ["task", "add", "--run", self.run_id, "--name", "n", "--spec", "s", "--agent", "claude"]
        cases = [
            (2, ["task", "add", "--run", "r0", "--name", "n", "--spec", "s", "--agent", "claude"]),
            (2, ["task", "add", "--run", self.run_id, "--name", "n", "--spec", " ", "--agent", "claude"]),
            (2, ["task", "add", "--run", self.run_id, "--name", "n", "--spec", "s", "--agent", "gemini"]),
            (2, [*base, "--style", "missing"]),
            (2, [*base, "--after", "t0"]),
            (3, [*base, "--after", cancelled]),
            (2, [*base, "--workspace", str(self.root / "gone")]),
            (2, [*base, "--base", "main"]),
            (2, [*base, "--prepare", "make"]),
            (2, [*base, "--worktree", "x", "--workspace", self.repo]),
            (2, [*base, "--worktree", "not-a-repository"]),
            (2, [*base, "--verify-timeout", "0"]),
            (2, [*base, "--spec-file", str(self.root / "gone")]),
        ]
        for expected, argv in cases:
            with self.subTest(argv[-2:]):
                self.assertEqual(self.rexh(*argv)[0], expected)
        self.assertEqual(len(self.store.tasks(self.run_id)), 1)

    def test_empty_options_are_refused(self):
        base = ["task", "add", "--run", self.run_id, "--name", "n", "--spec", "s", "--agent", "claude"]
        for option in ("--worktree", "--workspace", "--base", "--prepare", "--verify", "--model", "--style", "--after"):
            branch = ["--worktree", "x"] if option in ("--base", "--prepare") else []
            for value in ("", " "):
                with self.subTest(option=option, value=value):
                    self.assertEqual(self.rexh(*base, *branch, option, value)[0], 2)
                    self.assertIn(f"{option}: 空の値は指定できません", self.err)
        self.assertEqual(self.store.tasks(self.run_id), [])

    def test_default_style_is_used_and_can_be_turned_off(self):
        (self.store.home / "styles").mkdir()
        (self.store.home / "styles" / "tdd.md").write_text("テストを先に書く")
        (self.store.home / "config.json").write_text('{"default_style": "tdd"}')
        styled, plain = self.add("--read-only"), self.add("--read-only", "--style", "none")
        self.engine.tick()
        self.assertIn("テストを先に書く", self.tab(styled).command[-1])
        self.assertNotIn("テストを先に書く", self.tab(plain).command[-1])

    def test_only_configured_account_folders_reach_the_worker(self):
        plain = self.ok("run", "create", "--name", "a", "--cwd", self.repo)["run"]
        with mock.patch.dict(os.environ, {"CODEX_HOME": "/c", "CLAUDE_CONFIG_DIR": ""}):
            configured = self.ok("run", "create", "--name", "b", "--cwd", self.repo)["run"]
        for run, expected in ((plain, {}), (configured, {"CODEX_HOME": "/c"})):
            task_id = self.add("--read-only", run=run)
            self.start_engine(run).tick()
            self.assertEqual(self.tab(task_id).env, {**expected, "REXH_HOME": str(self.store.home)})

    def test_a_run_needs_a_rex_tab_and_an_existing_folder(self):
        self.assertEqual(self.rexh("run", "create", "--name", "a", "--cwd", str(self.root / "gone"))[0], 2)
        self.rex.session = None
        self.assertEqual(self.rexh("run", "create", "--name", "a", "--cwd", self.repo)[0], 2)

    @unittest.skipUnless(sys.platform == "darwin", "大文字と小文字を区別しないファイルシステムだけ")
    def test_another_spelling_of_the_folder_is_the_same_folder(self):
        spelled = self.repo[: -len("repo")] + "REPO"
        if not os.path.isdir(spelled):
            self.skipTest("大文字と小文字を区別するファイルシステム")
        self.assertEqual(self.ok("run", "create", "--name", "a", "--cwd", spelled)["cwd"], self.repo)

    def test_agent_commands(self):
        claude = self.add("--read-only", "--model", "opus")
        codex = self.add("--read-only", "--agent", "codex")
        with mock.patch.dict(os.environ, {"REXH_AGENT_CMD_CODEX": "/fake/codex"}):
            self.engine.tick()
        command = self.tab(claude).command
        self.assertEqual(command[:4], ["claude", "--permission-mode", "auto", "--session-id"])
        self.assertRegex(command[4], re.compile("^[0-9a-f-]{36}$"))
        self.assertEqual(command[5:7], ["--model", "opus"])
        self.assertEqual(self.tab(codex).command[:2], ["/fake/codex", "--approve-for-me"])


class WorkerCommands(CliCase):
    def test_exit_codes(self):
        task_id = self.add()
        self.engine.tick()
        attempt = ["--task", task_id, "--attempt", "1"]
        cases = [
            (0, ["done", *attempt, "できた"]),
            (3, ["done", "--task", task_id, "--attempt", "2", "x"]),
            (2, ["done", "--task", f"../{task_id}", "--attempt", "1", "x"]),
            (2, ["done", *attempt, " "]),
            (2, ["done", *attempt]),
            (2, ["done", *attempt, "x", "--file", "-"]),
            (2, ["done", *attempt, "x" * (inbox.MAX_BYTES + 1)]),
            (2, ["done", *attempt, "--file", str(self.root / "gone")]),
            (0, ["done", *attempt, "壊れた\udcff文字"]),
        ]
        for expected, argv in cases:
            with self.subTest(argv[:6]):
                self.assertEqual(self.rexh(*argv)[0], expected)
        self.assertEqual(len(list(self.inbox(task_id).iterdir())), 2)

    def test_reporting_never_opens_the_ledger(self):
        home = self.root / "worker-view"
        (home / "inbox").mkdir(parents=True)
        inbox.create(home, "t1", 1)
        environment = {**os.environ, "REXH_HOME": str(home)}
        for kind in ("done", "ask", "fail"):
            subprocess.run(
                [sys.executable, REXH, kind, "--task", "t1", "--attempt", "1", "--file", "-"],
                input="本文".encode(),
                env=environment,
                check=True,
                stdout=subprocess.DEVNULL,
            )
        self.assertEqual([path.name for path in home.iterdir()], ["inbox"])
        self.assertEqual([entry.kind for entry in inbox.read(home, "t1", 1)], ["done", "ask", "fail"])


    @unittest.skipUnless(os.path.exists("/usr/bin/sandbox-exec"), "macOS の sandbox-exec が要る")
    def test_a_sandboxed_worker_can_report_but_not_change_the_ledger(self):
        task_id = self.add("--verify", "make test", "--agent", "codex")
        self.engine.tick()
        folder = self.inbox(task_id)
        rules = f'(version 1)(allow default)(deny file-write*)(allow file-write* (subpath "{folder}") (subpath "/dev"))'
        sandboxed = ["/usr/bin/sandbox-exec", "-p", rules, sys.executable]
        change = "import sqlite3, sys; sqlite3.connect(sys.argv[1]).execute(\"UPDATE tasks SET verify = 'evil'\")"
        attack = subprocess.run([*sandboxed, "-c", change, str(self.store.home / "ledger.db")], capture_output=True)
        self.assertNotEqual(attack.returncode, 0)
        self.assertEqual(self.store.task(task_id)["verify"], "make test")
        report = [REXH, "done", "--task", task_id, "--attempt", "1", "できた"]
        subprocess.run([*sandboxed, *report], check=True, stdout=subprocess.DEVNULL)
        self.engine.tick()
        self.assertEqual([row["body"] for row in self.store.reports(task_id)], ["できた"])


class Prepare(CliCase):
    def prepared(self, command):
        task_id = self.add()
        self.engine.tick()
        agent = [sys.executable, "-c", "open('agent', 'w').write('起動した')"]
        argv = [sys.executable, REXH, "__prepare", "--task", task_id, "--attempt", "1", "--run", command, "--", *agent]
        result = subprocess.run(argv, cwd=self.repo, capture_output=True)
        self.engine.tick()
        return task_id, result.returncode, (Path(self.repo) / "agent").exists()

    def test_the_agent_starts_after_the_command_succeeds(self):
        task_id, code, started = self.prepared("echo ok > prepared")
        self.assertEqual((code, started, (Path(self.repo) / "prepared").exists()), (0, True, True))
        self.assertEqual(self.state(task_id), model.RUNNING)
        self.assertEqual(self.store.reports(task_id), [])

    def test_the_agent_does_not_start_after_a_failure(self):
        task_id, code, started = self.prepared("exit 7")
        self.assertEqual((code, started), (1, False))
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.FAILED))
        self.assertIn("終了コード 7", self.store.task(task_id)["detail"])


if __name__ == "__main__":
    unittest.main()
