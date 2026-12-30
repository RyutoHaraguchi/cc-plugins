import json
import os
import unittest
from unittest import mock

from support import Crash, EngineCase

from rexhlib import inbox, model
from rexhlib.engine import close_worker

SECRET = '{"kind": "done", "body": "外のファイル"}'


class InboxCase(EngineCase):
    def setUp(self):
        super().setUp()
        self.task_id = self.add_task(verify="make test")
        self.drive()
        self.work(self.task_id)

    def _crash(self, *_):
        raise Crash

    def drop(self, name, data):
        path = self.inbox(self.task_id) / name
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        return path

    def bodies(self):
        return [row["body"] for row in self.store.reports(self.task_id)]


class Untrusted(InboxCase):
    def assert_set_aside(self):
        self.drive()
        self.assertEqual(self.bodies(), [])
        self.assertEqual(self.deliver(), [(self.task_id, model.REPORT_REJECTED)])
        self.assertEqual(os.listdir(self.inbox(self.task_id)), [])
        self.assertEqual(self.state(self.task_id), model.RUNNING)
        self.drive(3)
        self.assertEqual(self.notices(), [])

    def test_malformed_contents_are_set_aside_with_one_notice(self):
        cases = {
            "not json": "{",
            "not utf-8": b'{"kind": "done", "body": "\xff"}',
            "not an object": "[]",
            "missing key": '{"kind": "done"}',
            "extra key": '{"kind": "done", "body": "x", "task": "t1", "attempt": 9}',
            "unknown kind": '{"kind": "approve", "body": "x"}',
            "kind of another type": '{"kind": ["done"], "body": "x"}',
            "body of another type": '{"kind": "done", "body": 1}',
            "empty body": '{"kind": "done", "body": " \\u001b[0m "}',
            "lone surrogate": '{"kind": "done", "body": "\\ud800"}',
            "deep nesting": "[" * 200_000,
            "too large": json.dumps({"kind": "done", "body": "x" * inbox.MAX_BYTES}),
        }
        for name, data in cases.items():
            with self.subTest(name):
                self.drop(f"{name}.json", data)
                self.assert_set_aside()
        self.assertEqual(len(list((self.store.home / "rejected").iterdir())), len(cases))

    def test_links_are_not_followed(self):
        outside = self.root / "outside.json"
        outside.write_text(SECRET)
        (self.inbox(self.task_id) / "link.json").symlink_to(outside)
        self.assert_set_aside()
        self.assertEqual(outside.read_text(), SECRET)

    def test_removing_a_report_does_not_follow_a_folder_replaced_meanwhile(self):
        outside, moved = self.root / "outside", self.root / "moved"
        outside.mkdir()
        self.drop("good.json", SECRET)
        self.drop("bad.json", "{")
        for name in ("good.json", "bad.json"):
            (outside / name).write_text("残す")
        entries = list(inbox.read(self.store.home, self.task_id, 1))
        self.inbox(self.task_id).rename(moved)
        self.inbox(self.task_id).symlink_to(outside)
        for entry in entries:
            inbox.discard(self.store.home, self.task_id, 1, entry)
        self.assertEqual(sorted(entry.name for entry in entries), ["bad.json", "good.json"])
        self.assertEqual(sorted(os.listdir(outside)), ["bad.json", "good.json"])

    def test_pipes_and_folders_do_not_block(self):
        os.mkfifo(self.inbox(self.task_id) / "pipe.json")
        self.assert_set_aside()
        (self.inbox(self.task_id) / "folder.json").mkdir()
        self.assert_set_aside()

    def test_an_entry_that_cannot_be_moved_is_reported_only_once(self):
        (self.inbox(self.task_id) / "stuck.json").mkdir()
        (self.inbox(self.task_id) / "stuck.json").chmod(0)
        self.addCleanup(lambda: [path.chmod(0o700) for path in self.store.home.glob("*/*") if path.is_dir()])
        self.drive(3)
        self.assertEqual(self.deliver(), [(self.task_id, model.REPORT_REJECTED)])
        self.drive(3)
        self.assertEqual(self.notices(), [])

    def test_many_bad_files_make_one_notice_and_good_reports_still_arrive(self):
        for number in range(50):
            self.drop(f"0{number}.json", "{")
        self.report(self.task_id)
        self.drive()
        self.assertEqual(self.notices(), [(self.task_id, model.REPORT_REJECTED)])
        self.assertEqual(self.bodies(), ["報告"])

    def test_task_and_attempt_come_from_the_folder(self):
        other = self.add_task("other", edits=False)
        self.drive()
        self.report(self.task_id)
        self.drive()
        self.assertEqual((len(self.store.reports(self.task_id)), len(self.store.reports(other))), (1, 0))

    def test_unfinished_files_are_left_alone(self):
        path = self.drop(".partial.json", '{"kind": "done"')
        self.drive()
        self.assertEqual((self.notices(), path.exists()), ([], True))

    def test_terminal_escapes_are_removed(self):
        self.report(self.task_id, "ask", "\x1b[31m赤\x1b[0m\x07\n\tどちら?")
        self.drive()
        self.assertEqual(self.bodies(), ["赤\n\tどちら?"])

    def test_names_that_could_leave_the_inbox_are_refused(self):
        for task_id, attempt in (("../t1", 1), ("a/b", 1), ("", 1), ("t1", 0), ("t1", -1), ("t1\n", 1)):
            with self.subTest(task_id=task_id, attempt=attempt), self.assertRaises(inbox.InvalidTask):
                inbox.folder(self.store.home, task_id, attempt)


class Import(InboxCase):
    def test_reports_wait_for_the_next_start(self):
        self.report(self.task_id)
        self.tab(self.task_id).state = model.QUIET
        self.clock.sleep(3600)
        self.engine = self.start_engine()
        self.drive(8)
        self.assertEqual(self.state(self.task_id), model.DONE)

    def test_crash_between_commit_and_removal_imports_once(self):
        self.report(self.task_id, "ask", "どちら?")
        self.drop("bad.json", "{")
        original, inbox.discard = inbox.discard, self._crash
        try:
            for _ in range(2):
                with self.assertRaises(Crash):
                    self.engine.tick()
        finally:
            inbox.discard = original
        self.assertEqual(len(os.listdir(self.inbox(self.task_id))), 2)
        self.engine = self.start_engine()
        self.drive(3)
        self.assertEqual(self.bodies(), ["どちら?"])
        self.assertEqual(sorted(kind for _, kind in self.notices()), [model.ASK, model.REPORT_REJECTED])
        self.assertEqual(os.listdir(self.inbox(self.task_id)), [])

    def test_the_last_report_of_a_turn_decides(self):
        self.report(self.task_id)
        self.report(self.task_id, "fail", "やはり無理")
        self.drive()
        self.assertEqual(self.state(self.task_id), (model.ATTENTION, model.FAILED))


class Lifetime(InboxCase):
    def assert_closed(self, attempt=1):
        with self.assertRaises(inbox.Closed):
            inbox.write(self.store.home, self.task_id, attempt, "done", "x")

    def test_completion_removes_the_inbox(self):
        self.complete(self.task_id)
        self.assertEqual(self.state(self.task_id), model.DONE)
        self.assert_closed()

    def test_retry_accepts_only_the_new_attempt(self):
        self.report(self.task_id, "fail", "x")
        self.drive()
        close_worker(self.store, self.rex, self.store.task(self.task_id))
        self.assert_closed()
        self.store.retry(self.store.task(self.task_id), None)
        self.assert_closed(2)
        self.drive()
        self.assert_closed()
        self.report(self.task_id)
        self.assertEqual(len(os.listdir(self.inbox(self.task_id))), 1)

    def test_a_report_survives_a_crash_while_the_inbox_is_being_removed(self):
        for function in ("read", "discard", "remove"):
            with self.subTest(function):
                task_id = self.add_task(edits=False)
                self.drive()
                self.report(task_id, "fail", "壊した")
                self.store.cancel(task_id)
                with mock.patch.object(inbox, function, self._crash), self.assertRaises(Crash):
                    close_worker(self.store, self.rex, self.store.task(task_id))
                with self.assertRaises(inbox.Closed):
                    self.report(task_id, "done", "遅い")
                self.engine = self.start_engine()
                self.drive(2)
                self.assertEqual([row["body"] for row in self.store.reports(task_id)], ["壊した"])
                self.assertEqual(self.deliver(), [(task_id, model.REPORT_LATE)])
        self.assertEqual(os.listdir(self.store.home / "inbox"), [f"{self.task_id}-1"])

    def test_removal_leaves_nothing_and_does_not_follow_a_replaced_folder(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "kept").write_text("x")
        folder = self.inbox(self.task_id)
        folder.rmdir()
        folder.symlink_to(outside)
        self.assertEqual(list(inbox.read(self.store.home, self.task_id, 1)), [])
        for _ in range(2):
            close_worker(self.store, self.rex, self.store.task(self.task_id))
        self.assertEqual(os.listdir(outside), ["kept"])
        self.assertEqual(os.listdir(self.store.home / "inbox"), [])


class WritableFolders(EngineCase):
    def test_codex_may_write_only_to_its_own_inbox(self):
        task_id = self.add_task(agent="codex", edits=False)
        self.drive()
        command = self.tab(task_id).command
        self.assertEqual(command.count("--add-dir"), 1)
        self.assertEqual(command[command.index("--add-dir") + 1], str(self.inbox(task_id)))
        self.assertEqual(list(self.inbox(task_id).iterdir()), [])
        self.assertTrue((self.store.home / "prompts" / f"{task_id}-1.md").is_file())


if __name__ == "__main__":
    unittest.main()
