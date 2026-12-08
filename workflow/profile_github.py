"""Supply deployment GitHub App credentials to Hermes and managed Codex commands."""
# Copyright (c) 2026

import base64
from contextlib import contextmanager
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit, urlunsplit

GITHUB = "https://github.com"
BIN = Path("kanban-workflow/code/github-bin")
APPROVALS = (
    "git push to main/master (default branch)",
    "git push --all/--mirror (includes the default branch)",
    "git force push (rewrites remote history)",
    "git force push short flag (rewrites remote history)",
    "gh pr merge (merges a pull request)",
    "gh api write (POST/PUT/PATCH/DELETE or GraphQL mutation)",
    "gh release create/delete",
    "gh release edit (changes a published release)",
)


def command_path(environment, home, *, enabled=True):
    directory = str(home / BIN)
    path = [entry for entry in environment.get("PATH", os.defpath).split(os.pathsep)
            if entry != directory]
    if enabled and Path(directory).is_dir():
        path.insert(0, directory)
    return {**environment, "PATH": os.pathsep.join(path)}


def mint(home):
    import github_app

    with github_app.app_callback():
        return github_app.deployment_token(github_app.load_config(home / "kanban-workflow/github-app.yaml"))


def git_settings(environment, settings):
    env = dict(environment)
    index = int(env.get("GIT_CONFIG_COUNT", "0"))
    for key, value in settings:
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
        index += 1
    env["GIT_CONFIG_COUNT"] = str(index)
    return env


def git_environment(environment, token):
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = {key: value for key, value in environment.items()
           if key != "GIT_CURL_VERBOSE" and not key.startswith(("GIT_TRACE", "GCM_TRACE"))}
    env.update(GIT_ASKPASS="/usr/bin/false", GIT_TERMINAL_PROMPT="0")
    return git_settings(env, (
        (f"credential.{GITHUB}.helper", ""),
        (f"http.{GITHUB}.extraHeader", ""),
        (f"http.{GITHUB}.extraHeader", f"Authorization: Basic {basic}"),
        (f"http.{GITHUB}.followRedirects", "false"),
    ))


@contextmanager
def gh_environment(environment, token):
    excluded = {"GH_DEBUG", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "DEBUG"}
    with tempfile.TemporaryDirectory(prefix="hermes-github-") as directory:
        yield {**{key: value for key, value in environment.items() if key not in excluded},
               "GH_CONFIG_DIR": directory, "GH_HOST": "github.com", "GH_TOKEN": token,
               "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"}


def https_transport(token, remote, url):
    executable = str(Path(os.environ["HERMES_GIT_EXEC_PATH"]) / "git-remote-https")
    parsed = urlsplit(url)
    env = os.environ
    if parsed.scheme == "https" and parsed.hostname == "github.com" and parsed.port in (None, 443):
        # Authenticate before starting the transport, including for public Wiki reads.
        # Strip credentials in the URL so curl uses the App identity.
        url = urlunsplit(parsed._replace(netloc="github.com"))
        env = git_environment(env, token())
    os.execve(executable, [executable, remote, url], env)


def git_transport_environment(environment, directory, git):
    env = dict(environment)
    if env.get("GIT_EXEC_PATH") != str(directory):
        exec_path = subprocess.check_output([git, "--exec-path"], env=env, text=True).strip()
        env.update(GIT_EXEC_PATH=str(directory), HERMES_GIT_EXEC_PATH=exec_path,
                   PATH=env.get("PATH", os.defpath) + os.pathsep + exec_path)
    return env


@contextmanager
def codex_environment(environment, home, *, require_app=False):
    import github_app

    # Keep launchers that read the PEM out of the sandbox. The worker receives only the token.
    environment = command_path(environment, home, enabled=False)
    if not require_app and not github_app.configured(home):
        yield environment
        return
    with gh_environment(environment, mint(home)) as env:
        directory = Path(env["GH_CONFIG_DIR"])
        module = directory / "profile_github.py"
        shutil.copyfile(__file__, module)
        helper = directory / "git-remote-https"
        command = shlex.join([sys.executable, "-Es", str(module), "worker-git-remote-https"])
        helper.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
        helper.chmod(0o700)
        env = git_transport_environment(env, directory, "git")
        # Existing component checkouts may use SSH GitHub remotes.
        yield git_settings(env, (
            ("url.https://github.com/.insteadOf", "git@github.com:"),
            ("url.https://github.com/.insteadOf", "ssh://git@github.com/"),
        ))


def cli(home, name, args):
    import github_app

    real_path = command_path(os.environ, home, enabled=False)["PATH"]
    binary = shutil.which(name, path=real_path)
    if not binary:
        raise ValueError(f"Install {name} on the Hermes host")
    if not github_app.configured(home):
        os.execv(binary, [binary, *args])
    if name == "git":
        # Let Git resolve the effective remote, including push URLs, instead of parsing arguments.
        # Keep the actual Git exec directory on PATH for Git's other external subcommands.
        env = git_transport_environment(os.environ, home / BIN, binary)
        os.execve(binary, [binary, *args], env)
    token = mint(home)
    with gh_environment(os.environ, token) as env:
        result = subprocess.run([binary, *args], env=env, capture_output=True)
    for stream, output in ((sys.stdout, result.stdout), (sys.stderr, result.stderr)):
        stream.buffer.write(output.replace(token.encode(), b"[redacted]"))
    return result.returncode


def approve_writes(home):
    import json
    import yaml

    from deployment import deployment_home, hermes
    from profile_names import installed_profile_names, profile_directory
    from project_policy import read_yaml

    if home != deployment_home(home.parent):
        raise ValueError("Run approve-writes from the installed deployment")
    changes = {}
    for profile in installed_profile_names(home):
        config = read_yaml(profile_directory(home, profile) / "config.yaml") or {}
        current = config.get("command_allowlist", [])
        if isinstance(current, str):
            try:
                current = yaml.safe_load(current)
            except yaml.YAMLError:
                current = None
        if not isinstance(current, list) or any(not isinstance(rule, str) for rule in current):
            raise ValueError(f"Repair command_allowlist for {profile} before adding GitHub approvals")
        missing = [rule for rule in APPROVALS if rule not in current]
        if missing:
            changes[profile] = current + missing
    for profile, rules in changes.items():
        hermes(home.parent, "config", "set", "command_allowlist", json.dumps(rules), profile=profile)


def main():
    home = Path(__file__).resolve().parents[2]
    name = sys.argv[1] if len(sys.argv) > 1 else ""
    args = sys.argv[2:]
    try:
        if name == "git-remote-https" and len(args) == 2:
            return https_transport(lambda: mint(home), *args)
        if name == "worker-git-remote-https" and len(args) == 2:
            return https_transport(lambda: os.environ["GH_TOKEN"], *args)
        if name == "approve-writes" and not args:
            approve_writes(home)
            return 0
        if name in {"git", "gh"}:
            return cli(home, name, args)
        raise ValueError("Expected git, gh, or approve-writes")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        detail = str(error) if isinstance(error, ValueError) else "GitHub App command failed"
        print(f"GitHub App: {detail}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
