from __future__ import annotations

import re
from typing import NamedTuple, Optional

from . import model


class TrustPrompt(NamedTuple):
    opened: str
    scope: str
    select_key: Optional[str]


class Form(NamedTuple):
    pattern: re.Pattern[str]
    margin: str
    select_key: str


def _flowing(text: str) -> str:
    return r"\s+".join(map(re.escape, text.split()))


CLAUDE_REST = (
    rf"\n {_flowing('Files here can run code without asking. Learn more')}\n\n"
    r"(?:   No, exit\n ❯ Yes, I trust this (?P=what)|(?P<refusing> ❯ No, exit\n   Yes, I trust this (?P=what)))\n\n"
    r" enter to confirm · esc to cancel\s*\Z"
)
CODEX_NOTE = _flowing(
    "Note: You’re in a subdirectory of a Git project. Trusting will apply to the repository root:"
)
CODEX_BODY = _flowing(
    "Trust this folder? Codex can read, edit, and run files here, subject to your permission settings."
    " Folder settings can run code automatically, even without a model request."
    " Continue only if you trust these files. Your trust decision will be saved."
)

REX_MESSAGES = {"claude": "trust this folder", "codex": "startup/trust"}
TOLD = {f"{model.PROMPT_LABEL}{message}" for message in REX_MESSAGES.values()}
FORMS = {
    "claude": (
        Form(
            re.compile(rf"^ Trust this (?P<what>folder)\?\n\n(?P<opened>(?:.+\n)+){CLAUDE_REST}", re.MULTILINE),
            margin=" ",
            select_key="down",
        ),
        Form(
            re.compile(
                r"^ Trust this (?P<what>repository)\?\n\n"
                rf"(?P<scope>(?: │ .+\n)+?) │ Opened from(?: |\n │ )(?P<opened>.+\n(?: │ .+\n)*){CLAUDE_REST}",
                re.MULTILINE,
            ),
            margin=" │ ",
            select_key="down",
        ),
    ),
    "codex": (
        Form(
            re.compile(
                r"^  Folder access\n(?P<opened>(?:.+\n)+?)\n*"
                rf"(?:  {CODEX_NOTE}\n(?P<scope>(?:.+\n)+?)\n*)?"
                rf"  {CODEX_BODY}\n\n"
                r"(?:› 1\. Trust and continue\n  2\. Back to Agent Command Center"
                r"|(?P<refusing>  1\. Trust and continue\n› 2\. Back to Agent Command Center))\n\n"
                r"  enter continue · esc back · ⌃c quit\s*\Z",
                re.MULTILINE,
            ),
            margin="  ",
            select_key="up",
        ),
    ),
}


def read(agent: str, screen: str) -> Optional[TrustPrompt]:
    for form in FORMS[agent]:
        found = form.pattern.search(screen)
        if found:
            parts = found.groupdict()
            opened = _joined(parts["opened"], form.margin)
            scope = _joined(parts["scope"], form.margin) if parts.get("scope") else opened
            return TrustPrompt(opened, scope, form.select_key if parts["refusing"] else None)
    return None


def _joined(lines: str, margin: str) -> str:
    return "".join(line.removeprefix(margin) for line in lines.splitlines())
