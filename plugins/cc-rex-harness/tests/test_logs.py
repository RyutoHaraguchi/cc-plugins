import fcntl
import os
import shutil
import threading
import unittest
from pathlib import Path
from unittest import mock

from test_cli import CliCase

from rexhlib import logs, model, verify
from rexhlib.engine import Engine
from rexhlib.store import Store

DAY = 86400
TEN_MB = 10 * 1024 * 1024
SMALL = 300


def numbered(size):
    return b"".join(b"%09d\n" % number for number in range(size // 10 + 1))[-size:]


class LogsCase(CliCase):
    def setUp(self):
        super().setUp()
        self.idle_run = self.add_run()

    def keep(self, size):
        patch = mock.patch.object(logs, "KEEP_BYTES", size)
        patch.start()
        self.addCleanup(patch.stop)

    def configure(self, text):
        (self.store.home / "config.json").write_text(text)

    def start(self, content=b"output\n", run=None):
        task_id = self.add_task(verify="true", edits=False, run_id=run)
        self.launch(task_id)
        self.import_report(task_id)
        self.store.finish_turn(self.store.task(task_id))
        verification = self.store.current_verification(self.store.task(task_id))
        self.store.claim_verification(verification["id"], 1)
        Path(verification["log_path"]).write_bytes(content)
        return task_id, verification["id"], Path(verification["log_path"])

    def finish(self, content=b"output\n", state=model.DONE, run=None):
        task_id, verification_id, log = self.start(content, run)
        self.store.finish_verification(verification_id, 0 if state == model.DONE else 1)
        task = self.store.task(task_id)
        if state == model.CANCELLED:
            self.store.cancel(task_id)
        elif state == model.ATTENTION:
            self.store.raise_attention(task, model.VERIFY_FAILED, "だめ")
        else:
            self.store.settle_verification(task, None if state == model.DONE else "だめ")
        self.assertEqual(self.store.task(task_id)["state"], state)
        return task_id, log

    def clean(self, warnings=0):
        result = self.ok("wait", "--run", self.idle_run)
        self.assertEqual(result["outcome"], "stalled")
        self.assertEqual(len(self.err.splitlines()), warnings, self.err)
        self.assertTrue(all(line.startswith("rexh: ") for line in self.err.splitlines()), self.err)

    def shown(self, task_id):
        (row,) = self.ok("show", task_id)["verifications"]
        code, text = self.rexh("show", task_id)
        self.assertEqual(code, 0)
        (line,) = [line for line in text.splitlines() if line.startswith("  検証（")]
        return row["log"], row["log_path"], line


class KeepingPeriod(LogsCase):
    def test_a_log_is_removed_exactly_at_30_days(self):
        _, log = self.finish()
        self.clock.time += 30 * DAY - 1
        self.clean()
        self.assertTrue(log.exists())
        self.clock.time += 1
        self.clean()
        self.assertFalse(log.exists())

    def test_the_period_starts_when_the_verification_ends(self):
        task_id, verification_id, log = self.start()
        self.clock.time += 30 * DAY
        self.store.finish_verification(verification_id, 0)
        self.store.settle_verification(self.store.task(task_id), None)
        self.clean()
        self.assertTrue(log.exists())

    def test_only_tasks_that_are_over_lose_their_logs(self):
        for state, kept in (
            (model.RUNNING, True),
            (model.ATTENTION, True),
            (model.DONE, False),
            (model.CANCELLED, False),
        ):
            with self.subTest(state):
                _, log = self.finish(state=state)
                self.clock.time += 100 * DAY
                self.clean()
                self.assertEqual(log.exists(), kept)

    def test_the_period_can_be_changed(self):
        self.configure('{"keep_logs_days": 3}')
        _, log = self.finish()
        self.clock.time += 3 * DAY - 1
        self.clean()
        self.assertTrue(log.exists())
        self.clock.time += 1
        self.clean()
        self.assertFalse(log.exists())

    def test_a_config_without_the_key_means_30_days(self):
        self.configure('{"default_style": "none"}')
        _, log = self.finish()
        self.clock.time += 30 * DAY
        self.clean()
        self.assertFalse(log.exists())

    def test_zero_keeps_old_logs_but_still_truncates(self):
        self.keep(SMALL)
        self.configure('{"keep_logs_days": 0}')
        _, old = self.finish()
        _, big = self.finish(numbered(1000))
        self.clock.time += 1000 * DAY
        self.clean()
        self.assertEqual(old.read_bytes(), b"output\n")
        self.assertLessEqual(big.stat().st_size, SMALL)

    def test_a_huge_period_removes_nothing(self):
        self.configure('{"keep_logs_days": 1' + "0" * 400 + "}")
        _, log = self.finish()
        self.clock.time += 1000 * DAY
        self.clean()
        self.assertTrue(log.exists())

    def test_an_invalid_setting_warns_and_removes_nothing_by_age(self):
        self.keep(SMALL)
        values = ("-1", "true", "false", "30.0", '"30"', "null", "[30]")
        texts = [f'{{"keep_logs_days": {value}}}' for value in values]
        for text in (*texts, "{", "[]", "\udcff"):
            with self.subTest(text):
                (self.store.home / "config.json").write_bytes(text.encode("utf-8", "surrogateescape"))
                _, old = self.finish()
                _, big = self.finish(numbered(1000))
                self.clock.time += 1000 * DAY
                self.clean(warnings=1)
                self.assertIn("config.json", self.err)
                self.assertTrue(old.exists())
                self.assertLessEqual(big.stat().st_size, SMALL)


class Size(LogsCase):
    def test_10mb_is_left_alone_and_one_byte_more_is_cut_to_its_end(self):
        exact, over = numbered(TEN_MB), numbered(TEN_MB + 1)
        _, kept = self.finish(exact)
        _, cut = self.finish(over)
        self.clean()
        self.assertTrue(kept.read_bytes() == exact)
        first, rest = cut.read_bytes().split(b"\n", 1)
        self.assertIn("省略", first.decode())
        self.assertTrue(over.endswith(rest))
        self.assertLessEqual(cut.stat().st_size, TEN_MB)
        self.assertGreater(len(rest), TEN_MB - SMALL)

    def test_a_truncated_log_is_not_cut_again(self):
        self.keep(SMALL)
        _, log = self.finish(numbered(1000))
        self.clean()
        before, inode = log.read_bytes(), log.stat().st_ino
        self.clean()
        self.assertEqual((log.read_bytes(), log.stat().st_ino), (before, inode))

    def test_logs_of_unfinished_tasks_are_cut_too(self):
        self.keep(SMALL)
        _, log = self.finish(numbered(1000), state=model.ATTENTION)
        self.clean()
        self.assertLessEqual(log.stat().st_size, SMALL)

    def test_the_log_of_a_running_verification_is_untouched(self):
        self.keep(SMALL)
        _, verification_id, log = self.start(numbered(1000))
        leftover = Path(f"{log}.tmp")
        leftover.write_bytes(b"x")
        with open(self.store.home / "locks" / f"verification-{verification_id}.lock", "a") as alive:
            fcntl.flock(alive, fcntl.LOCK_EX)
            self.clock.time += 100 * DAY
            self.clean()
        self.assertEqual((log.read_bytes(), leftover.read_bytes()), (numbered(1000), b"x"))

    def test_the_log_of_a_killed_runner_is_cut_by_the_wait_after_it_was_noticed(self):
        self.keep(SMALL)
        task_id, _, log = self.start(numbered(1000))
        self.store.cancel(task_id)
        self.clean()
        self.clean()
        self.assertLessEqual(log.stat().st_size, SMALL)


class Interrupted(LogsCase):
    def test_a_leftover_temporary_file_is_removed_with_or_without_its_log(self):
        for age in (0, 30 * DAY):
            with self.subTest(age):
                _, log = self.finish()
                leftover = Path(f"{log}.tmp")
                leftover.write_bytes(b"half")
                self.clock.time += age
                self.clean()
                self.assertEqual((log.exists(), leftover.exists()), (age == 0, False))

    def test_a_removal_that_was_not_recorded_is_recorded_by_the_next_wait(self):
        task_id, log = self.finish()
        self.clock.time += 30 * DAY
        log.unlink()
        self.assertEqual(self.shown(task_id)[0], "missing")
        self.clean()
        self.assertEqual(self.shown(task_id)[0], "expired")

    def test_a_log_that_cannot_be_removed_is_a_warning_and_the_rest_goes_on(self):
        stuck_task, stuck = self.finish()
        _, other = self.finish()
        stuck.unlink()
        stuck.mkdir()
        self.clock.time += 30 * DAY
        self.clean(warnings=1)
        self.assertIn(str(stuck), self.err)
        self.assertFalse(other.exists())
        self.assertNotEqual(self.shown(stuck_task)[0], "expired")
        stuck.rmdir()
        self.clean()
        self.assertEqual(self.shown(stuck_task)[0], "expired")

    def test_a_log_that_cannot_be_cut_is_a_warning_and_stays_whole(self):
        self.keep(SMALL)
        _, log = self.finish(numbered(1000))
        Path(f"{log}.tmp").mkdir()
        self.clean(warnings=1)
        self.assertEqual(log.read_bytes(), numbered(1000))

    def test_a_cleanup_lock_that_cannot_be_opened_is_a_warning_and_the_wait_goes_on(self):
        _, log = self.finish()
        self.clock.time += 30 * DAY
        lock = self.store.home / "locks" / "cleanup.lock"
        lock.mkdir()
        self.clean(warnings=1)
        self.assertIn(str(lock), self.err)
        self.assertTrue(log.exists())
        lock.rmdir()
        self.clean()
        self.assertFalse(log.exists())


class Together(LogsCase):
    def test_simultaneous_cleanings_have_no_errors_or_warnings(self):
        self.keep(SMALL)
        for _ in range(5):
            old = [self.finish()[1] for _ in range(10)]
            self.clock.time += 30 * DAY
            big = [self.finish(numbered(1000))[1] for _ in range(10)]
            barrier, results = threading.Barrier(4), []

            def work(barrier=barrier, results=results):
                store = Store(self.store.home, now=self.clock.now)
                barrier.wait()
                try:
                    results.append(logs.clean(store))
                except Exception as error:
                    results.append(error)
                finally:
                    store.close()

            threads = [threading.Thread(target=work) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(results, [[]] * 4)
            self.assertFalse(any(log.exists() for log in old))
            self.assertTrue(all(log.stat().st_size <= SMALL for log in big))

    def test_a_wait_does_not_wait_for_another_cleaning(self):
        _, log = self.finish()
        self.clock.time += 30 * DAY
        with open(self.store.home / "locks" / "cleanup.lock", "a") as busy:
            fcntl.flock(busy, fcntl.LOCK_EX)
            self.clean()
            self.assertTrue(log.exists())
        self.clean()
        self.assertFalse(log.exists())


class Scope(LogsCase):
    def test_a_copied_ledger_cleans_its_own_logs_only(self):
        self.keep(SMALL)
        task_id, old = self.finish()
        _, big = self.finish(numbered(1000), state=model.ATTENTION)
        moved = self.root / "moved"
        shutil.copytree(self.store.home, moved)
        self.clock.time += 30 * DAY
        with mock.patch.dict(os.environ, {"REXH_HOME": str(moved)}):
            self.assertEqual(self.shown(task_id)[:2], ("complete", str(moved / "logs" / old.name)))
            self.clean()
            self.assertEqual(self.shown(task_id)[0], "expired")
        self.assertEqual((old.read_bytes(), big.read_bytes()), (b"output\n", numbered(1000)))
        self.assertFalse((moved / "logs" / old.name).exists())
        self.assertLessEqual((moved / "logs" / big.name).stat().st_size, SMALL)

    def test_a_copied_ledger_writes_and_quotes_its_own_log(self):
        task_id = self.add_task(verify="echo 新しい場所; exit 3", edits=False)
        self.launch(task_id)
        self.import_report(task_id)
        self.store.finish_turn(self.store.task(task_id))
        verification = self.store.current_verification(self.store.task(task_id))
        moved = self.root / "moved"
        shutil.copytree(self.store.home, moved)
        store = Store(moved, now=self.clock.now)
        self.addCleanup(store.close)
        verify.Runner(store, verification["id"]).run()
        Engine(store, self.rex, self.run_id, clock=self.clock).tick()
        (sent,) = store.inputs(task_id)
        self.assertIn("> 新しい場所", sent["body"])
        self.assertIn(str(moved / "logs"), sent["body"])
        self.assertFalse(Path(verification["log_path"]).exists())

    def test_nothing_else_changes(self):
        self.keep(SMALL)
        task_id, log = self.finish()
        for name in (f"prompts/{task_id}-1.md", "logs/verify-runner.log", "logs/other.log", "rejected/x"):
            (self.store.home / name).write_bytes(numbered(1000))
        self.clock.time += 100 * DAY
        ignored = ("ledger.db", "ledger.db-wal", "ledger.db-shm", "cleanup.lock", f"wait-{self.idle_run}.lock")

        def files():
            found = (path for path in self.store.home.rglob("*") if path.is_file() and path.name not in ignored)
            return {path: path.read_bytes() for path in found}

        def ledger():
            data = self.ok("show", task_id)
            for row in data["verifications"]:
                del row["log"], row["log_path"]
            return data

        before, rows = files(), ledger()
        self.clean()
        self.clean()
        del before[log]
        self.assertEqual((files(), ledger()), (before, rows))


class Shown(LogsCase):
    def test_what_is_left_of_the_log(self):
        self.keep(SMALL)
        expired, _ = self.finish()
        self.clock.time += 30 * DAY
        complete, whole = self.finish()
        truncated, cut = self.finish(numbered(1000))
        missing, gone = self.finish()
        gone.unlink()
        self.clean()
        for task_id, state, path, words in (
            (complete, "complete", str(whole), str(whole)),
            (truncated, "truncated", str(cut), "末尾の 10MB"),
            (expired, "expired", None, "保存期間"),
            (missing, "missing", str(gone), "見つからない"),
        ):
            with self.subTest(state):
                shown_state, shown_path, line = self.shown(task_id)
                self.assertEqual((shown_state, shown_path), (state, path))
                self.assertIn(words, line)
                self.assertIn(path or "", line)
        self.assertTrue(self.shown(complete)[2].endswith(str(whole)))

    def test_a_running_verification_shows_its_path(self):
        task_id, _, log = self.start()
        state, path, line = self.shown(task_id)
        self.assertEqual((state, path), (None, str(log)))
        self.assertTrue(line.endswith(f"実行中）: {log}"))

    def test_an_unreadable_log_does_not_break_show(self):
        task_id, log = self.finish()
        log.unlink()
        log.mkdir()
        self.assertEqual(self.shown(task_id)[:2], (None, str(log)))


if __name__ == "__main__":
    unittest.main()
