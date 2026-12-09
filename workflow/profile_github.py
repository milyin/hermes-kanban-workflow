"""Supply deployment GitHub App credentials to Hermes and managed Codex commands."""
# Copyright (c) 2026

import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit, urlunsplit

GITHUB = "https://github.com"
BIN = Path("kanban-workflow/code/github-bin")
INSTALLATION_TOKENS = "HERMES_GITHUB_INSTALLATION_TOKENS"
PUSH_DESTINATION = "HERMES_GITHUB_PUSH_DESTINATION"
PUSH_URL = re.compile(r"https://github\.com/[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")
PUSH_REF = re.compile(r"HEAD:(?:refs/heads/)?[A-Za-z0-9_][A-Za-z0-9_./-]*")
SCRATCH_SESSION_FILE = ".test-github-session.json"


def verify_scratch_token(repository, token, environment):
    import github_app

    if not github_app.valid_repo(repository) or not token or any(char.isspace() for char in token):
        raise ValueError("Provide a repository and a managed GitHub App installation token")
    try:
        with gh_environment(environment, token) as env:
            result = subprocess.run(
                ["gh", "api", "installation/repositories?per_page=2"], env=env,
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
            )
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Could not verify the GitHub App installation repositories") from None
    if result.returncode:
        raise ValueError(f"Could not verify the GitHub App installation repositories (gh exited {result.returncode})")
    try:
        response = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise ValueError("GitHub did not return the App installation repository list") from None
    repositories = response.get("repositories", []) if isinstance(response, dict) else []
    if (not isinstance(repositories, list) or len(repositories) != 1
            or not isinstance(repositories[0], dict) or response.get("total_count") != 1
            or str(repositories[0].get("full_name", "")).casefold() != repository.casefold()):
        raise ValueError("The managed GitHub App token must be scoped to the named test repository only")


def scratch_transport(home):
    import github_app

    credential_file = home / SCRATCH_SESSION_FILE
    try:
        credential_file.lstat()
    except FileNotFoundError:
        return None
    try:
        github_app.private_file(credential_file)
        settings = json.loads(credential_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except json.JSONDecodeError:
        raise ValueError("Invalid isolated GitHub test credential file") from None
    repository = settings.get("repository") if isinstance(settings, dict) else None
    token = settings.get("token") if isinstance(settings, dict) else None
    if not github_app.valid_repo(repository) or not isinstance(token, str):
        raise ValueError("Invalid isolated GitHub test credential file")
    return repository.casefold(), token


def scratch_token(home, repository):
    target, token = scratch_transport(home)
    if repository != target:
        raise ValueError("GitHub destination is outside the isolated test repository")
    verify_scratch_token(target, token, command_path(os.environ, home, enabled=False))
    return token


def command_path(environment, home, *, enabled=True):
    directory = str(home / BIN)
    path = [entry for entry in environment.get("PATH", os.defpath).split(os.pathsep)
            if entry != directory]
    if enabled and Path(directory).is_dir():
        path.insert(0, directory)
    return {**environment, "PATH": os.pathsep.join(path)}


def app_config(home):
    import github_app

    with github_app.app_callback():
        return github_app.load_config(home / "kanban-workflow/github-app.yaml")


def mint(home, repository=None):
    import github_app

    with github_app.app_callback():
        config = app_config(home)
        if repository and repository.casefold() == scratch_repository(home):
            return github_app.installation_token(config, repository)
        if repository:
            owner = repository.split("/", 1)[0]
            repository = next((repo for repo in config["repositories"] if repo.split("/", 1)[0].lower() == owner),
                              repository)
        return github_app.deployment_token(config, repository)


def scratch_repository(home):
    from project_policy import read_project_setting

    settings = read_project_setting(home, "scratch-credentials.yaml") or {}
    repository = settings.get("repository")
    if repository is None:
        return None
    if not isinstance(repository, str) or not PUSH_URL.fullmatch(f"{GITHUB}/{repository}"):
        raise ValueError("Invalid scratch-credentials.yaml repository")
    return repository.casefold()


def git_settings(environment, settings):
    env = dict(environment)
    index = int(env.get("GIT_CONFIG_COUNT", "0"))
    for key, value in settings:
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
        index += 1
    env["GIT_CONFIG_COUNT"] = str(index)
    return env


def git_environment(environment, token, url):
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = {key: value for key, value in environment.items()
           if key != "GIT_CURL_VERBOSE" and not key.startswith(("GIT_TRACE", "GCM_TRACE"))}
    env.update(GIT_ASKPASS="/usr/bin/false", GIT_TERMINAL_PROMPT="0")
    # Git URL matching prefers the most specific path. Set these on the actual
    # transport URL, after the caller's command-line config, and clear old headers.
    settings = (
        ("credential.helper", ""),
        (f"credential.{url}.helper", ""),
        ("http.extraHeader", ""),
        (f"http.{url}.extraHeader", ""),
        (f"http.{url}.extraHeader", f"Authorization: Basic {basic}"),
        (f"http.{url}.followRedirects", "false"),
    )
    def git_quote(value):
        return "'" + value.replace("'", "'\\''") + "'"

    parameters = [f"{git_quote(key)}={git_quote(value)}" for key, value in settings]
    env["GIT_CONFIG_PARAMETERS"] = " ".join(filter(None, [env.get("GIT_CONFIG_PARAMETERS"), *parameters]))
    return env


@contextmanager
def gh_environment(environment, token):
    excluded = {"GH_DEBUG", "GH_REPO", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
                "DEBUG", INSTALLATION_TOKENS}
    with tempfile.TemporaryDirectory(prefix="hermes-github-") as directory:
        yield {**{key: value for key, value in environment.items() if key not in excluded},
               "GH_CONFIG_DIR": directory, "GH_HOST": "github.com", "GH_TOKEN": token,
               "GH_NO_UPDATE_NOTIFIER": "1"}


def repository_for_url(url):
    parsed = urlsplit(url.replace("git@github.com:", "ssh://git@github.com/", 1)
                      if url.startswith("git@github.com:") else url)
    if parsed.hostname not in {"github.com", "api.github.com"}:
        return None
    parts = parsed.path.strip("/").split("/")
    if parsed.hostname == "api.github.com" and parts[0] == "repos":
        parts = parts[1:]
    if len(parts) < 2:
        return None
    repo = "/".join(parts[:2]).removesuffix(".wiki.git").removesuffix(".git")
    return repo.lower() if PUSH_URL.fullmatch(f"{GITHUB}/{repo}") else None


def gh_repository(args, environment):
    for index, arg in enumerate(args):
        if arg == "--":
            break
        if arg in {"-R", "--repo"} and index + 1 < len(args):
            return repository_for_url(GITHUB + "/" + args[index + 1].removeprefix("github.com/"))
        if arg.startswith(("--repo=", "-R=")):
            return repository_for_url(GITHUB + "/" + arg.split("=", 1)[1].removeprefix("github.com/"))
    if args and args[0] == "api":
        for arg in args[1:]:
            if arg.lstrip("/").startswith("repos/"):
                return repository_for_url("https://api.github.com/" + arg.lstrip("/"))
    if len(args) > 2 and args[0] in {"issue", "pr", "release", "repo"} and args[2].startswith("https://github.com/"):
        return repository_for_url(args[2])
    if len(args) > 2 and args[0] == "repo" and re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", args[2]):
        return repository_for_url(f"{GITHUB}/{args[2]}")
    try:
        result = subprocess.run(["git", "remote", "get-url", "origin"], env=environment,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return repository_for_url(result.stdout.strip()) if result.returncode == 0 else None


def worker_token(repository):
    tokens = json.loads(os.environ.get(INSTALLATION_TOKENS, "{}"))
    owner = repository.split("/", 1)[0] if repository else None
    return tokens.get(owner, os.environ["GH_TOKEN"])


def check_gh_token_output(args):
    if args[:2] == ["auth", "token"] or (args[:2] == ["auth", "status"]
                                        and {"--show-token", "-t"}.intersection(args[2:])):
        raise ValueError("Displaying the GitHub App token is disabled")


def https_transport(token, remote, url, *, scratch_target=None):
    executable = str(Path(os.environ["HERMES_GIT_EXEC_PATH"]) / "git-remote-https")
    parsed = urlsplit(url)
    env = {key: value for key, value in os.environ.items() if key != INSTALLATION_TOKENS}
    if (expected := env.pop(PUSH_DESTINATION, None)) and expected != url:
        raise ValueError("Git rewrote the pre-approved GitHub push URL; use the approved destination")
    if scratch_target is not None and url.casefold() not in {
        f"{GITHUB}/{scratch_target}.git", f"{GITHUB}/{scratch_target}.wiki.git",
    }:
        raise ValueError("GitHub destination is outside the isolated test repository")
    if parsed.scheme == "https" and parsed.hostname == "github.com" and parsed.port in (None, 443):
        # Authenticate before starting the transport, including for public Wiki reads.
        # Strip credentials in the URL so curl uses the App identity.
        url = urlunsplit(parsed._replace(netloc="github.com"))
        env = git_environment(env, token(repository_for_url(url)), url)
    os.execve(executable, [executable, remote, url], env)


def git_transport_environment(environment, directory, git):
    env = dict(environment)
    if env.get("GIT_EXEC_PATH") != str(directory):
        exec_path = subprocess.check_output([git, "--exec-path"], env=env, text=True).strip()
        env.update(GIT_EXEC_PATH=str(directory), HERMES_GIT_EXEC_PATH=exec_path,
                   PATH=env.get("PATH", os.defpath) + os.pathsep + exec_path)
    return env


@contextmanager
def codex_environment(environment, home, *, require_app=False, repository=None):
    import github_app

    # Keep launchers that read the PEM out of the sandbox. The worker receives only the token.
    environment = command_path(environment, home, enabled=False)
    if not require_app:
        yield environment
        return
    with github_app.app_callback():
        config = app_config(home)
        if repository and repository.casefold() == scratch_repository(home):
            token = github_app.installation_token(config, repository)
            alternate_tokens = {}
        else:
            token, alternate_tokens = github_app.deployment_tokens(config)
    with gh_environment(environment, token) as env:
        directory = Path(env["GH_CONFIG_DIR"])
        module = directory / "profile_github.py"
        shutil.copyfile(__file__, module)
        helper = directory / "git-remote-https"
        command = shlex.join([sys.executable, "-Es", str(module), "worker-git-remote-https"])
        helper.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
        helper.chmod(0o700)
        env = git_transport_environment(env, directory, "git")
        if alternate_tokens:
            binary = shutil.which("gh", path=env["PATH"])
            if not binary:
                raise ValueError("Install gh on the Hermes host")
            helper = directory / "gh"
            command = shlex.join([sys.executable, "-Es", str(module), "worker-gh", binary])
            helper.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
            helper.chmod(0o700)
            env.update(PATH=f"{directory}{os.pathsep}{env['PATH']}",
                       **{INSTALLATION_TOKENS: json.dumps(alternate_tokens)})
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
    approved_push = (name == "git" and args[:2] == ["push", "--"] and len(args) == 4
                     and PUSH_URL.fullmatch(args[2]) and PUSH_REF.fullmatch(args[3]))
    scratch = scratch_transport(home)
    configured = scratch is not None or github_app.configured(home)
    if approved_push and not configured:
        raise ValueError("The pre-approved GitHub push requires the deployment App")
    if not configured:
        os.execv(binary, [binary, *args])
    if name == "git":
        # Let Git resolve the effective remote, including push URLs, instead of parsing arguments.
        # Keep the actual Git exec directory on PATH for Git's other external subcommands.
        env = git_transport_environment(os.environ, home / BIN, binary)
        if approved_push:
            if "https" not in env.get("GIT_ALLOW_PROTOCOL", "https").split(":"):
                raise ValueError("Git configuration forbids the HTTPS push protocol")
            env.update(GIT_ALLOW_PROTOCOL="https", **{PUSH_DESTINATION: args[2]})
        os.execve(binary, [binary, *args], env)
    check_gh_token_output(args)
    repository = gh_repository(args, {**os.environ, "PATH": real_path})
    token = scratch_token(home, repository) if scratch else mint(home, repository)
    with gh_environment(os.environ, token) as env:
        status = subprocess.run([binary, *args], env=env).returncode
    return status if status >= 0 else 128 - status


def main():
    home = Path(__file__).resolve().parents[2]
    name = sys.argv[1] if len(sys.argv) > 1 else ""
    args = sys.argv[2:]
    try:
        if name == "git-remote-https" and len(args) == 2:
            if scratch := scratch_transport(home):
                return https_transport(lambda repo: scratch_token(home, repo), *args, scratch_target=scratch[0])
            return https_transport(lambda repo: mint(home, repo), *args)
        if name == "worker-git-remote-https" and len(args) == 2:
            return https_transport(worker_token, *args)
        if name == "worker-gh" and args:
            binary, *argv = args
            check_gh_token_output(argv)
            token = worker_token(gh_repository(argv, os.environ))
            env = {key: value for key, value in os.environ.items() if key not in {INSTALLATION_TOKENS, "GH_REPO", "GH_DEBUG"}}
            os.execve(binary, [binary, *argv], {**env, "GH_TOKEN": token})
        if name in {"git", "gh"}:
            return cli(home, name, args)
        raise ValueError("Expected git or gh")
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        detail = str(error) if isinstance(error, ValueError) else "GitHub App command failed"
        print(f"GitHub App: {detail}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
