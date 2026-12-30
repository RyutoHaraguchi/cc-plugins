#!/usr/bin/env python3
import base64
import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import termios
import time
import tty

import trust_screens

PROMPT = sys.argv[-1]


def status(state, message="", record_id=""):
    encoded = base64.b64encode(message.encode()).decode()
    fields = "".join(f":{name}={value}" for name, value in (("id", record_id), ("msg", encoded)) if value)
    sys.stdout.write(f"\x1b]7501;state={state}:app=fake{fields}\x1b\\")
    sys.stdout.flush()


def report(kind, body):
    line = next(line for line in PROMPT.splitlines() if f"rexh {kind} " in line)
    command = shlex.split(line.split("`")[1])
    environment = {name: os.environ[name] for name in ("HOME", "PATH")}
    subprocess.run([*command[:-1], "--file", "-"], input=body.encode(), check=True, env=environment)


@contextlib.contextmanager
def raw_input():
    settings = termios.tcgetattr(0)
    tty.setraw(0)
    try:
        yield
    finally:
        termios.tcsetattr(0, termios.TCSADRAIN, settings)


def confirm(form, scope, keys):
    record = {"claude": ("trust this folder", ""), "codex": ("", "startup/trust"), "command": ("rm を許可?", "")}[form]
    trusting, key = form == "codex", b""
    print("準備の出力")
    with raw_input():
        status("blocked", *record)
        while key != b"\r":
            screen = trust_screens.SCREENS[form](os.getcwd(), scope, trusting, shutil.get_terminal_size().columns)
            sys.stdout.write("\x1b[2J\x1b[H" + screen.replace("\n", "\r\n"))
            sys.stdout.flush()
            key = os.read(0, 16)
            append(keys, repr(key))
            trusting ^= key in (b"\x1b[A", b"\x1b[B")
    if not trusting:
        sys.exit(1)
    sys.stdout.write("\x1b[2J\x1b[H")
    status("idle", *record)


def read_input(path):
    received = b""
    with raw_input():
        while not received.endswith(b"\r"):
            received += os.read(0, 4096)
    with open(path, "ab") as log:
        log.write(received[:-1] + b"\n====\n")


def append(path, text):
    with open(path, "a") as file:
        file.write(text + "\n")


ACTIONS = {
    "status": status,
    "sleep": time.sleep,
    "report": report,
    "read": read_input,
    "confirm": confirm,
    "append": append,
    "shell": lambda command: subprocess.run(command, shell=True, check=True),
    "exit": sys.exit,
}


def main():
    attempt = re.search(r"--attempt (\d+)", PROMPT).group(1)
    scripts = json.loads(re.search(r"^SCRIPT (.*)$", PROMPT, re.MULTILINE).group(1))
    for name, *arguments in scripts[attempt]:
        ACTIONS[name](*arguments)
    while True:
        time.sleep(60)


if __name__ == "__main__":
    main()
