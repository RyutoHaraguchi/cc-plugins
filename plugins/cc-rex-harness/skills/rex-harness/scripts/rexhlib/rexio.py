from __future__ import annotations

import json
import os
import subprocess
import time
from typing import Any, Mapping, Optional, Sequence

from . import model


class RexError(Exception):
    pass


class RexNotFound(RexError):
    pass


NOT_FOUND_EXIT = 3
CALL_TIMEOUT = 30


class Rex:
    def _call(self, *args: str, text: Optional[str] = None) -> str:
        try:
            result = subprocess.run(
                ["rex", *args],
                input=text,
                stdin=subprocess.DEVNULL if text is None else None,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=CALL_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise RexError(f"rex {args[0]} を実行できません: {error}")
        if result.returncode == 0:
            return result.stdout
        message = result.stderr.strip() or f"rex {args[0]} が終了コード {result.returncode} で失敗しました"
        if result.returncode == NOT_FOUND_EXIT and "not found" in message:
            raise RexNotFound(message)
        raise RexError(message)

    def _json(self, *args: str) -> Any:
        output = self._call(*args)
        try:
            return json.loads(output)
        except ValueError:
            raise RexError(f"rex {args[0]} の出力を読めません: {output[:200]}")

    def current_session(self) -> Optional[str]:
        if not os.environ.get("REX_BLOCK"):
            return None
        return self._json("whoami", "--json").get("session_id")

    def sessions(self) -> list[str]:
        return [session["session_id"] for session in self._json("ls", "--json")["sessions"]]

    def find(self, label: str) -> Optional[str]:
        for session in self.sessions():
            try:
                blocks = self._json("block", "ls", "-s", session, "--json")["blocks"]
            except RexNotFound:
                continue
            for block in blocks:
                if block.get("label") == label:
                    return block["block_id"]
        return None

    def launch(
        self, *, session: str, cwd: str, label: str, title: str, env: Mapping[str, str], command: Sequence[str]
    ) -> str:
        variables = [part for name, value in env.items() for part in ("--env", f"{name}={value}")]
        created = self._json(
            "run", "--focus=false", "--keep-open", "--json",
            "--label", label, "-c", cwd, "-s", session, *variables, "--", *command,
        )  # fmt: skip
        try:
            self._call("window", "rename", created["window_id"], title)
        except RexError:
            pass
        return created["block_ids"][0]

    def observe(self, block_id: str) -> model.Observation:
        try:
            process = self._json("block", "call", "-b", block_id, "process")
            if not process.get("child"):
                return model.Observation(model.GONE)
            return model.classify(self._json("block", "call", "-b", block_id, "program_status")["records"])
        except RexNotFound:
            return model.Observation(model.GONE)

    def send(self, block_id: str, text: str) -> None:
        self._call("send", "-b", block_id, text=text)
        time.sleep(0.5)
        self.press(block_id, "enter")

    def press(self, block_id: str, key: str) -> None:
        self._call("send-key", "-b", block_id, key)

    def capture(self, block_id: str) -> str:
        return self._call("capture", "-b", block_id, "--trim")

    def close(self, block_id: str) -> None:
        try:
            self._call("block", "close", block_id)
            process = self._json("block", "call", "-b", block_id, "process")
        except RexNotFound:
            return
        if process.get("child"):
            raise RexError(f"worker のタブ {block_id} を閉じられません")
