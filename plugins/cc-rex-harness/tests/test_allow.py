import unittest

import trust_screens as screens
from test_worktree import WorktreeCase

from rexhlib import model
from rexhlib.engine import ALL_DONE


class Terminal:
    def __init__(self, tab, render, trusting):
        self.tab, self.render, self.trusting = tab, render, trusting
        self.keys, self.captures = [], 0
        self.on_capture = lambda: None
        self.on_down = lambda: None
        self.leaves = True

    def capture(self):
        self.captures += 1
        self.on_capture()
        return self.render(self.trusting)

    def press(self, key):
        self.keys.append(key)
        if key in ("up", "down"):
            self.trusting = not self.trusting
            self.on_down()
        elif key == "enter":
            self.accepted = self.trusting
            if self.leaves:
                self.tab.state = model.WORKING


class AllowCase(WorktreeCase):
    def begin(self, *options, agent="claude"):
        task_id = self.add("--agent", agent, *options)
        self.engine.tick()
        return task_id

    def show(self, task_id, form=None, opened=None, scope=None, trusting=None, width=80):
        task = self.store.task(task_id)
        opened, scope = opened or task["workspace"], scope or self.repo
        render = screens.SCREENS[form or task["agent"]]
        terminal = Terminal(
            self.tab(task_id),
            lambda selected: render(opened, scope, selected, width),
            task["agent"] == "codex" if trusting is None else trusting,
        )
        self.tab(task_id).terminal = terminal
        self.prompt(task_id, {"claude": "trust this folder", "codex": "startup/trust"}[task["agent"]])
        return terminal

    def told(self, task_id, **screen):
        terminal = self.show(task_id, **screen)
        self.assertEqual([(n["task"], n["kind"]) for n in self.wait()["notices"]], [(task_id, model.BLOCKED)])
        return terminal

    def worktree(self, agent="claude"):
        branch = f"feat/{next(self.file_numbers)}-a-rather-long-branch-name-to-force-wrapping"
        return self.begin("--worktree", branch, agent=agent)

    def refused(self, task_id, *reasons):
        state = self.state(task_id)
        self.assertEqual(self.rexh("allow", task_id)[0], 3)
        for part in ("ユーザー", *reasons):
            self.assertIn(part, self.err)
        self.assertEqual(self.state(task_id), state)

    def refused_without_a_key(self, task_id, terminal, *reasons):
        self.refused(task_id, *reasons)
        self.assertEqual(terminal.keys, [])


class Allowed(AllowCase):
    def allowed(self, task_id, terminal, keys):
        code, out = self.rexh("allow", task_id)
        self.assertEqual((code, terminal.keys, terminal.accepted), (0, keys, True), self.err)
        self.assertGreaterEqual(terminal.captures, 2)
        self.assertIn("wait", out)
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.BLOCKED))
        self.engine.tick()
        self.assertEqual(self.state(task_id), model.RUNNING)
        self.ok("cancel", task_id)

    def test_the_folder_of_the_run(self):
        for agent, trusting, keys in (
            ("claude", False, ["down", "enter"]),
            ("claude", True, ["enter"]),
            ("codex", True, ["enter"]),
            ("codex", False, ["up", "enter"]),
        ):
            for width in (30, 80):
                with self.subTest(agent=agent, trusting=trusting, width=width):
                    task_id = self.begin(agent=agent)
                    self.allowed(task_id, self.told(task_id, trusting=trusting, width=width), keys)

    def test_a_worktree_made_for_the_task(self):
        for agent, keys in (("claude", ["down", "enter"]), ("codex", ["enter"])):
            for width in (50, 400):
                with self.subTest(agent=agent, width=width):
                    task_id = self.worktree(agent)
                    self.allowed(task_id, self.told(task_id, width=width), keys)

    def test_the_run_goes_on_after_the_prompt(self):
        task_id = self.begin("--verify", "make test")
        self.told(task_id)
        self.ok("allow", task_id)
        self.tab(task_id).state = model.QUIET
        self.report(task_id)
        self.engine = self.start_engine()
        self.limit_wait(30)
        self.assertEqual(self.engine.wait().kind, ALL_DONE)

    def test_a_ready_message_of_the_prepare_command_is_not_work(self):
        task_id = self.worktree()
        terminal = self.told(task_id)
        self.report(task_id, model.READY, "")
        self.allowed(task_id, terminal, ["down", "enter"])

    def test_a_slow_screen_is_waited_for(self):
        task_id = self.begin()
        terminal = self.told(task_id)
        render, shown = terminal.render, []

        def lag(trusting):
            shown.append(trusting)
            return render(trusting and len(shown) > 5)

        terminal.render = lag
        self.allowed(task_id, terminal, ["down", "enter"])


class RefusedBeforeAnyKey(AllowCase):
    def test_a_task_that_is_not_blocked(self):
        task_id = self.begin()
        terminal = self.show(task_id)
        self.tab(task_id).state = model.QUIET
        self.refused_without_a_key(task_id, terminal)
        self.drive(65)
        self.assertEqual(self.state(task_id), (model.ATTENTION, model.NOT_STARTED))
        self.wait()
        self.refused_without_a_key(task_id, terminal)

    def test_a_prompt_main_has_not_been_told_about(self):
        task_id = self.begin()
        terminal = self.show(task_id)
        self.engine.tick()
        self.refused_without_a_key(task_id, terminal, "wait")
        self.wait()
        self.ok("allow", task_id)

    def test_another_prompt_than_the_one_main_was_told_about(self):
        task_id = self.begin()
        self.told(task_id)
        terminal = self.show(task_id)
        self.refused_without_a_key(task_id, terminal, "wait")
        self.assertEqual(len(self.wait()["notices"]), 1)
        self.ok("allow", task_id)

    def test_a_worker_that_is_no_longer_blocked(self):
        task_id = self.begin()
        terminal = self.told(task_id)
        for state in (model.QUIET, model.WORKING):
            with self.subTest(state):
                self.tab(task_id).state = state
                self.refused_without_a_key(task_id, terminal, "wait")
        self.tab(task_id).alive = False
        self.refused_without_a_key(task_id, terminal, "wait")

    def test_a_worker_that_has_already_worked(self):
        task_id = self.begin()
        self.work(task_id)
        self.refused_without_a_key(task_id, self.told(task_id), "作業")

    def test_a_worker_that_has_already_reported(self):
        for imported in (True, False):
            with self.subTest(imported=imported):
                task_id = self.begin()
                terminal = self.told(task_id)
                self.report(task_id)
                if imported:
                    self.wait()
                self.refused_without_a_key(task_id, terminal, "作業")
                self.ok("cancel", task_id)
                self.wait()

    def test_a_screen_that_is_not_a_known_trust_prompt(self):
        for agent, form in (("claude", "command"), ("codex", "command"), ("claude", "codex"), ("codex", "claude")):
            with self.subTest(agent=agent, form=form):
                task_id = self.begin(agent=agent)
                self.refused_without_a_key(task_id, self.told(task_id, form=form), "画面")
                self.ok("cancel", task_id)

    def test_trust_text_shown_by_another_kind_of_prompt(self):
        for agent in ("claude", "codex"):
            with self.subTest(agent):
                task_id = self.begin(agent=agent)
                terminal = self.show(task_id)
                self.prompt(task_id, "approve Bash: cat notes")
                self.wait()
                self.refused_without_a_key(task_id, terminal)
                self.ok("cancel", task_id)

    def test_a_subfolder_whose_repository_would_be_trusted(self):
        task_id = self.begin()
        terminal = self.told(task_id)
        terminal.render = lambda trusting: screens.claude_subfolder(self.repo, trusting)
        self.refused_without_a_key(task_id, terminal)

    def test_a_scope_wider_than_the_run(self):
        for agent in ("claude", "codex"):
            with self.subTest(agent):
                task_id = self.begin(agent=agent)
                self.refused_without_a_key(task_id, self.told(task_id, scope=str(self.root)), str(self.root))
                self.ok("cancel", task_id)

    def test_a_worktree_whose_run_is_a_subfolder_of_the_repository(self):
        for agent in ("claude", "codex"):
            with self.subTest(agent):
                task_id = self.worktree(agent)
                self.refused_without_a_key(task_id, self.told(task_id, scope=str(self.root)), str(self.root))
                self.ok("cancel", task_id)

    def test_a_folder_that_is_not_the_workspace(self):
        for agent in ("claude", "codex"):
            for opened in (f"{self.repo}2", f"{self.repo}/sub", self.repo[:-1]):
                with self.subTest(agent=agent, opened=opened):
                    task_id = self.begin(agent=agent)
                    self.refused_without_a_key(task_id, self.told(task_id, opened=opened), opened)
                    self.ok("cancel", task_id)

    def test_a_workspace_chosen_by_hand(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        for scope in (str(elsewhere), self.repo):
            with self.subTest(scope=scope):
                task_id = self.begin("--workspace", str(elsewhere))
                self.refused_without_a_key(task_id, self.told(task_id, scope=scope), str(elsewhere))
                self.ok("cancel", task_id)


class RefusedAfterTheFirstLook(AllowCase):
    def change_on(self, terminal, moment, change):
        if moment == "down":
            terminal.on_down = change
        else:
            terminal.on_capture = lambda: terminal.captures == 2 and change()

    def test_the_prompt_changes_between_the_two_captures(self):
        for agent, moment in (("claude", "down"), ("codex", "capture")):
            for what in ("screen", "record", "both", "scope"):
                with self.subTest(agent=agent, what=what):
                    task_id = self.begin(agent=agent)
                    terminal = self.told(task_id)

                    def change(task_id=task_id, terminal=terminal, what=what, agent=agent):
                        if what in ("screen", "both"):
                            terminal.render = lambda trusting: screens.command(self.repo, self.repo, trusting)
                        if what in ("record", "both"):
                            self.prompt(task_id, "rm を許可?")
                        if what == "scope":
                            terminal.render = lambda trusting: screens.SCREENS[agent](self.repo, "/", trusting)

                    self.change_on(terminal, moment, change)
                    self.refused(task_id, "enter")
                    self.assertNotIn("enter", terminal.keys)
                    self.ok("cancel", task_id)

    def test_the_screen_is_the_last_thing_checked_before_each_key(self):
        for agent, keys in (("claude", ["down", "enter"]), ("codex", ["enter"])):
            with self.subTest(agent):
                task_id = self.begin(agent=agent)
                terminal = self.told(task_id)
                calls = []
                observe, capture, press = self.rex.observe, terminal.capture, terminal.press
                self.rex.observe = lambda block: (calls.append("status"), observe(block))[1]
                terminal.capture = lambda: (calls.append("screen"), capture())[1]
                terminal.press = lambda key: (calls.append(key), press(key))[1]
                self.ok("allow", task_id)
                self.rex.observe = observe
                self.assertEqual([calls[calls.index(key) - 2 : calls.index(key)] for key in keys], [["status", "screen"]] * len(keys))
                self.ok("cancel", task_id)

    def test_enter_is_never_pressed_while_the_refusal_is_selected(self):
        for agent in ("claude", "codex"):
            with self.subTest(agent):
                task_id = self.begin(agent=agent)
                terminal = self.told(task_id, trusting=False)
                terminal.on_down = lambda terminal=terminal: setattr(terminal, "trusting", False)
                self.refused(task_id, "enter")
                self.assertEqual(terminal.keys, [{"claude": "down", "codex": "up"}[agent]])
                self.ok("cancel", task_id)

    def test_a_prompt_that_does_not_go_away_gets_a_single_enter(self):
        task_id = self.begin()
        terminal = self.told(task_id)
        terminal.leaves = False
        self.refused(task_id, "消えません")
        self.assertEqual(terminal.keys, ["down", "enter"])
        self.refused(task_id)
        self.assertEqual(terminal.keys, ["down", "enter"])

    def test_a_second_allow_during_the_first_sends_no_key(self):
        task_id = self.begin()
        terminal = self.told(task_id)
        terminal.on_down = lambda: self.refused(task_id)
        self.ok("allow", task_id)
        self.assertEqual(terminal.keys, ["down", "enter"])


class Notice(AllowCase):
    def twice(self):
        for _ in range(2):
            yield self.rexh("wait", "--run", self.run_id)[1]

    def test_only_a_trust_prompt_names_the_command(self):
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent):
                task_id = self.begin(agent=agent)
                self.show(task_id)
                for out in self.twice():
                    for part in (f"rexh allow {task_id}", "信頼", "ユーザー"):
                        self.assertIn(part, out)
                self.prompt(task_id, "approve Bash: date +%Y")
                for out in self.twice():
                    self.assertIn("approve Bash: date +%Y", out)
                    self.assertIn("ユーザー", out)
                    self.assertNotIn("rexh allow", out)
                self.ok("cancel", task_id)

    def test_an_untold_prompt_after_an_allowed_one_is_left_to_wait(self):
        task_id = self.begin()
        terminal = self.told(task_id)
        self.ok("allow", task_id)
        self.prompt(task_id, "approve Bash: date +%Y")
        self.refused(task_id, "main に最後に伝えた確認", "wait")
        self.assertEqual(terminal.keys, ["down", "enter"])


if __name__ == "__main__":
    unittest.main()
