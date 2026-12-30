from __future__ import annotations

import json
import os
from collections.abc import Container
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

CLOCK_SLACK_SECONDS = 5


def find(codex_home: Path, workspace: str, launched_at: float, known: Container[str]) -> Optional[str]:
    launched = datetime.fromtimestamp(launched_at)
    days = {(launched + timedelta(days=offset)).strftime("%Y/%m/%d") for offset in (0, 1)}
    candidates = {
        header["id"]
        for day in days
        for path in (codex_home / "sessions" / day).glob("*.jsonl")
        for header in [_header(path)]
        if header and _matches(header, workspace, launched_at) and header["id"] not in known
    }
    return candidates.pop() if len(candidates) == 1 else None


def _header(path: Path) -> Optional[dict[str, Any]]:
    try:
        with open(path, encoding="utf-8") as lines:
            payload = json.loads(lines.readline())["payload"]
        payload["id"], payload["cwd"], payload["timestamp"]
        return payload
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _matches(header: dict[str, Any], workspace: str, launched_at: float) -> bool:
    if header.get("parent_thread_id") or isinstance(header.get("source"), dict):
        return False
    started = datetime.fromisoformat(header["timestamp"].replace("Z", "+00:00")).timestamp()
    return started >= launched_at - CLOCK_SLACK_SECONDS and os.path.realpath(header["cwd"]) == workspace
