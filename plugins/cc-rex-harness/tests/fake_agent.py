#!/usr/bin/env python3
import base64
import json
import os
import re
import shlex
import subprocess
import sys
import termios
import time
import tty

PROMPT = sys.argv[-1]


def status(state, message=""):
    encoded = base64.b64encode(message.encode()).decode()
    sys.stdout.write(f"\x1b]7501;state={state}:app=fake:msg={encoded}\x1b\\")
    sys.stdout.flush()


def report(kind, body):
    line = next(line for line in PROMPT.splitlines() if f"rexh {kind} " in line)
    command = shlex.split(line.split("`")[1])
    environment = {name: os.environ[name] for name in ("HOME", "PATH")}
    subprocess.run([*command[:-1], "--file", "-"], input=body.encode(), check=True, env=environment)


def read_input(path):
    settings = termios.tcgetattr(0)
    tty.setraw(0)
    received = b""
    try:
        while not received.endswith(b"\r"):
            received += os.read(0, 4096)
    finally:
        termios.tcsetattr(0, termios.TCSADRAIN, settings)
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
