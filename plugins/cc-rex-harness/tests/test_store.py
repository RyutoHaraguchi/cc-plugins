import stat
import threading
import unittest

from support import StoreCase

from rexhlib import model
from rexhlib.store import Conflict, NotFound, Stale, Store


class Claims(StoreCase):
    def claim(self, task_id, store=None):
        store = store or self.store
        return store.claim_launch(store.task(task_id), None)

    def start(self, task_id):
        self.store.record_launch(self.claim(task_id), f"block:{task_id}")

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

    def test_slot_is_kept_through_attention_and_retry_until_cancelled(self):
        first = self.add_task("first")
        second = self.add_task("second")
        self.start(first)
        self.store.raise_attention(self.store.task(first), model.EXITED, "")
        self.assertIsNone(self.claim(second))
        self.store.retry(self.store.task(first), None)
        self.assertEqual(self.state(first), model.WAITING)
        self.assertIsNone(self.claim(second))
        self.store.cancel(self.store.task(first))
        self.assertIsNotNone(self.claim(second))

    def test_a_stranded_task_that_never_started_does_not_hold_the_slot(self):
        first = self.add_task("first")
        stranded = self.add_task("stranded", after=[first])
        independent = self.add_task("independent")
        self.store.cancel(self.store.task(first))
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
        self.store.cancel(seen)
        with self.assertRaises(Stale):
            self.store.claim_launch(seen, None)


class Reports(StoreCase):
    def launch(self, task_id):
        self.store.record_launch(self.store.claim_launch(self.store.task(task_id), None), "block:1")

    def test_only_the_current_attempt_may_report(self):
        task_id = self.add_task()
        for attempt in (0, 1):
            with self.assertRaises(Conflict):
                self.store.report(task_id, attempt, "done", "x")
        self.launch(task_id)
        self.assertTrue(self.store.report(task_id, 1, "done", "x"))
        with self.assertRaises(Conflict):
            self.store.report(task_id, 2, "done", "x")
        self.store.raise_attention(self.store.task(task_id), model.EXITED, "")
        self.store.retry(self.store.task(task_id), None)
        with self.assertRaises(Conflict):
            self.store.report(task_id, 1, "done", "x")
        self.launch(task_id)
        with self.assertRaises(Conflict):
            self.store.report(task_id, 1, "done", "x")
        self.assertTrue(self.store.report(task_id, 2, "done", "x"))

    def test_repeated_done_is_accepted_and_ignored_once_the_turn_was_taken(self):
        task_id = self.add_task()
        self.launch(task_id)
        self.store.report(task_id, 1, "done", "x")
        self.store.finish_turn(self.store.task(task_id))
        self.assertFalse(self.store.report(task_id, 1, "done", "again"))
        with self.assertRaises(Conflict):
            self.store.report(task_id, 1, "fail", "x")
        self.store.approve(task_id)
        self.assertFalse(self.store.report(task_id, 1, "done", "again"))
        self.assertEqual(len(self.store.reports(task_id)), 1)

    def test_cancelled_task_refuses_reports(self):
        task_id = self.add_task()
        self.launch(task_id)
        self.store.cancel(self.store.task(task_id))
        with self.assertRaises(Conflict):
            self.store.report(task_id, 1, "done", "x")


class Dependencies(StoreCase):
    def finish(self, task_id):
        self.store.record_launch(self.store.claim_launch(self.store.task(task_id), None), "block:1")
        self.store.report(task_id, 1, "done", "x")
        self.store.finish_turn(self.store.task(task_id))
        self.store.approve(task_id)

    def unmet(self, task_id):
        return [row["id"] for row in self.store.unmet_dependencies(self.store.task(task_id))]

    def test_same_folder_needs_only_done(self):
        first = self.add_task("first")
        second = self.add_task("second", after=[first])
        self.assertEqual(self.unmet(second), [first])
        self.finish(first)
        self.assertEqual(self.unmet(second), [])

    def test_fan_in_waits_for_every_integration(self):
        parts = [self.add_task(name, workspace=str(self.root / name)) for name in ("a", "b")]
        merge = self.add_task("merge", after=parts)
        for part in parts:
            self.finish(part)
        self.assertEqual(self.unmet(merge), parts)
        self.store.integrate(parts[0])
        self.assertEqual(self.unmet(merge), [parts[1]])
        self.store.integrate(parts[1])
        self.assertEqual(self.unmet(merge), [])

    def test_integration_can_be_recorded_for_chosen_dependents(self):
        part = self.add_task("part", workspace=str(self.root / "a"))
        left, right = (self.add_task(name, after=[part]) for name in ("left", "right"))
        stranger = self.add_task("stranger")
        self.finish(part)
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
        self.store.announce_integrations(self.run_id)
        self.store.announce_integrations(self.run_id)
        self.assertEqual(self.notices(), [(part, "integrate")])
        self.add_task("late", after=[part])
        self.store.announce_integrations(self.run_id)
        self.assertEqual(self.notices(), [(part, "integrate"), (part, "integrate")])

    def test_dependencies_must_be_live_tasks_of_the_same_run(self):
        foreign = self.add_task("foreign", run_id=self.add_run())
        cancelled = self.add_task("cancelled")
        self.store.cancel(self.store.task(cancelled))
        for dependency, error in (("t0", NotFound), (foreign, NotFound), (cancelled, Conflict)):
            with self.subTest(dependency), self.assertRaises(error):
                self.add_task(after=[dependency])
        self.assertEqual(len(self.store.tasks(self.run_id)), 1)

    def test_cancel_strands_waiting_dependents_which_can_only_be_cancelled(self):
        first = self.add_task("first")
        second = self.add_task("second", after=[first])
        third = self.add_task("third", after=[second])
        self.assertEqual([row["id"] for row in self.store.cancel(self.store.task(first))], [second])
        self.assertEqual(self.state(second), (model.ATTENTION, model.DEPENDENCY_CANCELLED))
        self.assertEqual(self.state(third), model.WAITING)
        with self.assertRaises(Conflict):
            self.store.check_retry(second)
        self.store.cancel(self.store.task(second))
        self.assertEqual(self.state(third), (model.ATTENTION, model.DEPENDENCY_CANCELLED))
        self.assertEqual(self.notices(), [(second, model.DEPENDENCY_CANCELLED), (third, model.DEPENDENCY_CANCELLED)])


class Commands(StoreCase):
    def test_commands_are_refused_outside_their_state(self):
        task_id = self.add_task()
        for action in (
            lambda: self.store.answer(task_id, "x"),
            lambda: self.store.approve(task_id),
            lambda: self.store.reject(task_id, "x"),
            lambda: self.store.check_retry(task_id),
        ):
            with self.assertRaises(Conflict):
                action()
        self.assertEqual(self.state(task_id), model.WAITING)

    def test_launching_cannot_be_cancelled_until_it_is_settled(self):
        task_id = self.add_task()
        self.store.claim_launch(self.store.task(task_id), None)
        with self.assertRaises(Conflict):
            self.store.check_cancel(task_id)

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
