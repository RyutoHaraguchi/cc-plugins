import textwrap

CODEX_NOTE = """Note: You’re in a subdirectory of a Git project. Trusting will apply to the
repository root:"""
CODEX_BODY = """Trust this folder? Codex can read, edit, and run files here, subject to your
permission settings. Folder settings can run code automatically, even
without a model request. Continue only if you trust these files. Your trust
decision will be saved."""


def hard_wrap(text, margin, width):
    size = width - len(margin)
    return [margin + text[start : start + size] for start in range(0, len(text), size)]


def flow(text, margin, width):
    return textwrap.wrap(" ".join(text.split()), width, initial_indent=margin, subsequent_indent=margin)


def claude(opened, scope, trusting, width=80):
    what = "folder" if opened == scope else "repository"
    paths = hard_wrap(opened, " ", width)
    if opened != scope:
        paths = [*hard_wrap(scope, " │ ", width), *hard_wrap(f"Opened from {opened}", " │ ", width)]
    marks = " ❯" if trusting else "❯ "
    return _screen(
        [f" Trust this {what}?"],
        paths,
        flow("Files here can run code without asking. Learn more", " ", width),
        [f" {marks[0]} No, exit", f" {marks[1]} Yes, I trust this {what}"],
        [" enter to confirm · esc to cancel"],
    )


def claude_subfolder(scope, trusting=False, width=80):
    return claude(scope, scope, trusting, width).replace("this folder", "this repository")


def codex(opened, scope, trusting, width=80):
    note = []
    if opened != scope:
        note = [[*flow(CODEX_NOTE, "  ", width), *hard_wrap(scope, "  ", width)]]
    marks = "› " if trusting else " ›"
    return _screen(
        ["  Folder access", *hard_wrap(opened, "  ", width)],
        *note,
        flow(CODEX_BODY, "  ", width),
        [f"{marks[0]} 1. Trust and continue", f"{marks[1]} 2. Back to Agent Command Center"],
        ["  enter continue · esc back · ⌃c quit"],
    )


def command(opened, scope, trusting, width=80):
    quoted = claude(opened, scope, trusting, width)
    return f" Bash command\n\n{quoted}\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n\n Esc to cancel\n"


def _screen(*blocks):
    return "\n\n".join("\n".join(block) for block in blocks) + "\n"


SCREENS = {"claude": claude, "codex": codex, "command": command}
