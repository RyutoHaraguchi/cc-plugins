import os
import shutil
import signal
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import test_cli
from support import Crash, RexError, eventually

from rexhlib import model, worktree
from rexhlib.store import Store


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

    def register(self, run_id, *options):
        base = ["task", "add", "--run", run_id, "--name", "n", "--spec", "s", "--agent", "claude"]
        return self.rexh(*base, *options)[0]

    def test_an_existing_branch_is_not_taken_over(self):
        git(self.repo, "branch", "mine")
        self.assertEqual(self.register(self.run_id, "--worktree", "mine"), 2)

    def test_a_branch_belongs_to_the_run_that_registered_it(self):
        self.add("--worktree", "x")
        other_run = self.add_run()
        self.assertEqual(self.register(other_run, "--worktree", "x"), 2)
        self.assertEqual(self.register(other_run, "--worktree", "x", "--base", "main"), 2)
        self.assertEqual(self.store.tasks(other_run), [])

    def test_one_branch_has_one_base(self):
        git(self.repo, "tag", "old")
        commit(self.repo, "second")
        first = self.add("--read-only")
        self.add("--worktree", "x", "--base", "old", "--after", first)
        self.assertEqual(self.register(self.run_id, "--worktree", "x", "--base", "main"), 2)
        sharing = self.add("--worktree", "x")
        self.drive()
        self.assertEqual(self.state(sharing), model.RUNNING)
        self.assertFalse((self.place("x") / "second").exists())

    def test_a_folder_that_became_a_link_is_not_used(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        editor = self.add(name="editor")
        moved = self.add("--workspace", str(elsewhere), name="moved")
        elsewhere.rmdir()
        elsewhere.symlink_to(self.repo)
        self.drive()
        self.assertEqual((self.state(editor), self.rex.launches), (model.RUNNING, 1))
        self.assertEqual(self.state(moved), (model.ATTENTION, model.LAUNCH_FAILED))
        self.assertIn(self.repo, self.store.task(moved)["detail"])
        elsewhere.unlink()
        elsewhere.mkdir()
        self.ok("retry", moved)
        self.drive()
        self.assertEqual(self.state(moved), model.RUNNING)

    def test_worktrees_may_live_behind_a_link(self):
        (self.root / "disk").mkdir()
        (self.root / "repo.rexh").symlink_to(self.root / "disk")
        task_id = self.add("--worktree", "x")
        self.drive()
        self.assertEqual(self.state(task_id), model.RUNNING)
        self.assertEqual(self.tab(task_id).cwd, str(self.root / "disk" / "x"))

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
        notice = next(notice for notice in self.wait()["notices"] if notice["kind"] == model.INTEGRATE)
        self.assertIn(str(self.place("y")), notice["body"])
        git(self.place("y"), "merge", "x")
        self.assertEqual(self.ok("integrated", part, "--into", follow)["into"], [follow])
        self.drive()
        self.assertEqual(self.state(follow), model.RUNNING)
        self.assertTrue((self.place("y") / "work").exists())

    def test_only_the_dependents_named_in_a_delivered_notice_are_recorded(self):
        part = self.add("--worktree", "x", name="part")
        first = self.add("--worktree", "first", "--after", part, name="first")
        self.drive()
        commit(self.place("x"), "work")
        self.finish(part)
        self.assertEqual(self.rexh("integrated", part)[0], 3)
        self.assertIn("wait", self.err)
        self.assertIn(first, self.wait()["notices"][-1]["body"])
        git(self.place("first"), "merge", "x")
        second = self.add("--worktree", "second", "--after", part, name="second")
        self.drive()
        self.assertEqual(self.rexh("integrated", part, "--into", second)[0], 3)
        self.assertEqual(self.ok("integrated", part)["into"], [first])
        self.drive()
        self.assertEqual((self.state(first), self.state(second)), (model.RUNNING, model.WAITING))
        self.assertIn(second, self.wait()["notices"][-1]["body"])
        git(self.place("second"), "merge", "x")
        self.assertEqual(self.ok("integrated", part)["into"], [second])
        self.drive()
        self.assertEqual(self.state(second), model.RUNNING)
        self.assertTrue((self.place("second") / "work").exists())

    def test_a_later_dependency_is_merged_into_the_same_worktree(self):
        parts = [self.add("--worktree", name, name=name) for name in ("a", "b")]
        merge = self.add("--worktree", "y", "--after", parts[0], "--after", parts[1], name="merge")
        self.drive()
        for part, name in zip(parts, ("a", "b")):
            commit(self.place(name), f"work-{name}")
            self.complete(part)
            self.ok("approve", part)
            self.drive()
            self.assertIn((part, model.INTEGRATE), self.deliver())
            git(self.place("y"), "merge", "--no-edit", name)
            self.ok("integrated", part)
        self.drive()
        self.assertEqual(self.state(merge), model.RUNNING)
        self.assertTrue(all((self.place("y") / f"work-{name}").exists() for name in ("a", "b")))

    def test_a_worktree_that_cannot_be_made_stops_only_that_dependent(self):
        part = self.add("--worktree", "x", name="part")
        broken = self.add("--worktree", "y", "--base", "missing", "--after", part, name="broken")
        shared = self.add("--after", part, name="shared")
        self.drive()
        self.finish(part)
        self.assertEqual(self.state(broken), (model.ATTENTION, model.LAUNCH_FAILED))
        notices = {notice["kind"]: notice for notice in self.wait()["notices"]}
        self.assertIn(shared, notices[model.INTEGRATE]["body"])
        self.assertNotIn(broken, notices[model.INTEGRATE]["body"])
        git(self.repo, "tag", "missing")
        self.ok("retry", broken)
        self.drive()
        self.assertEqual(self.state(broken), model.WAITING)
        self.assertTrue(self.place("y").exists())
        self.assertEqual([notice[1] for notice in self.deliver()], [model.INTEGRATE])


class Removal(WorktreeCase):
    def setUp(self):
        super().setUp()
        self.task_id = self.add("--worktree", "feat/x")
        self.drive()
        self.path = self.place("feat/x")

    def remove(self, *options):
        return self.rexh("worktree", "rm", self.task_id, *options)[0]

    def register(self, *place):
        base = ["task", "add", "--run", self.run_id, "--name", "next", "--spec", "s", "--agent", "claude"]
        return self.rexh(*base, *place)[0]

    def test_refused_while_a_task_still_uses_it(self):
        self.assertEqual(self.remove(), 3)
        self.assertTrue(self.path.exists())

    def test_refused_while_an_unfinished_task_uses_a_folder_inside(self):
        (self.path / "sub").mkdir()
        self.finish(self.task_id)
        inside = self.add("--workspace", str(self.path / "sub"), run=self.add_run())
        self.assertEqual(self.remove(), 3)
        self.ok("cancel", inside)
        self.assertEqual(self.remove(), 0)

    def test_refused_while_the_tab_of_the_finished_worker_is_open(self):
        self.complete(self.task_id)
        self.rex.fail_at["close"] = RexError("閉じられない")
        self.ok("approve", self.task_id)
        self.assertEqual(self.remove(), 3)
        self.drive()
        self.assertEqual(self.remove(), 0)

    def test_a_task_registered_during_the_removal_never_loses_its_folder(self):
        self.finish(self.task_id)
        original, registered = worktree.remove, []

        def register_first(*args):
            for place in (["--worktree", "feat/x"], ["--workspace", str(self.path)]):
                registered.append(self.register(*place))
            self.drive()
            original(*args)

        with mock.patch.object(worktree, "remove", register_first):
            self.assertEqual(self.remove(), 0)
        self.assertEqual((registered, self.store.tasks(self.run_id, model.RUNNING)), ([3, 3], []))
        following = self.add("--worktree", "feat/x")
        self.drive()
        self.assertEqual((self.state(following), (self.path / "first").exists()), (model.RUNNING, True))

    def test_a_removal_during_the_registration_is_refused(self):
        self.finish(self.task_id)
        original, removed = Store.add_task, []

        def remove_first(store, *args, **options):
            removed.append(self.remove())
            return original(store, *args, **options)

        with mock.patch.object(Store, "add_task", remove_first):
            following = self.add("--workspace", str(self.path))
        self.drive()
        self.assertEqual((removed, self.state(following), self.path.exists()), ([3], model.RUNNING, True))

    def die_while_deleting(self):
        def delete_a_part(path, *args, **options):
            os.unlink(Path(path) / "first")
            raise Crash

        self.finish(self.task_id)
        with mock.patch.object(shutil, "rmtree", delete_a_part), self.assertRaises(Crash):
            self.remove()
        self.assertFalse(self.path.exists())

    def test_a_removal_that_died_halfway_does_not_spoil_the_next_worker(self):
        self.die_while_deleting()
        following = self.add("--worktree", "feat/x")
        self.drive()
        self.assertEqual(self.state(following), model.RUNNING)
        self.assertEqual(git(self.path, "status", "--porcelain"), "")
        self.assertEqual(os.listdir(self.path.parent), ["x"])

    def test_a_removal_that_died_halfway_is_finished_by_the_next_one(self):
        self.die_while_deleting()
        self.assertEqual(self.remove(), 0)
        self.assertFalse((self.root / "repo.rexh").exists())
        self.assertNotIn("repo.rexh", git(self.repo, "worktree", "list"))
        self.assertEqual(self.remove(), 3)

    def test_nothing_is_registered_while_git_outlives_a_killed_removal(self):
        self.finish(self.task_id)
        tools = self.root / "tools"
        tools.mkdir()
        begun, go_on = self.root / "begun", self.root / "go-on"
        (tools / "git").write_text(
            "#!/bin/sh\n"
            f"case \"$*\" in *'worktree move'*|*'worktree remove'*) touch '{begun}'\n"
            f"while [ -e '{begun}' ] && [ ! -e '{go_on}' ]; do sleep 0.02; done;; esac\n"
            f"exec '{shutil.which('git')}' \"$@\"\n"
        )
        (tools / "git").chmod(0o755)
        removal = subprocess.Popen(
            [sys.executable, test_cli.REXH, "worktree", "rm", self.task_id],
            env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"},
        )
        eventually(begun.exists)
        removal.send_signal(signal.SIGKILL)
        removal.wait()
        self.assertEqual(self.register("--worktree", "feat/x"), 3)
        go_on.touch()
        eventually(lambda: self.register("--worktree", "feat/x") == 0)
        self.drive()
        self.assertEqual(git(self.path, "status", "--porcelain"), "")

    def ignore_everything_local(self):
        commit(self.path, ".gitignore", "local.env\nnode_modules/\n*.tmp\n")
        self.finish(self.task_id)
        git(self.repo, "merge", "feat/x")
        (self.path / "local.env").write_text("設定")
        (self.path / "node_modules" / "a").mkdir(parents=True)
        (self.path / "node_modules" / "a" / "index.js").write_text("x")

    def test_refused_with_ignored_files_which_are_listed(self):
        self.ignore_everything_local()
        (self.path / "メモ.tmp").write_text("x")
        self.assertEqual(self.remove(), 3)
        self.assertEqual((self.path / "local.env").read_text(), "設定")
        for part in ("local.env", "node_modules/", "メモ.tmp", "--discard-ignored"):
            self.assertIn(part, self.err)
        self.assertNotIn("index.js", self.err)
        self.assertEqual(self.remove("--discard-ignored"), 0)
        self.assertFalse(self.path.exists())

    def test_a_long_list_of_ignored_files_is_cut(self):
        self.ignore_everything_local()
        for number in range(30):
            (self.path / f"{number:02}.tmp").write_text("x")
        self.assertEqual(self.remove(), 3)
        self.assertEqual(self.err.count(".tmp"), 10)
        self.assertIn("ほか 22 件", self.err)

    def test_discarding_ignored_files_leaves_the_other_refusals(self):
        self.ignore_everything_local()
        (self.path / "new").write_text("x")
        self.assertEqual(self.remove("--discard-ignored"), 3)
        (self.path / "new").unlink()
        git(self.path, "update-index", "--assume-unchanged", "first")
        self.assertEqual(self.remove("--discard-ignored"), 3)
        git(self.path, "update-index", "--no-assume-unchanged", "first")
        commit(self.path, "unmerged")
        self.assertEqual(self.remove("--discard-ignored"), 3)
        git(self.repo, "merge", "feat/x")
        git(self.repo, "worktree", "lock", str(self.path))
        self.assertEqual(self.remove("--discard-ignored"), 3)
        git(self.repo, "worktree", "unlock", str(self.path))
        inside = self.add("--workspace", str(self.path), run=self.add_run())
        self.assertEqual(self.remove("--discard-ignored"), 3)
        self.assertTrue((self.path / "local.env").exists())
        self.ok("cancel", inside)
        self.assertEqual(self.remove("--discard-ignored"), 0)

    def test_refused_with_changes_that_git_is_told_not_to_look_at(self):
        self.finish(self.task_id)
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag):
                git(self.path, "update-index", f"--{flag}", "first")
                (self.path / "first").write_text("変更")
                self.assertEqual(self.remove(), 3)
                self.assertEqual((self.path / "first").read_text(), "変更")
                git(self.path, "update-index", f"--no-{flag}", "first")
                git(self.path, "checkout", "first")
        self.assertEqual(self.remove(), 0)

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
