import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support  # noqa: F401

from rexhlib import model, rexio

STUB = f"""#!{sys.executable}
import json, os, sys
folder = os.path.dirname(os.path.abspath(__file__))
stdin = "" if sys.stdin.isatty() else sys.stdin.read()
with open(os.path.join(folder, "calls"), "a") as calls:
    calls.write(json.dumps([sys.argv[1:], stdin]) + "\\n")
replies = json.load(open(os.path.join(folder, "replies")))
for words, code, out, err in replies:
    if all(word in sys.argv for word in words):
        sys.stdout.write(out); sys.stderr.write(err); sys.exit(code)
"""

NOT_FOUND = [3, "", 'Error: block target "block:1" not found']


class RexCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        stub = self.folder / "rex"
        stub.write_text(STUB)
        stub.chmod(0o755)
        patches = [
            mock.patch.dict(os.environ, {"PATH": f"{self.folder}:{os.environ['PATH']}"}),
            mock.patch.object(rexio.time, "sleep"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.rex = rexio.Rex()

    def reply(self, *replies):
        (self.folder / "replies").write_text(json.dumps([list(reply) for reply in replies]))

    def calls(self):
        return [json.loads(line) for line in (self.folder / "calls").read_text().splitlines()]


class Observe(RexCase):
    def observe(self, process, status=None):
        self.reply((["process"], *process), (["program_status"], *(status or [0, '{"records": []}', ""])))
        return self.rex.observe("block:1")

    def test_a_closed_tab_or_finished_program_is_gone(self):
        self.assertEqual(self.observe(NOT_FOUND).state, model.GONE)
        self.assertEqual(self.observe([0, '{"last_exit": {"exit_code": 0}}', ""]).state, model.GONE)

    def test_a_tab_closed_between_the_two_calls_is_gone(self):
        self.assertEqual(self.observe([0, '{"child": {"pid": 1}}', ""], NOT_FOUND).state, model.GONE)

    def test_a_running_program_reports_its_status(self):
        records = json.dumps({"records": [{"state": "blocked", "msg": "許可?"}]})
        self.assertEqual(self.observe([0, '{"child": {"pid": 1}}', ""], [0, records, ""])[:2], ("blocked", "許可?"))

    def test_other_failures_are_errors_not_gone(self):
        for process in ([4, "", "Error: no Rex server is running"], [0, "not json", ""], [3, "", "Error: other"]):
            with self.subTest(process), self.assertRaises(rexio.RexError) as raised:
                self.observe(process)
            self.assertNotIsInstance(raised.exception, rexio.RexNotFound)

    def test_a_missing_rex_command_is_an_error(self):
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent"}), self.assertRaises(rexio.RexError):
            self.rex.observe("block:1")


class Commands(RexCase):
    def test_launch_passes_folder_label_environment_and_command(self):
        self.reply(
            (["run"], 0, '{"window_id": "window:1", "block_ids": ["block:9"]}', ""), (["rename"], 1, "", "Error")
        )
        block_id = self.rex.launch(
            session="session:1", cwd="/w", label="rexh:t:1", title="題", env={"A": "b c"}, command=["claude", "-x", "依頼\n文"]
        )
        self.assertEqual(block_id, "block:9")
        arguments = self.calls()[0][0]
        split = arguments.index("--")
        self.assertEqual(arguments[split + 1 :], ["claude", "-x", "依頼\n文"])
        for part in ("--focus=false", "--keep-open", "rexh:t:1", "/w", "session:1", "A=b c"):
            self.assertIn(part, arguments[:split])
        self.assertEqual(self.calls()[1][0], ["window", "rename", "window:1", "題"])

    def test_send_types_the_text_and_then_presses_enter(self):
        self.reply()
        self.rex.send("block:1", "- 一\n二")
        self.assertEqual(self.calls(), [[["send", "-b", "block:1"], "- 一\n二"], [["send-key", "-b", "block:1", "enter"], ""]])

    def test_capture_and_press(self):
        self.reply((["capture"], 0, " 画面\n", ""))
        self.assertEqual(self.rex.capture("block:1"), " 画面\n")
        self.rex.press("block:1", "down")
        self.assertEqual(
            [arguments for arguments, _ in self.calls()],
            [["capture", "-b", "block:1", "--trim"], ["send-key", "-b", "block:1", "down"]],
        )

    def test_find_looks_in_every_session_and_skips_closed_ones(self):
        blocks = json.dumps({"blocks": [{"block_id": "block:7", "label": "rexh:t:1"}, {"block_id": "block:8"}]})
        self.reply(
            (["ls", "session:closed"], *NOT_FOUND),
            (["block", "session:open"], 0, blocks, ""),
            (["ls"], 0, '{"sessions": [{"session_id": "session:closed"}, {"session_id": "session:open"}]}', ""),
        )
        self.assertEqual(self.rex.find("rexh:t:1"), "block:7")
        self.assertIsNone(self.rex.find("rexh:t:2"))

    def test_close_accepts_a_closed_tab_and_refuses_a_surviving_program(self):
        self.reply((["close"], *NOT_FOUND))
        self.rex.close("block:1")
        self.reply((["close"], 0, "", ""), (["process"], 0, '{"child": {"pid": 1}}', ""))
        with self.assertRaises(rexio.RexError):
            self.rex.close("block:1")


if __name__ == "__main__":
    unittest.main()
