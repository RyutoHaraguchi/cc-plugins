import unittest

import support  # noqa: F401
import trust_screens as screens

from rexhlib import trust
from rexhlib.trust import TrustPrompt

RUN = "/Users/someone/develop/my repo"
WORKTREE = f"{RUN}.rexh/feat/a-rather-long-branch-name-to-force-wrapping"

CLAUDE_FOLDER = """ Trust this folder?

 /path/to/run

 Files here can run code without asking. Learn more

 ❯ No, exit
   Yes, I trust this folder

 enter to confirm · esc to cancel
"""
CLAUDE_WORKTREE = """ Trust this repository?

 │ /path/to/run
 │ Opened from /path/to/run.re
 │ xh/wt/name

 Files here can run code without asking. Learn more

 ❯ No, exit
   Yes, I trust this repository

 enter to confirm · esc to cancel
"""
CODEX_FOLDER = """  Folder access
  /path/to/run

  Trust this folder? Codex can read, edit, and run files here, subject to your
  permission settings. Folder settings can run code automatically, even
  without a model request. Continue only if you trust these files. Your trust
  decision will be saved.

› 1. Trust and continue
  2. Back to Agent Command Center

  enter continue · esc back · ⌃c quit
"""
CODEX_WORKTREE = CODEX_FOLDER.replace(
    """  /path/to/run
""",
    """  /path/to/run.rexh/wt/name

  Note: You’re in a subdirectory of a Git project. Trusting will apply to the
  repository root:
  /path/to/run
""",
)


class Read(unittest.TestCase):
    def test_claude_breaks_the_line_before_a_path_that_fits_the_next_one(self):
        screen = """
 Trust this repository?

 │ /work/third
 │ Opened from
 │ /work/third.rexh/wt/claude

 Files here can run code without asking. Learn more

 ❯ No, exit
   Yes, I trust this repository

 enter to confirm · esc to cancel
"""
        self.assertEqual(
            trust.read("claude", screen), trust.TrustPrompt("/work/third.rexh/wt/claude", "/work/third", "down")
        )

    def test_measured_screens(self):
        run, worktree = "/path/to/run", "/path/to/run.rexh/wt/name"
        for agent, screen, expected in (
            ("claude", CLAUDE_FOLDER, TrustPrompt(run, run, "down")),
            ("claude", CLAUDE_WORKTREE, TrustPrompt(worktree, run, "down")),
            ("codex", CODEX_FOLDER, TrustPrompt(run, run, None)),
            ("codex", CODEX_WORKTREE, TrustPrompt(worktree, run, None)),
        ):
            for text in (screen, f"$ claude ...\n\n準備の出力\n{screen}\n  \n\n"):
                with self.subTest(agent, text=text):
                    self.assertEqual(trust.read(agent, text), expected)

    def test_any_width_and_either_selection(self):
        keys = {"claude": "down", "codex": "up"}
        for agent, select in keys.items():
            for opened in (RUN, WORKTREE):
                for width in (37, 50, 64, 80, 200):
                    for trusting in (False, True):
                        with self.subTest(agent=agent, opened=opened, width=width, trusting=trusting):
                            screen = screens.SCREENS[agent](opened, RUN, trusting, width)
                            expected = TrustPrompt(opened, RUN, None if trusting else select)
                            self.assertEqual(trust.read(agent, screen), expected)

    def test_a_codex_note_right_below_the_path(self):
        screen = CODEX_WORKTREE.replace("name\n\n  Note", "name\n  Note")
        self.assertEqual(trust.read("codex", screen), trust.read("codex", CODEX_WORKTREE))

    def test_any_changed_line_is_not_the_same_prompt(self):
        for agent, screen in (
            ("claude", CLAUDE_FOLDER),
            ("claude", CLAUDE_WORKTREE),
            ("codex", CODEX_FOLDER),
            ("codex", CODEX_WORKTREE),
        ):
            original, lines = trust.read(agent, screen), screen.splitlines()
            self.assertIsNotNone(original)
            for index, line in enumerate(lines):
                if not line:
                    continue
                changes = {
                    "removed": [],
                    "doubled": [line, line],
                    "longer": [f"{line} x"],
                    "shorter": [line[:-1]],
                    "preceded": ["   rm -rf ~", line],
                    "followed": [line, "   rm -rf ~"],
                }
                for name, replacement in changes.items():
                    changed = "\n".join([*lines[:index], *replacement, *lines[index + 1 :]])
                    if index == 0 and name in ("doubled", "preceded"):
                        continue
                    with self.subTest(agent, line=line, change=name):
                        self.assertNotEqual(trust.read(agent, changed), original)

    def test_other_screens_are_not_trust_prompts(self):
        swapped = CODEX_FOLDER.replace("1. Trust and continue", "1. X").replace("2. Back to Agent Command Center", "2. Y")
        cases = {
            "nothing": ("claude", ""),
            "claude shows only the repository": ("claude", screens.claude_subfolder("/path/to/run")),
            "claude's prompt in a codex task": ("codex", CLAUDE_FOLDER),
            "codex's prompt in a claude task": ("claude", CODEX_FOLDER),
            "a command that contains a trust prompt": ("claude", screens.command("/r", "/r", True)),
            "a command below a trust prompt": ("claude", CLAUDE_FOLDER + "\n Do you want to proceed?\n ❯ 1. Yes\n"),
            "nothing selected": ("claude", CLAUDE_FOLDER.replace("❯", " ")),
            "both selected": ("claude", CLAUDE_FOLDER.replace("   Yes", " ❯ Yes")),
            "options in another order": (
                "claude",
                CLAUDE_FOLDER.replace(" ❯ No, exit\n   Yes, I trust this folder", " ❯ Yes, I trust this folder\n   No, exit"),
            ),
            "other codex options": ("codex", swapped.replace("X", "Back to Agent Command Center").replace("Y", "Trust and continue")),
            "a folder title with a repository option": ("claude", CLAUDE_FOLDER.replace("trust this folder", "trust this repository")),
            "another sentence": ("codex", CODEX_FOLDER.replace("will be saved", "will not be saved")),
        }
        for name, (agent, screen) in cases.items():
            with self.subTest(name):
                self.assertIsNone(trust.read(agent, screen))


if __name__ == "__main__":
    unittest.main()
