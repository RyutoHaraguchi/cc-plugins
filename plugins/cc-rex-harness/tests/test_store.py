import stat
import threading
import unittest

from support import StoreCase

from rexhlib import inbox, model
from rexhlib.store import Conflict, NotFound, Stale, Store


class Claims(StoreCase):
    def claim(self, task_id, store=None):
        store = store or self.store
        return store.claim_launch(store.task(task_id), None)

    def test_one_editor_per_folder_across_runs(self):
        first = self.add_task("first")
        other_run = self.add_run()
        second = self.add_task("second", run_id=other_run)
        self.assertIsNotNone(self.claim(first))
        self.assertIsNone(self.claim(second))
        self.assertEqual(self.state(second), model.WAITING)

    def test_nested_folder_counts_as_the_same_folder(self):
        (self.root / "repo" / "sub").mkdir()
        first = self.add_task("first")
        nested = self.add_task("nested", run_id=self.add_run(), workspace=f"{self.repo}/sub")
        self.assertIsNotNone(self.claim(first))
        self.assertIsNone(self.claim(nested))

    def test_readers_and_other_folders_are_not_limited(self):
        editor = self.add_task("editor")
        reader = self.add_task("reader", edits=False)
        elsewhere = self.add_task("elsewhere", workspace=str(self.root / "elsewhere"))
        for task_id in (editor, reader, elsewhere):
            self.assertIsNotNone(self.claim(task_id))

    def test_slot_is_kept_through_attention_retry_and_cancel_until_the_tab_is_closed(self):
        first = self.add_task("first")
        second = self.add_task("second")
        self.launch(first)
        self.store.raise_attention(self.store.task(first), model.EXITED, "")
        self.assertIsNone(self.claim(second))
        self.store.retry(self.store.task(first), None)
        self.assertEqual(self.state(first), model.WAITING)
        self.assertIsNone(self.claim(second))
        self.store.cancel(first)
        self.assertIsNone(self.claim(second))
        self.close_tab(first)
        self.assertIsNotNone(self.claim(second))

    def test_a_retried_task_starts_only_after_its_old_tab_is_closed(self):
        task_id = self.add_task(edits=False)
        self.launch(task_id)
        self.store.raise_attention(self.store.task(task_id), model.NO_REPORT, "")
        self.store.retry(self.store.task(task_id), None)
        self.assertIsNone(self.claim(task_id))
        self.close_tab(task_id)
        self.assertEqual(self.claim(task_id)["attempt"], 2)

    def test_retry_from_an_outdated_view_is_refused(self):
        task_id = self.add_task()
        self.launch(task_id)
        self.store.raise_attention(self.store.task(task_id), model.NO_REPORT, "")
        seen = self.store.task(task_id)
        self.store.resume(seen, model.RUNNING)
        with self.assertRaises((Conflict, Stale)):
            self.store.retry(seen, None)
        self.assertEqual(self.state(task_id), model.RUNNING)

    def test_a_stranded_task_that_never_started_does_not_hold_the_slot(self):
        first = self.add_task("first")
        stranded = self.add_task("stranded", after=[first])
        independent = self.add_task("independent")
        self.store.cancel(first)
        self.assertEqual(self.state(stranded), (model.ATTENTION, model.DEPENDENCY_CANCELLED))
        self.assertIsNotNone(self.claim(independent))

    def test_simultaneous_claims_let_one_through(self):
        tasks = [self.add_task(str(i), run_id=self.add_run()) for i in range(8)]
        barrier = threading.Barrier(len(tasks))
        claimed = []

        def compete(task_id):
            store = Store(self.root / "home", now=self.clock.now)
            try:
                seen = store.task(task_id)
                barrier.wait()
                if store.claim_launch(seen, None):
                    claimed.append(task_id)
            finally:
                store.close()

        threads = [threading.Thread(target=compete, args=(task_id,)) for task_id in tasks]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(claimed), 1)

    def test_claim_from_an_outdated_view_is_refused(self):
        task_id = self.add_task()
        seen = self.store.task(task_id)
        self.store.cancel(task_id)
        with self.assertRaises(Stale):
            self.store.claim_launch(seen, None)


class Reports(StoreCase):
    def test_a_report_after_the_turn_was_taken_reopens_the_task(self):
        for verify in ("true", None):
            for kind in ("done", "ask", "fail"):
                with self.subTest(verify=verify, kind=kind):
                    task_id = self.add_task(verify=verify, edits=False)
                    self.launch(task_id)
                    self.import_report(task_id)
                    self.store.finish_turn(self.store.task(task_id))
                    self.import_report(task_id, kind, "新しい")
                    self.assertEqual(self.state(task_id), model.RUNNING)
                    self.assertEqual(self.store.pending_report(self.store.task(task_id))["body"], "新しい")

    def test_a_report_to_a_task_that_is_over_is_recorded_and_told(self):
        task_id = self.add_task()
        self.launch(task_id)
        self.store.cancel(task_id)
        self.import_report(task_id, "done", "x")
        self.assertEqual([row["body"] for row in self.store.reports(task_id)], ["x"])
        self.assertEqual(self.notices(), [(task_id, model.REPORT_LATE)])
        self.assertEqual(self.state(task_id), model.CANCELLED)

    def test_a_report_of_an_earlier_attempt_does_not_touch_the_current_one(self):
        task_id = self.add_task()
        self.launch(task_id)
        earlier = self.store.task(task_id)
        self.store.raise_attention(earlier, model.EXITED, "")
        self.store.retry(self.store.task(task_id), None)
        self.close_tab(task_id)
        self.launch(task_id)
        self.store.import_report(earlier, inbox.Entry("1.json", "done", "前の試行"))
        self.assertEqual([(row["attempt"], row["body"]) for row in self.store.reports(task_id)], [(1, "前の試行")])
        self.assertIsNone(self.store.pending_report(self.store.task(task_id)))
        self.assertEqual(self.notices(), [(task_id, model.EXITED), (task_id, model.REPORT_LATE)])


class Dependencies(StoreCase):
    def finish(self, task_id):
        self.launch(task_id)
        self.import_report(task_id)
        self.store.finish_turn(self.store.task(task_id))
        self.approve(task_id)
        self.close_tab(task_id)

    def unmet(self, task_id):
        return [row["id"] for row in self.store.unmet_dependencies(self.store.task(task_id))]

    def test_same_folder_needs_only_done(self):
        first = self.add_task("first")
        second = self.add_task("second", after=[first])
        self.assertEqual(self.unmet(second), [first])
        self.finish(first)
        self.assertEqual(self.unmet(second), [])

    def announce(self):
        for task in self.store.tasks(self.run_id, model.DONE):
            self.store.announce_integration(task, self.store.unannounced_dependents(task))

    def tell(self):
        self.announce()
        self.store.mark_delivered([row["id"] for row in self.store.undelivered_notices(self.run_id)])

    def integrations(self):
        return [notice for notice in self.notices() if notice[1] == model.INTEGRATE]

    def test_a_reader_elsewhere_needs_no_integration(self):
        reader = self.add_task("reader", workspace=str(self.root / "a"), edits=False)
        in_worktree = self.add_task("review", workspace=str(self.root / "b"), edits=False, branch="feat/b")
        follow = self.add_task("follow", after=[reader, in_worktree])
        self.finish(reader)
        self.finish(in_worktree)
        self.announce()
        self.assertEqual((self.unmet(follow), self.integrations()), ([], []))

    def test_a_reader_of_a_folder_edited_in_this_run_needs_integration(self):
        for name, place in (("same", "a"), ("nested", "b/sub")):
            with self.subTest(name):
                editor = self.add_task("editor", workspace=str(self.root / place[0]))
                review = self.add_task("review", workspace=str(self.root / place), edits=False)
                fix = self.add_task("fix", after=[review])
                self.finish(editor)
                self.finish(review)
                self.announce()
                self.assertEqual(self.unmet(fix), [review])
                self.assertEqual(self.integrations(), [(review, model.INTEGRATE)])
                self.tell()
                self.store.integrate(review)
                self.assertEqual(self.unmet(fix), [])

    def test_a_reader_needs_no_integration_for_edits_that_never_began_or_belong_to_another_run(self):
        foreign = self.add_task("foreign", run_id=self.add_run())
        self.finish(foreign)
        research = self.add_task("research", edits=False)
        part = self.add_task("part", workspace=str(self.root / "a"), after=[research])
        self.add_task("merge", after=[part])
        self.finish(research)
        self.assertEqual(self.unmet(part), [])

    def test_fan_in_waits_for_every_integration(self):
        parts = [self.add_task(name, workspace=str(self.root / name)) for name in ("a", "b")]
        merge = self.add_task("merge", after=parts)
        for part in parts:
            self.finish(part)
        self.assertEqual(self.unmet(merge), parts)
        self.tell()
        self.store.integrate(parts[0])
        self.assertEqual(self.unmet(merge), [parts[1]])
        self.store.integrate(parts[1])
        self.assertEqual(self.unmet(merge), [])

    def test_integration_can_be_recorded_for_chosen_dependents(self):
        part = self.add_task("part", workspace=str(self.root / "a"))
        left, right = (self.add_task(name, after=[part]) for name in ("left", "right"))
        stranger = self.add_task("stranger")
        self.finish(part)
        self.tell()
        self.store.integrate(part, [left])
        self.assertEqual((self.unmet(left), self.unmet(right)), ([], [part]))
        with self.assertRaises(NotFound):
            self.store.integrate(part, [stranger])
        self.store.integrate(part)
        self.assertEqual(self.unmet(right), [])

    def test_integration_is_refused_before_done_and_without_dependents(self):
        part = self.add_task("part")
        with self.assertRaises(Conflict):
            self.store.integrate(part)
        self.finish(part)
        with self.assertRaises(Conflict):
            self.store.integrate(part)

    def test_integration_is_announced_once_per_dependent(self):
        part = self.add_task("part", workspace=str(self.root / "a"))
        self.add_task("same folder", after=[part], workspace=str(self.root / "a"))
        self.add_task("left", after=[part])
        self.finish(part)
        self.store.mark_delivered([row["id"] for row in self.store.undelivered_notices(self.run_id)])
        self.announce()
        self.announce()
        self.assertEqual(self.notices(), [(part, "integrate")])
        self.add_task("late", after=[part])
        self.announce()
        self.assertEqual(self.notices(), [(part, "integrate"), (part, "integrate")])

    def test_dependencies_must_be_live_tasks_of_the_same_run(self):
        foreign = self.add_task("foreign", run_id=self.add_run())
        cancelled = self.add_task("cancelled")
        self.store.cancel(cancelled)
        for dependency, error in (("t0", NotFound), (foreign, NotFound), (cancelled, Conflict)):
            with self.subTest(dependency), self.assertRaises(error):
                self.add_task(after=[dependency])
        self.assertEqual(len(self.store.tasks(self.run_id)), 1)

    def test_cancel_strands_waiting_dependents_which_can_only_be_cancelled(self):
        first = self.add_task("first")
        second = self.add_task("second", after=[first])
        third = self.add_task("third", after=[second])
        self.assertEqual([row["id"] for row in self.store.cancel(first)], [second])
        self.assertEqual(self.state(second), (model.ATTENTION, model.DEPENDENCY_CANCELLED))
        self.assertEqual(self.state(third), model.WAITING)
        with self.assertRaises(Conflict):
            self.store.check_retry(second)
        self.store.cancel(second)
        self.assertEqual(self.state(third), (model.ATTENTION, model.DEPENDENCY_CANCELLED))
        self.assertEqual(self.notices(), [(second, model.DEPENDENCY_CANCELLED), (third, model.DEPENDENCY_CANCELLED)])


class Commands(StoreCase):
    def test_commands_are_refused_outside_their_state(self):
        task_id = self.add_task()
        for action in (
            lambda: self.store.check_answer(task_id),
            lambda: self.store.check_approve(task_id),
            lambda: self.store.check_reject(task_id),
            lambda: self.store.check_retry(task_id),
        ):
            with self.assertRaises(Conflict):
                action()
        self.assertEqual(self.state(task_id), model.WAITING)

    def test_launching_cannot_be_cancelled_until_it_is_settled(self):
        task_id = self.add_task()
        self.store.claim_launch(self.store.task(task_id), None)
        with self.assertRaises(Conflict):
            self.store.cancel(task_id)

    def test_home_is_private_and_survives_reopening(self):
        task_id = self.add_task("覚えている")
        self.assertEqual(stat.S_IMODE((self.root / "home").stat().st_mode), 0o700)
        self.assertEqual(self.open_store().task(task_id)["name"], "覚えている")

    def test_a_failed_write_leaves_nothing_behind(self):
        with self.assertRaises(NotFound):
            self.add_task(after=[self.add_task("kept"), "t0"])
        self.assertEqual([row["name"] for row in self.store.tasks(self.run_id)], ["kept"])


if __name__ == "__main__":
    unittest.main()
