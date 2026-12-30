import contextlib
import fcntl
import io
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from support import LIMIT, SCRIPTS, FakeRex, StoreCase, eventually

from rexhlib import logs, prompt, verify
from rexhlib.engine import Engine
from rexhlib.store import Store

def is_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


class VerifyCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.store.now = time.time
        for name, value in (("POLL_SECONDS", 0.02), ("TERMINATE_SECONDS", 0.3)):
            patch = mock.patch.object(verify, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def request(self, command, **options):
        task_id = self.add_task(verify=command, edits=False, **options)
        self.launch(task_id)
        self.import_report(task_id)
        self.store.finish_turn(self.store.task(task_id))
        return self.store.current_verification(self.store.task(task_id))["id"]

    def run_here(self, verification_id):
        verify.Runner(self.store, verification_id).run()
        return self.store.verification(verification_id)

    def run_aside(self, verification_id):
        def work():
            store = Store(self.store.home)
            verify.Runner(store, verification_id).run()
            store.close()

        thread = threading.Thread(target=work)
        thread.start()
        self.addCleanup(thread.join)
        return thread

    def pid_from(self, name):
        path = Path(self.repo) / name
        return int(eventually(lambda: path.exists() and path.read_text().strip()))


class Results(VerifyCase):
    def test_records_exit_code_and_output_from_the_task_folder(self):
        result = self.run_here(self.request("pwd; echo だめ >&2; exit 3"))
        self.assertEqual((result["exit_code"], result["timed_out"]), (3, 0))
        self.assertEqual(Path(result["log_path"]).read_text().split(), [self.repo, "だめ"])

    def test_success(self):
        self.assertEqual(self.run_here(self.request("true"))["exit_code"], 0)

    def test_a_missing_folder_is_a_failure(self):
        verification_id = self.request("true", workspace=str(self.root / "gone"))
        self.assertEqual(self.run_here(verification_id)["exit_code"], 127)

    def test_only_one_runner_takes_a_verification(self):
        verification_id = self.request("echo x >> count")
        for thread in [self.run_aside(verification_id) for _ in range(4)]:
            thread.join()
        self.assertEqual((Path(self.repo) / "count").read_text(), "x\n")

    def test_leftover_background_processes_are_stopped(self):
        self.run_here(self.request("sleep 100 & echo $! > pid"))
        pid = self.pid_from("pid")
        eventually(lambda: not is_alive(pid))


class BigLogs(VerifyCase):
    WRITE = "yes 0123456789 | head -n 100; echo 最後; exit 3"

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(logs, "KEEP_BYTES", 300)
        patch.start()
        self.addCleanup(patch.stop)

    def test_only_the_end_is_left_when_the_result_is_recorded(self):
        finish, sizes = Store.finish_verification, []

        def measure(store, verification_id, *result):
            sizes.append(Path(store.verification(verification_id)["log_path"]).stat().st_size)
            finish(store, verification_id, *result)

        with mock.patch.object(Store, "finish_verification", measure):
            result = self.run_here(self.request(self.WRITE))
        self.assertEqual((result["exit_code"], len(sizes)), (3, 1))
        self.assertLessEqual(sizes[0], 300)
        self.assertTrue(prompt.log_tail(result["log_path"]).endswith("0123456789\n最後"))

    def test_a_failure_to_cut_keeps_the_result_and_the_log(self):
        verification_id = self.request(self.WRITE)
        log = Path(self.store.verification(verification_id)["log_path"])
        Path(f"{log}.tmp").mkdir()
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            result = self.run_here(verification_id)
        self.assertEqual((result["exit_code"], result["timed_out"]), (3, 0))
        self.assertIsNotNone(result["finished_at"])
        self.assertGreater(log.stat().st_size, 300)
        self.assertIn(str(log), errors.getvalue())


class Timeouts(VerifyCase):
    def test_timeout_stops_grandchildren(self):
        command = "sh -c 'trap \"\" TERM; echo $$ > stubborn; while :; do sleep 0.05; done' & sleep 100"
        result = self.run_here(self.request(command, verify_timeout=0.4))
        self.assertEqual((result["exit_code"], result["timed_out"]), (None, 1))
        self.assertFalse(is_alive(self.pid_from("stubborn")))

    def test_timeout_stops_a_grandchild_in_its_own_session(self):
        script = "import os,time; os.setsid(); open('own','w').write(str(os.getpid())); time.sleep(100)"
        command = f"{sys.executable} -c \"import subprocess,sys; subprocess.run([sys.executable,'-c',\\\"{script}\\\"])\""
        self.run_here(self.request(command, verify_timeout=1.5))
        pid = self.pid_from("own")
        eventually(lambda: not is_alive(pid))

    def test_waiting_for_the_machine_does_not_count(self):
        verification_id = self.request("true", verify_timeout=0.2)
        with open(self.store.home / "locks" / "verify.lock", "a") as busy:
            fcntl.flock(busy, fcntl.LOCK_EX)
            thread = self.run_aside(verification_id)
            time.sleep(0.6)
            self.assertIsNone(self.store.verification(verification_id)["started_at"])
        thread.join()
        self.assertEqual(self.store.verification(verification_id)["exit_code"], 0)


class OneAtATime(VerifyCase):
    def test_verifications_of_different_runs_do_not_overlap(self):
        command = "echo start >> order; sleep 0.1; echo end >> order"
        requests = [self.request(command, run_id=self.add_run()) for _ in range(4)]
        for thread in [self.run_aside(verification_id) for verification_id in requests]:
            thread.join()
        self.assertEqual((Path(self.repo) / "order").read_text().split(), ["start", "end"] * 4)


class Interruptions(VerifyCase):
    def test_cancel_stops_the_command(self):
        verification_id = self.request("echo $$ > pid; exec sleep 100")
        thread = self.run_aside(verification_id)
        pid = self.pid_from("pid")
        self.store.cancel(self.store.verification(verification_id)["task_id"])
        thread.join(LIMIT)
        self.assertFalse(is_alive(pid))
        self.assertIsNotNone(self.store.verification(verification_id)["finished_at"])

    def test_a_cancelled_task_keeps_the_folder_until_its_command_stopped(self):
        task_id = self.add_task("editor", verify="true")
        following = self.add_task("following")
        self.launch(task_id)
        self.import_report(task_id)
        self.store.finish_turn(self.store.task(task_id))
        verification_id = self.store.current_verification(self.store.task(task_id))["id"]
        self.store.claim_verification(verification_id, 1)
        self.store.cancel(task_id)
        self.close_tab(task_id)
        self.assertTrue(self.store.folder_holders(self.store.task(following)))
        self.store.finish_verification(verification_id, None)
        self.assertFalse(self.store.folder_holders(self.store.task(following)))


class KilledRunner(VerifyCase):
    KILL = """
import os, signal, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from rexhlib import verify
from rexhlib.store import Store
record = Store.start_verification
def die(*args):
    if sys.argv[4] == "after":
        record(*args)
    time.sleep(0.3)
    os.kill(os.getpid(), signal.SIGKILL)
Store.start_verification = die
verify.Runner(Store(Path(sys.argv[2])), int(sys.argv[3])).run()
"""

    def test_nothing_runs_when_the_runner_dies_before_the_command_is_let_go(self):
        for moment in ("before", "after"):
            with self.subTest(moment):
                verification_id = self.request("echo $$ > began; exec sleep 100")
                argv = [sys.executable, "-c", self.KILL, str(SCRIPTS), str(self.store.home), str(verification_id), moment]
                self.addCleanup(self.stop_leftover)
                self.assertEqual(subprocess.run(argv).returncode, -signal.SIGKILL)
                self.assertFalse((Path(self.repo) / "began").exists())
                self.assertEqual(self.store.verification(verification_id)["command"] is None, moment == "before")
                self.store.finish_verification(verification_id, None)

    def stop_leftover(self):
        began = Path(self.repo) / "began"
        if began.exists() and is_alive(int(began.read_text())):
            os.kill(int(began.read_text()), signal.SIGKILL)

    def test_a_command_that_cannot_be_identified_is_not_run(self):
        verification_id = self.request("touch began; exec sleep 100")
        with mock.patch.object(verify, "_processes", lambda: []), self.assertRaises(RuntimeError):
            self.run_here(verification_id)
        self.assertFalse((Path(self.repo) / "began").exists())

    def test_the_command_is_stopped_before_its_runner_is_replaced(self):
        engine = Engine(self.store, FakeRex(), self.run_id, spawn=lambda *_: None)
        verification_id = self.request("echo $$ > began; exec sleep 100")
        self.addCleanup(self.stop_leftover)
        verify.spawn(self.store.home, verification_id)
        pid = self.pid_from("began")
        os.kill(self.store.verification(verification_id)["pid"], signal.SIGKILL)
        eventually(lambda: not verify.is_running(self.store.home, verification_id))
        engine.tick()
        self.assertIsNone(self.store.verification(verification_id)["pid"])
        self.store.cancel(self.store.verification(verification_id)["task_id"])
        engine.tick()
        eventually(lambda: not is_alive(pid))


class Detached(VerifyCase):
    def test_goes_on_after_the_process_that_started_it_is_killed(self):
        verification_id = self.request("sleep 0.5; echo $PPID > parent; exit 4")
        starter = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys,time; from pathlib import Path; sys.path.insert(0, sys.argv[1]);"
                "from rexhlib import verify; verify.spawn(Path(sys.argv[2]), int(sys.argv[3]));"
                "print('started', flush=True); time.sleep(100)",
                str(SCRIPTS),
                str(self.store.home),
                str(verification_id),
            ],
            stdout=subprocess.PIPE,
            start_new_session=True,
        )
        starter.stdout.readline()
        eventually(lambda: self.store.verification(verification_id)["pid"])
        self.assertTrue(verify.is_running(self.store.home, verification_id))
        os.killpg(starter.pid, signal.SIGKILL)
        starter.wait()
        starter.stdout.close()
        result = eventually(lambda: (row := self.store.verification(verification_id))["finished_at"] and row)
        self.assertEqual(result["exit_code"], 4)
        eventually(lambda: not verify.is_running(self.store.home, verification_id))

    def test_a_killed_runner_is_noticed_and_its_command_is_stopped_before_the_next(self):
        lost = self.request("echo $$ > lost; exec sleep 100")
        verify.spawn(self.store.home, lost)
        command_pid = self.pid_from("lost")
        eventually(lambda: self.store.verification(lost)["command"])
        os.kill(self.store.verification(lost)["pid"], signal.SIGKILL)
        eventually(lambda: not verify.is_running(self.store.home, lost))
        self.assertTrue(is_alive(command_pid))
        self.run_here(self.request("true"))
        eventually(lambda: not is_alive(command_pid))

    def test_an_unrelated_process_with_a_recycled_pid_is_not_stopped(self):
        bystander = subprocess.Popen(["sleep", "100"], start_new_session=True)
        self.addCleanup(bystander.wait)
        self.addCleanup(bystander.kill)
        verify.stop_command(f"{bystander.pid} Thu Jan  1 00:00:00 1970")
        with self.assertRaises(subprocess.TimeoutExpired):
            bystander.wait(timeout=0.5)


if __name__ == "__main__":
    unittest.main()
