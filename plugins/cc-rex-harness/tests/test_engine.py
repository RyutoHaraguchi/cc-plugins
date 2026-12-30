import unittest
from unittest import mock

from support import Crash, EngineCase

from rexhlib import engine as engine_module
from rexhlib import inbox, model
from rexhlib.engine import close_worker
from rexhlib.rexio import RexError, RexNotFound


class HappyPath(EngineCase):
    def test_runs_verifies_closes_the_tab_and_starts_the_dependent(self):
        first = self.add_task("first", verify="make test")
        second = self.add_task("second", after=[first], verify="make test")
        self.drive()
        self.assertEqual((self.state(first), self.state(second)), (model.RUNNING, model.WAITING))
        self.complete(first)
        self.assertEqual((self.state(first), self.state(second)), (model.DONE, model.RUNNING))
        self.assertIsNone(self.tab(first))
        self.complete(second)
        self.assertEqual(self.engine.wait().kind, engine_module.ALL_DONE)
        self.assertEqual(self.rex.tabs, {})
        self.assertEqual(self.notices(), [])

    def test_verification_starts_only_after_the_turn_ends(self):
        task_id = self.add_task(verify="make test")
        self.drive()
        self.work(task_id)
        self.report(task_id)
        self.drive(30)
        self.assertEqual((self.state(task_id), self.verified), (model.RUNNING, []))
        self.rest(task_id, 3)
        self.assertEqual(self.verified, [])
        self.drive(5)
        self.assertEqual(self.state(task_id), model.DONE)

    def test_a_pause_shorter_than_three_seconds_is_not_the_end(self):
        task_id = self.add_task(verify="make test")
        self.drive()
        self.work(task_id)
        self.report(task_id)
        for _ in range(4):
            self.rest(task_id, 2)
            self.work(task_id)
        self.assertEqual((self.state(task_id), self.verified), (model.RUNNING, []))

    def test_without_a_verify_command_the_main_approves(self):
        task_id = self.add_task()
        self.drive()
        self.complete(task_id)
        self.assertEqual(self.deliver(), [(task_id, model.APPROVAL)])
        self.assertIsNotNone(self.tab(task_id))
        self.approve(task_id)
        self.drive()
        self.assertIsNone(self.tab(task_id))

    def test_rejected_work_goes_back_to_the_same_worker(self):
        task_id = self.add_task()
        self.drive()
        self.complete(task_id)
        self.reject(task_id, "見出しがない")
        self.drive()
        self.assertEqual(self.tab(task_id).received, ["見出しがない"])
        self.complete(task_id)
        self.assertEqual((self.state(task_id), self.rex.launches), (model.APPROVAL, 1))


class Turns(EngineCase):
    def start(self, **options):
        task_id = self.add_task(verify="make test", **options)
        self.drive()
        return task_id

    def test_a_short_turn_whose_work_was_never_seen(self):
        task_id = self.start()
        self.report(task_id)
        self.drive(8)
        self.assertEqual(self.state(task_id), model.DONE)

    def test_a_short_turn_after_an_answer(self):
        task_id = self.start()
        self.work(task_id)
        self.report(task_id, "ask", "どちら?")
        self.rest(task_id)
        self.answer(task_id, "左")
        self.drive(10)
        self.assertEqual(self.tab(task_id).received, ["左"])
        self.assertEqual(self.state(task_id), model.RUNNING)
        self.report(task_id)
        self.drive(8)
        self.assertEqual(self.state(task_id), model.DONE)

    def test_a_question_from_an_unseen_turn_still_gets_its_answer(self):
        task_id = self.start()
        self.report(task_id, "ask", "どちら?")
        self.drive(2)
        self.assertEqual(self.state(task_id), model.ASKING)
        self.answer(task_id, "左")
        self.drive(5)
        self.assertEqual(self.tab(task_id).received, ["左"])

    def test_no_sign_of_work_for_a_minute(self):
        task_id = self.start()
        self.drive(58)
        self.assertEqual(self.state(task_id), model.RUNNING)
        self.drive(3)
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.NOT_STARTED))
        self.work(task_id)
        self.assertEqual(self.state(task_id), model.RUNNING)
        self.report(task_id)
        self.rest(task_id)
        self.assertEqual(self.state(task_id), model.DONE)

    def test_a_report_at_the_last_moment_beats_the_start_deadline(self):
        task_id = self.start()
        self.drive(58)
        self.report(task_id)
        self.drive(8)
        self.assertEqual((self.state(task_id), self.notices()), (model.DONE, []))

    def test_ending_without_a_report_then_reporting_late(self):
        task_id = self.start()
        self.work(task_id)
        self.rest(task_id)
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.NO_REPORT))
        self.report(task_id)
        self.drive(8)
        self.assertEqual(self.state(task_id), model.DONE)

    def test_a_vanished_worker_needs_attention(self):
        task_id = self.start()
        self.work(task_id)
        self.tab(task_id).alive = False
        self.drive()
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.EXITED))
        self.assertEqual(self.notices(), [(task_id, model.EXITED)])

    def test_a_report_made_before_vanishing_wins(self):
        task_id = self.start()
        self.work(task_id)
        self.report(task_id)
        self.rex.tabs.clear()
        self.drive(3)
        self.assertEqual(self.state(task_id), model.DONE)

    def test_a_reported_failure_reaches_the_main_with_its_body(self):
        task_id = self.start()
        self.report(task_id, "fail", "DB がない")
        self.drive()
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.FAILED))
        self.assertEqual(self.store.undelivered_notices(self.run_id)[0]["body"], "DB がない")

    def test_done_reported_but_the_turn_never_ends(self):
        task_id = self.start()
        self.work(task_id)
        self.report(task_id)
        self.drive(598)
        self.assertEqual(self.state(task_id), model.RUNNING)
        self.drive(60)
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.TURN_OPEN))
        self.assertEqual(self.deliver(), [(task_id, model.TURN_OPEN)])
        self.rest(task_id)
        self.assertEqual(self.state(task_id), model.DONE)
        self.assertEqual(self.notices(), [])


class Blocked(EngineCase):
    def test_blocked_then_resumed_is_announced_once_per_block(self):
        task_id = self.add_task(verify="make test")
        self.drive()
        self.work(task_id)
        self.tab(task_id).state, self.tab(task_id).message = model.BLOCKED, "rm を許可?"
        self.drive(20)
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.BLOCKED))
        self.assertIn("rm を許可?", self.store.undelivered_notices(self.run_id)[0]["body"])
        self.assertEqual(self.deliver(), [(task_id, model.BLOCKED)])
        self.work(task_id)
        self.assertEqual((self.state(task_id), self.notices()), (model.RUNNING, []))
        self.tab(task_id).state = model.BLOCKED
        self.drive(2)
        self.assertEqual(self.notices(), [(task_id, model.BLOCKED)])

    def told(self):
        outcome = self.engine.wait()
        self.store.mark_delivered([notice["id"] for notice in outcome.notices])
        return outcome.kind, [notice["body"] for notice in outcome.notices]

    def prompted(self, message):
        task_id = self.add_task(verify="make test")
        self.drive()
        self.prompt(task_id, message)
        return task_id

    def test_a_second_prompt_is_told_even_if_a_report_arrived_with_it(self):
        task_id = self.prompted("rm を許可?")
        self.told()
        self.report(task_id)
        self.prompt(task_id, "mv を許可?")
        self.engine = self.start_engine()
        outcome = self.engine.wait()
        self.assertEqual([(row["kind"], row["body"]) for row in outcome.notices], [(model.BLOCKED, "確認の内容: mv を許可?")])

    def test_a_second_prompt_is_told_even_if_no_work_was_seen_between_them(self):
        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                task_id = self.prompted("rm を許可?")
                self.assertEqual(self.told(), (engine_module.NOTICES, ["確認の内容: rm を許可?"]))
                if restarted:
                    self.engine = self.start_engine()
                self.prompt(task_id, "mv を許可?")
                self.assertEqual(self.told(), (engine_module.NOTICES, ["確認の内容: mv を許可?"]))
                self.assertEqual(self.store.task(task_id)["detail"], "確認の内容: mv を許可?")
                self.complete(task_id)

    def test_two_prompts_with_the_same_words_are_told_separately(self):
        task_id = self.prompted("rm を許可?")
        self.told()
        self.prompt(task_id, "rm を許可?")
        self.assertEqual(self.told(), (engine_module.NOTICES, ["確認の内容: rm を許可?"]))

    def test_the_same_prompt_is_told_once_across_waits(self):
        self.prompted("rm を許可?")
        self.told()
        for _ in range(3):
            self.engine = self.start_engine()
            self.assertEqual(self.told(), (engine_module.STALLED, []))

    def test_the_same_prompt_is_not_told_again_after_a_question_is_answered(self):
        task_id = self.prompted("rm を許可?")
        self.told()
        self.report(task_id, "ask", "どちら?")
        self.assertEqual(self.told(), (engine_module.NOTICES, ["どちら?"]))
        self.answer(task_id, "左")
        self.assertEqual(self.told(), (engine_module.STALLED, []))
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.BLOCKED))
        self.rest(task_id)
        self.assertEqual(self.tab(task_id).received, ["左"])

    def test_a_prompt_that_appears_after_another_problem_is_told(self):
        task_id = self.add_task()
        self.drive(65)
        self.assertEqual(self.deliver(), [(task_id, model.NOT_STARTED)])
        self.prompt(task_id, "フォルダを信頼?")
        self.assertEqual(self.told(), (engine_module.NOTICES, ["確認の内容: フォルダを信頼?"]))
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.BLOCKED))

    def test_an_untold_notice_is_dropped_once_its_prompt_is_gone(self):
        task_id = self.prompted("rm を許可?")
        self.engine.tick()
        self.report(task_id)
        self.tab(task_id).state = model.QUIET
        self.engine = self.start_engine()
        self.assertEqual(self.told(), (engine_module.ALL_DONE, []))

    def test_an_untold_notice_gives_way_to_the_prompt_now_on_screen(self):
        task_id = self.prompted("rm を許可?")
        self.engine.tick()
        self.prompt(task_id, "mv を許可?")
        self.engine = self.start_engine()
        self.assertEqual(self.told(), (engine_module.NOTICES, ["確認の内容: mv を許可?"]))
        self.assertEqual(self.told(), (engine_module.STALLED, []))

    def test_an_untold_notice_whose_prompt_is_still_there_is_told_by_the_next_wait(self):
        self.prompted("rm を許可?")
        self.engine.tick()
        self.engine = self.start_engine()
        self.assertEqual(self.told(), (engine_module.NOTICES, ["確認の内容: rm を許可?"]))

    def test_a_failure_reported_during_a_known_prompt_is_told(self):
        task_id = self.prompted("rm を許可?")
        self.told()
        self.report(task_id, "fail", "DB がない")
        self.assertEqual(self.told(), (engine_module.NOTICES, ["DB がない"]))

    def test_blocked_after_reporting_done_is_announced_once(self):
        task_id = self.add_task(verify="make test")
        self.drive()
        self.work(task_id)
        self.report(task_id)
        self.tab(task_id).state = model.BLOCKED
        self.drive(20)
        self.assertEqual(self.deliver(), [(task_id, model.BLOCKED)])
        self.drive(700)
        self.assertEqual((self.state(task_id), self.notices()), ((model.ATTENTION, model.BLOCKED), []))
        self.work(task_id)
        self.drive(20)
        self.assertEqual((self.state(task_id), self.notices()), (model.RUNNING, []))
        self.rest(task_id)
        self.assertEqual((self.state(task_id), self.notices()), (model.DONE, []))

    def test_after_the_trust_prompt_the_start_deadline_begins_again(self):
        task_id = self.add_task()
        self.drive()
        self.tab(task_id).state = model.BLOCKED
        self.drive(300)
        self.deliver()
        self.rest(task_id, 30)
        self.assertEqual((self.state(task_id), self.notices()), (model.RUNNING, []))
        self.work(task_id)
        self.assertEqual(self.state(task_id), model.RUNNING)

    def test_other_tasks_go_on(self):
        stuck = self.add_task("stuck", edits=False)
        other = self.add_task("other", edits=False, verify="make test")
        self.drive()
        self.tab(stuck).state = model.BLOCKED
        self.complete(other)
        self.assertEqual(self.state(other), model.DONE)


class Questions(EngineCase):
    def ask(self):
        task_id = self.add_task(verify="make test")
        self.drive()
        self.work(task_id)
        self.report(task_id, "ask", "どちら?")
        self.drive()
        return task_id

    def test_question_is_raised_at_once_but_the_answer_waits_for_the_turn(self):
        task_id = self.ask()
        self.assertEqual(self.state(task_id), model.ASKING)
        self.assertEqual(self.notices(), [(task_id, model.ASK)])
        self.answer(task_id, "左")
        self.drive(10)
        self.assertEqual(self.tab(task_id).received, [])
        self.rest(task_id)
        self.assertEqual(self.tab(task_id).received, ["左"])
        self.drive(10)
        self.assertEqual(self.tab(task_id).received, ["左"])

    def test_terminal_escapes_are_removed_from_input(self):
        task_id = self.ask()
        self.rest(task_id)
        self.answer(task_id, "\x1b[31m赤\x1b[0m\r\n次\x03\n\tx")
        self.drive()
        self.assertEqual(self.tab(task_id).received, ["赤\n次\n    x"])

    def test_answered_by_the_user_in_the_tab(self):
        task_id = self.ask()
        self.rest(task_id)
        self.work(task_id)
        self.assertEqual(self.state(task_id), model.RUNNING)

    def test_answered_in_the_tab_before_the_end_of_the_turn_was_seen(self):
        task_id = self.ask()
        self.deliver()
        self.drive(25)
        self.assertEqual((self.state(task_id), self.engine.outcome()), (model.ASKING, None))
        self.drive(10)
        self.assertEqual((self.state(task_id), self.notices()), (model.RUNNING, []))
        self.report(task_id)
        self.rest(task_id)
        self.assertEqual(self.state(task_id), model.DONE)

    def test_work_goes_on_while_another_answer_is_still_to_be_sent(self):
        task_id = self.ask()
        self.answer(task_id, "左")
        self.report(task_id, "ask", "もう一つ")
        self.drive(60)
        self.assertEqual(self.state(task_id), model.ASKING)

    def test_a_worker_that_just_asked_does_not_count_as_other_progress(self):
        self.ask()
        self.assertFalse(self.engine.wait().others_progress)

    def test_second_question_in_the_same_turn_is_raised_too(self):
        task_id = self.ask()
        self.report(task_id, "ask", "もう一つ")
        self.drive(3)
        self.assertEqual(self.state(task_id), model.ASKING)
        self.assertEqual([row["body"] for row in self.store.undelivered_notices(self.run_id)], ["どちら?", "もう一つ"])

    def test_report_from_before_an_answer_does_not_end_the_next_turn(self):
        task_id = self.ask()
        self.answer(task_id, "左")
        self.report(task_id)
        self.rest(task_id)
        self.assertEqual(self.tab(task_id).received, ["左"])
        self.drive(20)
        self.assertEqual((self.state(task_id), self.verified), (model.RUNNING, []))

    def test_a_worker_that_left_before_the_answer_is_not_taken_as_finished(self):
        task_id = self.ask()
        self.deliver()
        self.answer(task_id, "左")
        self.report(task_id)
        self.tab(task_id).alive = False
        self.drive(20)
        self.assertEqual((self.state(task_id), self.verified), ((model.ATTENTION, model.EXITED), []))
        self.assertEqual(self.notices(), [(task_id, model.EXITED)])

    def test_worker_that_vanishes_while_asking(self):
        task_id = self.ask()
        self.rest(task_id)
        self.rex.tabs.clear()
        self.drive()
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.EXITED))


class Verification(EngineCase):
    def test_two_send_backs_then_attention(self):
        task_id = self.add_task(verify="make test")
        self.exit_codes = [1, 1, 1]
        self.drive()
        for sent in (1, 2):
            self.complete(task_id)
            self.assertEqual(self.state(task_id), model.RUNNING)
            self.assertEqual(len(self.tab(task_id).received), sent)
            self.assertIn("終了コード 1", self.tab(task_id).received[-1])
            self.assertEqual(self.notices(), [])
        self.complete(task_id)
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.VERIFY_FAILED))
        self.assertEqual(self.notices(), [(task_id, model.VERIFY_FAILED)])
        self.assertEqual((len(self.tab(task_id).received), len(self.verified)), (2, 3))

    def test_reject_after_the_limit_allows_two_more_send_backs(self):
        task_id = self.add_task(verify="make test")
        self.exit_codes = [1] * 6
        self.drive()
        for _ in range(3):
            self.complete(task_id)
        self.reject(task_id, "方針を変える")
        self.drive()
        self.assertEqual(self.tab(task_id).received[-1], "方針を変える")
        for _ in range(2):
            self.complete(task_id)
            self.assertEqual(self.state(task_id), model.RUNNING)
        self.complete(task_id)
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.VERIFY_FAILED))

    def test_a_runner_that_vanishes_is_started_again_a_limited_number_of_times(self):
        task_id = self.add_task(verify="make test")
        started = []

        def vanish(home, verification_id):
            started.append(verification_id)
            self.store.claim_verification(verification_id, 1)

        self.engine.spawn = vanish
        self.drive()
        self.complete(task_id)
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.VERIFY_LOST))
        self.assertEqual(len(started), 3)

    def test_a_vanished_runner_can_still_succeed_on_the_second_start(self):
        task_id = self.add_task(verify="make test")
        self.engine.spawn = lambda home, verification_id: self.store.claim_verification(verification_id, 1)
        self.drive()
        self.work(task_id)
        self.report(task_id)
        self.rest(task_id, 5)
        self.assertEqual(self.state(task_id), model.VERIFYING)
        self.engine.spawn = self.verify_now
        self.drive(3)
        self.assertEqual(self.state(task_id), model.DONE)

    def test_a_running_verification_is_left_alone(self):
        task_id = self.add_task(verify="make test")
        self.engine.spawn = lambda home, verification_id: self.store.claim_verification(verification_id, 1)
        self.engine.is_running = lambda home, verification_id: True
        self.drive()
        self.complete(task_id)
        self.drive(1000)
        self.assertEqual(self.state(task_id), model.VERIFYING)


class WorkAfterTheReport(EngineCase):
    def verifying(self):
        task_id = self.add_task(verify="make test")
        self.engine.spawn = lambda home, verification_id: self.store.claim_verification(verification_id, 1)
        self.engine.is_running = lambda home, verification_id: self.store.verification_wanted(verification_id)
        self.drive()
        self.complete(task_id)
        self.assertEqual(self.state(task_id), model.VERIFYING)
        return task_id

    def test_work_during_the_verification_stops_it_and_the_report_stays_valid(self):
        task_id = self.verifying()
        following = self.add_task("following")
        stopped = self.store.current_verification(self.store.task(task_id))["id"]
        self.work(task_id)
        self.assertEqual((self.state(task_id), self.store.verification_wanted(stopped)), (model.RUNNING, False))
        self.drive(60)
        self.assertEqual((self.state(task_id), self.state(following)), (model.RUNNING, model.WAITING))
        self.engine.spawn, self.engine.is_running = self.verify_now, lambda home, verification_id: False
        self.rest(task_id)
        self.assertEqual((self.state(task_id), self.state(following)), (model.DONE, model.RUNNING))
        self.assertNotIn(stopped, self.verified)
        self.assertEqual(self.notices(), [])

    def test_an_abandoned_verification_is_not_wanted_when_the_next_one_begins(self):
        task_id = self.verifying()
        stopped = self.store.current_verification(self.store.task(task_id))["id"]
        self.work(task_id)
        self.rest(task_id)
        self.assertEqual(self.state(task_id), model.VERIFYING)
        self.assertFalse(self.store.verification_wanted(stopped))

    def test_a_confirmation_during_the_verification_is_raised(self):
        task_id = self.verifying()
        self.tab(task_id).state = model.BLOCKED
        self.drive(30)
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.BLOCKED))
        self.assertEqual(self.deliver(), [(task_id, model.BLOCKED)])

    def test_a_passing_result_does_not_finish_a_task_whose_worker_works(self):
        task_id = self.add_task(verify="make test")

        def pass_while_working(home, verification_id):
            self.verify_now(home, verification_id)
            self.tab(task_id).state = model.WORKING
            self.engine.spawn = self.verify_now

        self.engine.spawn = pass_while_working
        self.drive()
        self.complete(task_id)
        self.assertEqual(self.state(task_id), model.RUNNING)
        self.rest(task_id)
        self.assertEqual((self.state(task_id), len(self.verified)), (model.DONE, 2))

    def test_a_newer_report_replaces_the_earlier_one(self):
        task_id = self.verifying()
        self.work(task_id)
        self.report(task_id, "fail", "やはり壊れていた")
        self.drive()
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.FAILED))

    def test_work_while_waiting_for_approval_asks_for_approval_again(self):
        task_id = self.add_task()
        self.drive()
        self.complete(task_id)
        self.assertEqual(self.deliver(), [(task_id, model.APPROVAL)])
        self.drive(1000)
        self.work(task_id)
        self.drive(20)
        self.assertEqual((self.state(task_id), self.notices()), (model.RUNNING, []))
        self.rest(task_id)
        self.assertEqual((self.state(task_id), self.deliver()), (model.APPROVAL, [(task_id, model.APPROVAL)]))

    def test_a_short_burst_of_work_restarts_the_three_quiet_seconds(self):
        task_id = self.verifying()
        self.work(task_id)
        self.rest(task_id, 2)
        self.assertEqual(self.state(task_id), model.RUNNING)


class Dependencies(EngineCase):
    def test_follower_receives_the_final_report_of_its_dependency(self):
        first = self.add_task("調査", edits=False)
        second = self.add_task("実装", after=[first])
        self.drive()
        self.work(first)
        self.report(first, body="原因は parse_date")
        self.rest(first)
        if self.store.task(first)["state"] == model.APPROVAL:
            self.approve(first)
        self.drive(2)
        text = self.tab(second).command[-1]
        self.assertIn("前のタスクの報告: 調査", text)
        self.assertIn("原因は parse_date", text)

    def test_other_folder_waits_for_integration(self):
        elsewhere = self.root / "part"
        elsewhere.mkdir()
        part = self.add_task("part", workspace=str(elsewhere), verify="make test")
        follow = self.add_task("follow", after=[part])
        self.drive()
        self.complete(part)
        self.drive(5)
        self.assertEqual((self.state(part), self.state(follow)), (model.DONE, model.WAITING))
        self.assertEqual(self.deliver(), [(part, model.INTEGRATE)])
        self.assertEqual(self.engine.wait().kind, engine_module.STALLED)
        self.store.integrate(part)
        self.drive()
        self.assertEqual(self.state(follow), model.RUNNING)

    def test_fan_in_starts_after_the_last_dependency(self):
        parts = [self.add_task(name, edits=False, verify="make test") for name in ("a", "b", "c")]
        merge = self.add_task("merge", after=parts)
        self.drive()
        for part in parts:
            self.assertEqual(self.state(merge), model.WAITING)
            self.complete(part)
        self.assertEqual(self.state(merge), model.RUNNING)

    def test_editors_of_one_folder_run_one_at_a_time_across_runs(self):
        mine = self.add_task("mine", verify="make test")
        other_run = self.add_run()
        theirs = self.add_task("theirs", run_id=other_run)
        other_engine = self.start_engine(other_run)
        self.drive()
        self.drive(5, other_engine)
        self.assertEqual((self.state(mine), self.state(theirs)), (model.RUNNING, model.WAITING))
        self.complete(mine)
        self.drive(1, other_engine)
        self.assertEqual((self.state(mine), self.state(theirs)), (model.DONE, model.RUNNING))


class LaunchRecovery(EngineCase):
    def crash(self, moment):
        task_id = self.add_task()
        self.rex.crash_at = moment
        with self.assertRaises(Crash):
            self.engine.tick()
        self.engine = self.start_engine()
        return task_id

    def test_crash_after_the_tab_opened_adopts_that_tab(self):
        task_id = self.crash("after launch")
        self.assertEqual(self.state(task_id), model.LAUNCHING)
        self.drive(3)
        self.assertEqual((self.state(task_id), self.rex.launches), (model.RUNNING, 1))
        self.complete(task_id)
        self.assertEqual(self.state(task_id), model.APPROVAL)

    def test_crash_before_the_tab_opened_does_not_launch_again(self):
        task_id = self.crash("before launch")
        self.drive(10)
        self.assertEqual(self.state(task_id), model.LAUNCHING)
        self.drive(10)
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.LAUNCH_LOST))
        self.assertEqual(self.rex.launches, 0)

    def test_crash_before_the_claim_starts_normally(self):
        task_id = self.crash("before sessions")
        self.drive()
        self.assertEqual((self.state(task_id), self.rex.launches), (model.RUNNING, 1))

    def test_a_report_made_while_the_launch_was_unrecorded_is_kept(self):
        task_id = self.crash("after launch")
        self.report(task_id)
        self.drive(8)
        self.assertEqual(self.state(task_id), model.APPROVAL)

    def test_a_launch_error_with_an_opened_tab_adopts_it(self):
        task_id = self.add_task()
        original = self.rex.launch

        def time_out(**options):
            original(**options)
            raise RexError("timeout")

        self.rex.launch = time_out
        self.drive()
        self.assertEqual((self.state(task_id), self.rex.launches), (model.RUNNING, 1))

    def test_a_worker_that_reports_after_its_launch_seemed_lost(self):
        task_id = self.add_task(agent="codex")
        self.rex.fail_at["launch"] = RexError("timeout")
        self.drive()
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.LAUNCH_FAILED))
        self.rex.launch(session="", cwd="", label=f"rexh:{task_id}:1", title="", env={}, command=[])
        self.report(task_id)
        self.drive(8)
        self.assertEqual(self.state(task_id), model.APPROVAL)
        self.assertEqual(self.store.attempt(task_id, 1)["agent_session_id"], "codex-session")

    def test_a_launch_error_without_a_tab_needs_attention(self):
        task_id = self.add_task()
        self.rex.fail_at["launch"] = RexNotFound("session not found")
        self.drive(3)
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.LAUNCH_FAILED))
        self.assertEqual(self.rex.launches, 0)

    def test_a_missing_folder_or_style_stops_before_launching(self):
        gone = self.add_task("gone", workspace=str(self.root / "gone"))
        unstyled = self.add_task("unstyled", edits=False, style="missing")
        self.drive(2)
        for task_id in (gone, unstyled):
            self.assertEqual(self.state(task_id), (model.ATTENTION, model.LAUNCH_FAILED))
        self.assertEqual(self.rex.launches, 0)


class SendRecovery(EngineCase):
    def crash(self, moment):
        task_id = self.add_task(verify="make test")
        self.drive()
        self.work(task_id)
        self.report(task_id, "ask", "どちら?")
        self.rest(task_id)
        self.deliver()
        self.answer(task_id, "左")
        self.rex.crash_at = moment
        with self.assertRaises(Crash):
            self.engine.tick()
        self.engine = self.start_engine()
        return task_id

    def test_crash_around_the_input_never_sends_twice(self):
        for moment, received in (("before send", []), ("after send", ["左"])):
            with self.subTest(moment):
                task_id = self.crash(moment)
                self.drive(5)
                self.assertEqual(self.state(task_id), (model.ATTENTION, model.SEND_UNKNOWN))
                self.assertEqual(self.tab(task_id).received, received)
                self.assertEqual(self.deliver(), [(task_id, model.SEND_UNKNOWN)])
                self.complete(task_id)
                self.assertEqual(self.state(task_id), model.DONE)
                self.assertEqual(self.notices(), [])

    def test_crash_before_the_input_was_recorded_sends_it_once(self):
        task_id = self.crash("before observe")
        self.drive(5)
        self.assertEqual(self.tab(task_id).received, ["左"])

    def test_input_to_a_tab_that_just_closed(self):
        task_id = self.add_task()
        self.drive()
        self.complete(task_id)
        self.reject(task_id, "直す")
        self.rex.fail_at["send"] = RexNotFound("gone")
        self.drive()
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.EXITED))


class RetryAndCancel(EngineCase):
    def failed(self, **options):
        task_id = self.add_task(**options)
        self.drive()
        self.report(task_id, "fail", "DB がない")
        self.drive()
        self.deliver()
        return task_id

    def test_retry_starts_a_new_worker_after_the_old_tab_is_closed(self):
        task_id = self.failed()
        self.store.retry(self.store.task(task_id), "DB を起動した")
        self.rex.fail_at["close"] = RexError("閉じられない")
        self.drive()
        self.assertEqual((self.state(task_id), self.rex.launches, len(self.rex.tabs)), (model.WAITING, 1, 1))
        self.drive()
        self.assertEqual((self.state(task_id), self.store.task(task_id)["attempt"]), (model.RUNNING, 2))
        self.assertEqual(len(self.rex.tabs), 1)
        self.assertIn("DB を起動した", self.tab(task_id).command[-1])

    def test_retry_waits_until_the_previous_verification_has_stopped(self):
        for edits in (True, False):
            with self.subTest(edits=edits):
                running = set()
                self.engine.spawn = lambda home, number: running.add(number) or self.store.claim_verification(number, 1)
                self.engine.is_running = lambda home, number: number in running
                task_id = self.add_task(edits=edits, verify="make test")
                self.drive()
                self.complete(task_id)
                self.work(task_id)
                self.report(task_id, "fail", "やはり壊れていた")
                self.drive()
                self.store.retry(self.store.task(task_id), None)
                self.drive(5)
                self.assertEqual((self.state(task_id), self.store.task(task_id)["attempt"]), (model.WAITING, 1))
                self.assertIsNone(self.tab(task_id))
                running.clear()
                self.drive()
                self.assertEqual((self.state(task_id), self.store.task(task_id)["attempt"]), (model.RUNNING, 2))
                self.store.cancel(task_id)
                self.drive()

    def test_the_folder_is_held_until_the_tab_of_the_finished_worker_is_closed(self):
        approved, cancelled = self.add_task("approved"), self.add_task("cancelled")
        last = self.add_task("last")
        self.drive()
        self.complete(approved)
        for task_id, end, following in (
            (approved, self.approve, cancelled),
            (cancelled, self.store.cancel, last),
        ):
            with self.subTest(self.store.task(task_id)["name"]):
                end(task_id)
                self.rex.fail_at["close"] = RexError("閉じられない")
                self.drive()
                self.assertEqual((self.state(following), len(self.rex.tabs)), (model.WAITING, 1))
                self.drive()
                self.assertEqual((self.state(following), len(self.rex.tabs)), (model.RUNNING, 1))

    def test_reports_are_refused_even_when_the_tab_cannot_be_closed(self):
        task_id = self.add_task()
        self.drive()
        self.complete(task_id)
        self.approve(task_id)
        self.rex.fail_at["close"] = RexError("閉じられない")
        self.drive()
        self.assertIsNotNone(self.tab(task_id))
        with self.assertRaises(inbox.Closed):
            self.report(task_id, "fail", "遅い")

    def test_a_tab_never_recorded_is_found_by_label_when_closing(self):
        task_id = self.add_task()
        self.rex.fail_at["launch"] = RexError("timeout")
        self.drive()
        self.rex.launch(session="", cwd="", label=f"rexh:{task_id}:1", title="", env={}, command=[])
        close_worker(self.store, self.rex, self.store.task(task_id))
        self.assertEqual(self.rex.tabs, {})


class ReportsNeverTold(EngineCase):
    def start(self, **options):
        task_id = self.add_task(edits=False, **options)
        self.drive()
        self.work(task_id)
        return task_id

    def late(self, task_id):
        notices = self.store.undelivered_notices(self.run_id)
        return [row["body"] for row in notices if (row["task_id"], row["kind"]) == (task_id, model.REPORT_LATE)]

    def die_after_import(self, task_id, kind, body):
        self.report(task_id, kind, body)
        with mock.patch.object(inbox, "discard", side_effect=Crash), self.assertRaises(Crash):
            self.engine.tick()
        self.engine = self.start_engine()

    def test_a_report_whose_import_was_cut_short_is_told_by_cancel(self):
        task_id = self.start()
        self.die_after_import(task_id, "fail", "止めて")
        self.store.cancel(task_id)
        self.assertEqual(self.late(task_id), ["止めて"])
        self.drive()
        self.assertEqual(self.late(task_id), ["止めて"])

    def test_a_report_whose_import_was_cut_short_is_told_by_retry(self):
        task_id = self.start()
        self.tab(task_id).state = model.BLOCKED
        self.drive()
        self.die_after_import(task_id, "done", "できた")
        self.store.retry(self.store.task(task_id), None)
        self.assertEqual(self.late(task_id), ["できた"])

    def test_a_report_imported_during_the_decision_is_not_mistaken_for_the_one_decided_on(self):
        for kind, action in (("fail", "raise_attention"), ("ask", "take_question"), ("done", "finish_turn")):
            with self.subTest(kind):
                task_id = self.start()
                self.report(task_id, kind, "一つ目")
                self.tab(task_id).state = model.QUIET
                original = getattr(self.store, action)

                def import_first(*args, task_id=task_id, original=original):
                    if len(self.store.reports(task_id)) == 1:
                        self.import_report(task_id, "fail", "二つ目")
                    return original(*args)

                with mock.patch.object(self.store, action, side_effect=import_first) as decided:
                    self.drive(8)
                self.assertTrue(decided.called)
                self.drive(8)
                self.assertEqual(self.state(task_id), (model.ATTENTION, model.FAILED))
                self.assertEqual(self.store.undelivered_notices(self.run_id)[-1]["body"], "二つ目")
                self.store.cancel(task_id)
                self.assertEqual(self.late(task_id), ["一つ目"])

    def test_reports_overtaken_by_a_newer_one_are_told_at_completion(self):
        for verify in (None, "make test"):
            with self.subTest(verify=verify):
                task_id = self.start(verify=verify)
                self.report(task_id, "ask", "どちら?")
                self.report(task_id, "done", "決めて進めた")
                self.rest(task_id)
                if verify is None:
                    self.assertEqual(self.late(task_id), [])
                    self.approve(task_id)
                self.assertEqual((self.state(task_id), self.late(task_id)), (model.DONE, ["どちら?"]))

    def test_a_report_set_aside_when_the_worker_vanished_is_told_by_retry(self):
        task_id = self.start()
        self.report(task_id, "ask", "どちら?")
        self.drive()
        self.answer(task_id, "左")
        self.report(task_id, "done", "待たずに終えた")
        self.rex.tabs.clear()
        self.drive()
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.EXITED))
        self.store.retry(self.store.task(task_id), None)
        self.assertEqual(self.late(task_id), ["待たずに終えた"])

    def test_a_report_still_being_verified_is_told_by_cancel(self):
        task_id = self.start(verify="make test")
        self.engine.spawn = lambda home, verification_id: self.store.claim_verification(verification_id, 1)
        self.engine.is_running = lambda home, verification_id: True
        self.report(task_id, "done", "できた")
        self.rest(task_id)
        self.assertEqual(self.state(task_id), model.VERIFYING)
        self.store.cancel(task_id)
        self.assertEqual(self.late(task_id), ["できた"])

    def test_reports_already_told_or_judged_by_a_verification_are_not_told_again(self):
        def approval_reopened():
            task_id = self.start()
            self.complete(task_id)
            self.work(task_id)
            self.assertEqual(self.state(task_id), model.RUNNING)
            return task_id

        def question():
            task_id = self.start()
            self.report(task_id, "ask")
            self.drive()
            return task_id

        def failure():
            task_id = self.start()
            self.report(task_id, "fail")
            self.drive()
            return task_id

        def verification_failed():
            self.exit_codes = [1, 1, 1]
            task_id = self.start(verify="make test")
            for _ in range(3):
                self.complete(task_id)
            self.assertEqual(self.state(task_id), (model.ATTENTION, model.VERIFY_FAILED))
            return task_id

        for prepare in (approval_reopened, question, failure, verification_failed):
            with self.subTest(prepare.__name__):
                task_id = prepare()
                self.store.cancel(task_id)
                self.assertEqual(self.late(task_id), [])

    def test_a_pass_after_a_send_back_tells_nothing_more(self):
        self.exit_codes = [1, 0]
        task_id = self.start(verify="make test")
        for _ in range(2):
            self.complete(task_id)
        self.assertEqual((self.state(task_id), self.notices()), (model.DONE, []))


class Wait(EngineCase):
    def test_wakes_for_a_notice_once_then_goes_on(self):
        asking = self.add_task("asking", edits=False)
        self.add_task("busy", edits=False)
        self.drive()
        self.report(asking, "ask", "どちら?")
        outcome = self.engine.wait()
        self.assertEqual(outcome.kind, engine_module.NOTICES)
        self.assertEqual([row["task_id"] for row in outcome.notices], [asking])
        self.assertEqual(len(self.engine.wait().notices), 1)
        self.deliver()
        self.assertIsNone(self.engine.outcome())

    def test_stalls_when_only_the_main_can_move_things(self):
        task_id = self.add_task()
        self.add_task("next", after=[task_id])
        self.drive()
        self.complete(task_id)
        self.deliver()
        self.assertEqual(self.engine.wait().kind, engine_module.STALLED)

    def left_open(self, state, reason):
        task_id = self.add_task(verify="make test")
        self.drive()
        self.work(task_id)
        self.report(task_id)
        self.tab(task_id).state = state
        self.drive(660)
        self.assertEqual(self.deliver(), [(task_id, reason)])
        self.engine = self.start_engine()
        self.limit_wait(30)
        return task_id

    def assert_settled_by_the_next_wait(self, task_id):
        self.tab(task_id).state = model.QUIET
        self.assertEqual((self.engine.wait().kind, self.state(task_id)), (engine_module.ALL_DONE, model.DONE))

    def test_a_prompt_answered_while_nobody_waited_is_settled_by_the_next_wait(self):
        self.assert_settled_by_the_next_wait(self.left_open(model.BLOCKED, model.BLOCKED))

    def test_a_turn_that_ended_while_nobody_waited_is_settled_by_the_next_wait(self):
        self.assert_settled_by_the_next_wait(self.left_open(model.WORKING, model.TURN_OPEN))

    def test_stalls_at_once_while_the_prompt_is_still_open(self):
        self.left_open(model.BLOCKED, model.BLOCKED)
        started = self.clock.now()
        self.assertEqual((self.engine.wait().kind, self.clock.now()), (engine_module.STALLED, started))

    def test_waits_for_another_run_unless_it_needs_its_main(self):
        other_run = self.add_run()
        holder = self.add_task("holder", run_id=other_run)
        other_engine = self.start_engine(other_run)
        self.drive(1, other_engine)
        self.add_task("mine")
        self.drive()
        self.assertIsNone(self.engine.outcome())
        self.report(holder, "ask", "どちら?")
        self.drive(1, other_engine)
        self.assertEqual(self.engine.outcome().kind, engine_module.STALLED)

    def blocked_by_another_run(self):
        other_run = self.add_run()
        holder = self.add_task("holder", run_id=other_run)
        self.drive(1, self.start_engine(other_run))
        return other_run, holder, self.add_task("mine")

    def test_stalls_when_nobody_waits_on_the_run_that_holds_the_folder(self):
        _, _, mine = self.blocked_by_another_run()
        started = self.clock.now()
        self.limit_wait(120)
        self.assertEqual(self.engine.wait().kind, engine_module.STALLED)
        self.assertGreaterEqual(self.clock.now() - started, 60)
        self.assertEqual((self.state(mine), self.rex.launches), (model.WAITING, 1))

    def test_the_minute_starts_again_whenever_the_other_run_is_waited_on(self):
        other_run, _, _ = self.blocked_by_another_run()
        for seconds in (200, 5):
            lock = self.hold_wait_lock(other_run)
            self.drive(seconds)
            self.assertIsNone(self.engine.outcome())
            lock.close()
            self.drive(50)
            self.assertIsNone(self.engine.outcome())
        self.drive(20)
        self.assertEqual(self.engine.outcome().kind, engine_module.STALLED)

    def test_own_work_goes_on_while_another_run_holds_a_folder(self):
        self.blocked_by_another_run()
        reader = self.add_task("reader", edits=False)
        self.drive()
        self.work(reader)
        self.drive(100)
        self.assertIsNone(self.engine.outcome())

    def test_rex_outage_is_not_a_stopped_worker(self):
        task_id = self.add_task(verify="make test")
        self.drive()
        self.work(task_id)
        self.rex.down = True
        self.drive(20)
        self.rex.down = False
        self.drive(1)
        self.rex.down = True
        self.drive(20)
        self.assertEqual((self.state(task_id), self.engine.outcome()), (model.RUNNING, None))
        self.assertEqual(self.engine.wait().kind, engine_module.REX_UNAVAILABLE)
        self.assertEqual((self.state(task_id), self.notices()), (model.RUNNING, []))

    def test_nothing_is_launched_while_rex_is_down(self):
        task_id = self.add_task()
        self.rex.down = True
        self.assertEqual(self.engine.wait().kind, engine_module.REX_UNAVAILABLE)
        self.assertEqual((self.state(task_id), self.store.task(task_id)["attempt"]), (model.WAITING, 0))


if __name__ == "__main__":
    unittest.main()
