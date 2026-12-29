import shutil
import subprocess
import unittest
from pathlib import Path

import test_cli
from support import Crash

from rexhlib import model, worktree


def git(folder, *args):
    return subprocess.run(
        ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def commit(folder, name, text="x"):
    (Path(folder) / name).write_text(text)
    git(folder, "add", name)
    git(folder, "commit", "-m", name)


class WorktreeCase(test_cli.CliCase):
    def setUp(self):
        super().setUp()
        git(self.repo, "init", "-b", "main")
        commit(self.repo, "first")

    def place(self, branch):
        return self.root / "repo.rexh" / branch

    def finish(self, task_id):
        self.drive()
        self.complete(task_id)
        self.assertEqual(self.state(task_id), model.APPROVAL)
        self.ok("approve", task_id)
        self.drive()


class Launch(WorktreeCase):
    def test_created_at_launch_from_the_commit_of_that_moment(self):
        task_id = self.add("--worktree", "feat/x")
        self.assertFalse(self.place("feat/x").exists())
        commit(self.repo, "second")
        self.drive()
        self.assertEqual(self.tab(task_id).cwd, str(self.place("feat/x")))
        self.assertTrue((self.place("feat/x") / "second").exists())
        self.assertEqual(git(self.place("feat/x"), "branch", "--show-current"), "feat/x")

    def test_base_chooses_the_starting_commit(self):
        commit(self.repo, "second")
        self.add("--worktree", "x", "--base", "HEAD~1")
        self.drive()
        self.assertFalse((self.place("x") / "second").exists())

    def test_a_bad_base_needs_attention(self):
        task_id = self.add("--worktree", "x", "--base", "missing")
        self.drive()
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.LAUNCH_FAILED))
        self.assertEqual(self.rex.launches, 0)

    def test_from_a_linked_worktree_the_same_place_is_used(self):
        git(self.repo, "worktree", "add", "-b", "other", str(self.root / "linked"))
        self.assertEqual(worktree.location(str(self.root / "linked"), "x"), str(self.place("x")))

    def test_an_existing_branch_is_not_taken_over(self):
        git(self.repo, "branch", "mine")
        code, _ = self.rexh(
            "task", "add", "--run", self.run_id, "--name", "n", "--spec", "s", "--agent", "claude", "--worktree", "mine"
        )
        self.assertEqual(code, 2)

    def test_tasks_on_one_branch_share_the_worktree_without_integration(self):
        first = self.add("--worktree", "x", name="first")
        second = self.add("--worktree", "x", "--after", first, name="second")
        self.drive()
        commit(self.place("x"), "work")
        self.finish(first)
        self.assertEqual(self.state(second), model.RUNNING)
        self.assertTrue((Path(self.tab(second).cwd) / "work").exists())

    def test_editors_in_separate_worktrees_run_together(self):
        tasks = [self.add("--worktree", name, name=name) for name in ("x", "y")]
        self.drive()
        self.assertEqual([self.state(task_id) for task_id in tasks], [model.RUNNING] * 2)

    def test_retry_reuses_the_worktree_left_by_a_lost_launch(self):
        self.rex.crash_at = "before launch"
        task_id = self.add("--worktree", "x")
        with self.assertRaises(Crash):
            self.engine.tick()
        self.engine = self.start_engine()
        self.drive(20)
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.LAUNCH_LOST))
        self.ok("retry", task_id)
        self.drive()
        self.assertEqual(self.state(task_id), model.RUNNING)

    def test_a_deleted_worktree_is_made_again_without_touching_others(self):
        git(self.repo, "worktree", "add", "-b", "mine", str(self.root / "mine"))
        task_id = self.add("--worktree", "x")
        self.drive()
        for folder in (self.place("x"), self.root / "mine"):
            shutil.rmtree(folder)
        self.report(task_id, "fail", "消えた")
        self.drive()
        self.ok("retry", task_id)
        self.drive()
        self.assertEqual(self.state(task_id), model.RUNNING)
        self.assertTrue((self.place("x") / "first").exists())
        self.assertIn(str(self.root / "mine"), git(self.repo, "worktree", "list"))

    def test_prepare_wraps_the_agent_and_gets_a_longer_deadline(self):
        task_id = self.add("--worktree", "x", "--prepare", "npm ci")
        self.drive()
        command = self.tab(task_id).command
        self.assertEqual(command[1], "__prepare")
        self.assertEqual(command[command.index("--run") + 1], "npm ci")
        self.assertEqual(command[command.index("--") + 1], "claude")
        self.drive(300)
        self.assertEqual(self.state(task_id), model.RUNNING)
        self.report(task_id, model.READY, "")
        self.drive(30)
        self.assertEqual(self.state(task_id), model.RUNNING)
        self.drive(40)
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.NOT_STARTED))


class Integration(WorktreeCase):
    def test_dependent_starts_only_after_the_merge_is_recorded(self):
        part = self.add("--worktree", "x", name="part")
        follow = self.add("--worktree", "y", "--after", part, name="follow")
        self.drive()
        commit(self.place("x"), "work")
        self.finish(part)
        self.assertEqual(self.state(follow), model.WAITING)
        self.assertIn("integrate", [notice["kind"] for notice in self.wait()["notices"]])
        git(self.repo, "merge", "x")
        self.assertEqual(self.ok("integrated", part, "--into", follow)["into"], [follow])
        self.drive()
        self.assertEqual(self.state(follow), model.RUNNING)
        self.assertTrue((self.place("y") / "work").exists())


class Removal(WorktreeCase):
    def setUp(self):
        super().setUp()
        self.task_id = self.add("--worktree", "feat/x")
        self.drive()
        self.path = self.place("feat/x")

    def remove(self):
        return self.rexh("worktree", "rm", self.task_id)[0]

    def test_refused_while_a_task_still_uses_it(self):
        self.assertEqual(self.remove(), 3)
        self.assertTrue(self.path.exists())

    def test_refused_with_uncommitted_or_untracked_changes(self):
        self.finish(self.task_id)
        (self.path / "new").write_text("x")
        self.assertEqual(self.remove(), 3)
        (self.path / "new").unlink()
        (self.path / "first").write_text("changed")
        self.assertEqual(self.remove(), 3)
        self.assertEqual((self.path / "first").read_text(), "changed")

    def test_refused_with_untracked_files_that_git_is_told_to_hide(self):
        git(self.repo, "config", "status.showUntrackedFiles", "no")
        self.finish(self.task_id)
        (self.path / "new").write_text("x")
        self.assertEqual(self.remove(), 3)
        self.assertTrue((self.path / "new").exists())

    def test_refused_until_the_commits_are_in_the_main_folder(self):
        commit(self.path, "work")
        self.finish(self.task_id)
        self.assertEqual(self.remove(), 3)
        git(self.repo, "merge", "feat/x")
        self.assertEqual(self.remove(), 0)
        self.assertFalse((self.root / "repo.rexh").exists())
        self.assertIn("feat/x", git(self.repo, "branch"))
        self.assertEqual(self.remove(), 3)

    def test_refused_when_commits_were_made_off_the_branch(self):
        git(self.path, "checkout", "--detach")
        commit(self.path, "loose")
        self.finish(self.task_id)
        self.assertEqual(self.remove(), 3)
        self.assertTrue((self.path / "loose").exists())

    def test_only_for_tasks_with_their_own_worktree(self):
        self.assertEqual(self.rexh("worktree", "rm", self.add("--read-only"))[0], 2)

    def test_neighbours_are_kept(self):
        neighbour = self.place("feat/y")
        git(self.repo, "worktree", "add", "-b", "feat/y", str(neighbour))
        self.finish(self.task_id)
        self.assertEqual(self.remove(), 0)
        self.assertEqual((self.path.exists(), neighbour.exists()), (False, True))


if __name__ == "__main__":
    unittest.main()
