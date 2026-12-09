#!/usr/bin/env python3
"""Launch an isolated Hermes test with the worker's managed GitHub credential."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "workflow"))
from deployment import environment
from profile_github import SCRATCH_SESSION_FILE, verify_session_token


def run(home, repository, command):
    token = os.environ.get("GH_TOKEN", "")
    verify_session_token(repository, token, os.environ)
    home = home.resolve()
    scratch = (home / "cache" / "scratch").resolve()
    if not scratch.is_relative_to(home) or any((path / ".git").exists() for path in (scratch, *scratch.parents)):
        raise ValueError("Use a test Hermes home outside Git checkouts")
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = environment(home.parent, home=home)
    for key in list(env):
        if key.startswith(("GIT_", "GH_", "HERMES_GIT_", "HERMES_GITHUB_")) or key in {
            "GITHUB_TOKEN", "GITHUB_ENTERPRISE_TOKEN"
        }:
            del env[key]
    env.update(GH_CONFIG_DIR=str(home / "gh-test"), GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    credential_file = home / SCRATCH_SESSION_FILE
    # Native Hermes subprocesses can scrub credential variables before the
    # scheduled terminal runs. Only the test home's Git wrapper reads this file.
    fd = os.open(credential_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"repository": repository, "token": token}, stream)
        return subprocess.run(command, cwd=home.parent, env=env, check=False).returncode
    finally:
        credential_file.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--repository", required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("provide a setup or gateway command after --")
    try:
        return run(args.home, args.repository, command)
    except (OSError, ValueError) as error:
        print(f"Scratch session: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
