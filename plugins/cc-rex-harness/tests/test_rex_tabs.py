import ast
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from support import SCRIPTS

from rexhlib import model
from rexhlib.rexio import Rex
from rexhlib.store import Store

REXH = str(SCRIPTS / "rexh")
AGENT = str(Path(__file__).resolve().parent / "fake_agent.py")
WORKING = ["status", "working"]
RESTING = ["status", "done"]


def turn(*steps):
    return [WORKING, ["sleep", 1.5], *steps, RESTING]


@unittest.skipUnless(os.environ.get("REXH_REX_TESTS") == "1", "REXH_REX_TESTS=1 のときだけ実際の rex のタブを使う")
class RexTabs(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.home = self.root / "home"
        self.repo = self.root / "my repo"
        self.repo.mkdir()
        for command in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "first"]):
            self.git(*command)
        self.environment = {
            **os.environ,
            "REXH_HOME": str(self.home),
            "REXH_AGENT_CMD_CLAUDE": AGENT,
            "REXH_AGENT_CMD_CODEX": AGENT,
        }
        self.addCleanup(self.close_own_tabs)
        self.run_id = self.ok("run", "create", "--name", "接続テスト", "--cwd", str(self.repo))["run"]

    def git(self, *args):
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(["git", "-C", str(self.repo), *identity, *args], check=True, capture_output=True)

    def close_own_tabs(self):
        for tab in self.open_tabs():
            Rex().close(tab)

    def open_tabs(self):
        store, rex, found = Store(self.home), Rex(), []
        for run in store.runs():
            for task in store.tasks(run["id"]):
                for attempt in store.attempts(task["id"]):
                    block_id = rex.find(model.worker_label(task["id"], attempt["n"]))
                    if block_id:
                        found.append(block_id)
        store.close()
        return found

    def command(self, *argv):
        return [sys.executable, REXH, *argv, "--json"]

    def ok(self, *argv):
        result = subprocess.run(self.command(*argv), env=self.environment, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def add(self, name, scripts, *options):
        spec = "SCRIPT " + json.dumps(scripts if isinstance(scripts, dict) else {"1": scripts})
        agent = () if "--agent" in options else ("--agent", "claude")
        return self.ok("task", "add", "--run", self.run_id, "--name", name, "--spec", spec, *agent, *options)["id"]

    def wait(self):
        return self.ok("wait", "--run", self.run_id)

    def notices(self):
        return [(notice["task"], notice["kind"]) for notice in self.wait()["notices"]]

    def state(self, task_id):
        return self.ok("show", task_id)["state"]

    def eventually(self, check, seconds=30):
        limit = time.monotonic() + seconds
        while time.monotonic() < limit:
            if check():
                return
            time.sleep(0.1)
        self.fail("時間内に条件が成り立たなかった")

    def test_verified_task_starts_its_dependent_and_closes_the_tabs(self):
        first = self.add(
            "first", turn(["append", "a", "1"], ["report", "done", "a を書いた\n2 行目"]), "--verify", "test -f a"
        )
        second = self.add(
            "second",
            turn(["shell", "test -f a"], ["append", "b", "1"], ["report", "done", "b を書いた"]),
            *("--after", first, "--agent", "codex", "--verify", "test -f a && test -f b"),
        )
        outcome = self.wait()
        self.assertEqual((outcome["outcome"], outcome["notices"]), ("all_done", []))
        self.assertEqual([task["last_report"]["body"] for task in outcome["tasks"]], ["a を書いた\n2 行目", "b を書いた"])
        self.assertEqual([self.state(first), self.state(second)], [model.DONE, model.DONE])
        self.assertEqual(self.open_tabs(), [])
        self.assertEqual(os.listdir(self.home / "inbox"), [])

    def test_question_answer_rejection_and_approval(self):
        script = [
            *turn(["report", "ask", "どちら?"]),
            ["read", "received"],
            *turn(["report", "done", "一回目"]),
            ["read", "received"],
            *turn(["report", "done", "二回目"]),
        ]
        task_id = self.add("asking", script)
        self.assertEqual(self.notices(), [(task_id, "ask")])
        self.ok("answer", task_id, "左\n\n理由: `a` と $b と \"c\"")
        self.assertEqual(self.notices(), [(task_id, "approval")])
        self.ok("reject", task_id, "見出しがない")
        self.assertEqual(self.notices(), [(task_id, "approval")])
        self.ok("approve", task_id)
        self.assertEqual(self.wait()["outcome"], "all_done")
        messages = (self.repo / "received").read_text().split("\n====\n")
        self.assertEqual(len(messages), 3)
        self.assertIn("左\n\n理由: `a` と $b と \"c\"", messages[0])
        self.assertIn("見出しがない", messages[1])

    def test_failed_verification_goes_back_to_the_worker(self):
        script = [
            *turn(["report", "done", "まだ"]),
            ["read", "received"],
            *turn(["append", "fixed", "1"], ["report", "done", "直した"]),
        ]
        self.add("fixing", script, "--verify", "echo 足りない; test -f fixed")
        self.assertEqual(self.wait()["outcome"], "all_done")
        self.assertIn("足りない", (self.repo / "received").read_text())

    def test_failure_then_retry(self):
        scripts = {"1": turn(["report", "fail", "DB がない"]), "2": turn(["report", "done", "できた"])}
        task_id = self.add("failing", scripts, "--verify", "true")
        self.assertEqual(self.notices(), [(task_id, "failed")])
        old = self.open_tabs()
        self.ok("retry", task_id, "--note", "DB を起動した")
        self.assertEqual(self.open_tabs(), [])
        self.assertEqual(self.wait()["outcome"], "all_done")
        self.assertEqual((len(old), self.ok("show", task_id)["attempt"]), (1, 2))
        self.assertIn("DB を起動した", (self.home / "prompts" / f"{task_id}-2.md").read_text())

    def test_leaving_without_a_report(self):
        exited = self.add("exited", [WORKING, ["sleep", 1.5], ["exit", 0]], "--read-only")
        silent = self.add("silent", turn(), "--read-only")
        self.assertEqual(sorted([*self.notices(), *self.notices()]), sorted([(exited, "exited"), (silent, "no_report")]))
        for task_id in (exited, silent):
            self.ok("cancel", task_id)
        self.assertEqual(self.open_tabs(), [])

    def test_blocked_then_answered_in_the_tab(self):
        script = [
            WORKING,
            ["sleep", 1.5],
            ["status", "blocked", "rm を許可?"],
            ["read", "received"],
            *turn(["report", "done", "できた"]),
        ]
        task_id = self.add("blocked", script, "--verify", "true")
        notice = self.wait()["notices"][0]
        self.assertEqual((notice["task"], notice["kind"]), (task_id, "blocked"))
        self.assertIn("rm を許可?", notice["body"])
        Rex().send(self.open_tabs()[0], "y")
        self.eventually(lambda: (self.repo / "received").exists())
        time.sleep(0.5)
        self.assertEqual(self.wait()["outcome"], "all_done")

    def test_a_confirmation_answered_and_finished_while_no_wait_runs(self):
        script = [
            *[WORKING, ["sleep", 1.5], ["status", "blocked", "rm を許可?"], ["read", "received"]],
            *[WORKING, ["report", "done", "できた"], RESTING, ["append", "finished", "1"]],
        ]
        task_id = self.add("blocked", script, "--verify", "true")
        self.assertEqual(self.notices(), [(task_id, "blocked")])
        Rex().send(self.open_tabs()[0], "y")
        self.eventually(lambda: (self.repo / "finished").exists())
        self.assertEqual(self.wait()["outcome"], "all_done")

    def test_a_second_confirmation_is_told_even_if_no_wait_saw_the_work_between(self):
        script = [
            *[WORKING, ["sleep", 1.5], ["status", "blocked", "rm を許可?"], ["read", "first"]],
            *[WORKING, ["status", "blocked", "mv を許可?"], ["append", "asked", "1"], ["read", "second"]],
            *turn(["report", "done", "できた"]),
        ]
        task_id = self.add("blocked", script, "--verify", "true")
        self.assertEqual([notice["body"] for notice in self.wait()["notices"]], ["確認の内容: rm を許可?"])
        Rex().send(self.open_tabs()[0], "y")
        self.eventually(lambda: (self.repo / "asked").exists())
        self.assertEqual([notice["body"] for notice in self.wait()["notices"]], ["確認の内容: mv を許可?"])
        self.assertEqual(self.ok("show", task_id)["detail"], "確認の内容: mv を許可?")
        self.assertEqual(self.wait()["outcome"], "stalled")
        Rex().send(self.open_tabs()[0], "y")
        self.eventually(lambda: (self.repo / "second").exists())
        time.sleep(0.5)
        self.assertEqual(self.wait()["outcome"], "all_done")

    def test_a_confirmation_after_the_report_is_announced_once(self):
        script = [
            *[WORKING, ["sleep", 1.5], ["report", "done", "できた"], ["status", "blocked", "rm を許可?"]],
            ["read", "received"],
            *turn(),
        ]
        task_id = self.add("late", script, "--verify", "true")
        self.assertEqual(self.notices(), [(task_id, "blocked")])
        again = self.wait()
        self.assertEqual((again["outcome"], again["notices"]), ("stalled", []))
        Rex().send(self.open_tabs()[0], "y")
        self.eventually(lambda: (self.repo / "received").exists())
        time.sleep(0.5)
        self.assertEqual(self.wait()["outcome"], "all_done")

    def test_work_typed_into_the_tab_during_the_verification_is_verified_too(self):
        script = [
            *turn(["report", "done", "できた"]),
            ["read", "received"],
            *[WORKING, ["append", "f", "half"], ["sleep", 5], ["append", "f", "rest"], RESTING],
        ]
        first = self.add("first", script, "--verify", "sleep 6; cat f >> verified")
        second = self.add("second", turn(["shell", "cat f > seen"], ["report", "done", "見た"]), "--verify", "true")
        waiting = self.start_wait()
        self.eventually(lambda: self.state(first) == model.VERIFYING)
        Rex().send(self.open_tabs()[0], "ついでに f も書いて")
        self.eventually(lambda: self.state(first) == model.RUNNING)
        waiting.wait(90)
        self.assertEqual([self.state(first), self.state(second)], [model.DONE, model.DONE])
        for name in ("verified", "seen"):
            self.assertEqual((self.repo / name).read_text().split(), ["half", "rest"])
        self.assertEqual([row["exit_code"] for row in self.ok("show", first)["verifications"]], [None, 0])

    def allow(self, task_id):
        return subprocess.run(
            self.command("allow", task_id), env=self.environment, capture_output=True, text=True, timeout=60
        )

    def trusting(self, form, *options):
        keys = str(self.root / "keys")
        script = [["confirm", form, str(self.repo), keys], *turn(["report", "done", "できた"])]
        task_id = self.add("trust", script, "--agent", form, "--verify", "true", *options)
        self.assertEqual(self.notices(), [(task_id, "blocked")])
        result = self.allow(task_id)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait()["outcome"], "all_done")
        return [ast.literal_eval(line) for line in Path(keys).read_text().splitlines()]

    def test_allow_trusts_the_folder_of_the_run_in_the_claude_form(self):
        self.assertEqual(self.trusting("claude"), [b"\x1b[B", b"\r"])

    def test_allow_trusts_a_worktree_in_the_claude_form(self):
        keys = self.trusting("claude", "--worktree", "feat/a-rather-long-branch-name-to-force-wrapping")
        self.assertEqual(keys, [b"\x1b[B", b"\r"])

    def test_allow_trusts_a_worktree_in_the_codex_form(self):
        keys = self.trusting("codex", "--worktree", "feat/a-rather-long-branch-name-to-force-wrapping")
        self.assertEqual(keys, [b"\r"])

    def test_allow_leaves_a_command_confirmation_to_the_user(self):
        keys = self.root / "keys"
        task_id = self.add("command", [["confirm", "command", str(self.repo), str(keys)]])
        self.assertEqual(self.notices(), [(task_id, "blocked")])
        refused = self.allow(task_id)
        self.assertEqual(refused.returncode, 3)
        self.assertIn("ユーザー", refused.stderr)
        time.sleep(1)
        self.assertFalse(keys.exists())
        self.assertEqual(self.ok("show", task_id)["reason"], "blocked")

    def start_wait(self):
        process = subprocess.Popen(
            self.command("wait", "--run", self.run_id),
            env=self.environment,
            stdout=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def test_wait_can_be_killed_while_working_and_while_verifying(self):
        task_id = self.add(
            "long",
            [WORKING, ["sleep", 5], ["report", "done", "できた"], RESTING],
            *("--verify", "echo run >> verified; sleep 4; echo $PPID >> verified"),
        )
        first = self.start_wait()
        self.eventually(lambda: self.state(task_id) == model.RUNNING)
        refused = subprocess.run(
            self.command("wait", "--run", self.run_id), env=self.environment, capture_output=True, timeout=30
        )
        self.assertEqual(refused.returncode, 4)
        os.killpg(first.pid, signal.SIGKILL)
        first.wait()
        self.assertEqual(len(self.open_tabs()), 1)
        second = self.start_wait()
        self.eventually(lambda: (self.repo / "verified").exists())
        os.killpg(second.pid, signal.SIGKILL)
        second.wait()
        self.assertEqual(self.state(task_id), model.VERIFYING)
        self.eventually(lambda: self.ok("show", task_id)["verifications"][0]["finished"])
        self.assertEqual(self.wait()["outcome"], "all_done")
        self.assertEqual((self.repo / "verified").read_text().split()[0], "run")
        self.assertEqual(len((self.repo / "verified").read_text().split()), 2)
        self.assertEqual(self.ok("show", task_id)["attempt"], 1)

    def test_worktree_with_a_prepare_command_then_integration(self):
        commit = "git add -A && git -c user.name=t -c user.email=t@example.com commit -qm work"
        part = self.add(
            "part",
            turn(["append", "part", "1"], ["shell", commit], ["report", "done", "できた"]),
            *("--worktree", "feat/part", "--prepare", "touch prepared.log && sleep 1", "--verify", "test -f prepared.log"),
        )
        follow = self.add("follow", turn(["report", "done", "見た"]), "--after", part, "--verify", "test -f part")
        self.assertEqual(self.notices(), [(part, "integrate")])
        self.assertEqual(self.ok("status")[0]["tasks"][1]["state"], model.WAITING)
        self.git("merge", "-q", "feat/part")
        self.ok("integrated", part)
        self.assertEqual(self.wait()["outcome"], "all_done")
        self.assertEqual(self.state(follow), model.DONE)
        self.assertTrue(Path(self.ok("worktree", "rm", part)["removed"]).name == "part")
        self.assertFalse((self.root / "my repo.rexh").exists())


if __name__ == "__main__":
    unittest.main()
