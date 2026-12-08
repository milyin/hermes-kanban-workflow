#!/usr/bin/env python3
"""Authenticate host-side publication with a repository-scoped GitHub App."""
# Copyright (c) 2026

import argparse
import base64
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")
COMMIT = re.compile(r"[0-9a-f]{40}")
TASK_BRANCH = re.compile(r"kanban/t_[0-9a-f]+")
APP_SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")
APP_ID = re.compile(r"[1-9][0-9]*|Iv[0-9A-Za-z.]+")
PROJECT_KEY = Path("kanban-workflow/credentials/github-app.pem")
GH_OPERATIONS = {
    "pr": {"create", "edit", "ready", "merge", "comment", "close", "reopen"},
    "issue": {"create", "edit", "comment", "close"},
}
APP_CALLBACK = ContextVar("github_app_callback", default=False)


class GitHubError(ValueError):
    def __init__(self, path, status=None):
        self.status = status
        detail = f"returned HTTP {status}" if status is not None else "could not confirm the request"
        super().__init__(f"GitHub {detail} for {path.partition('?')[0]}")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def host_only():
    if not APP_CALLBACK.get() and (
        os.environ.get("HERMES_DELEGATED_CHILD_CONTEXT") or os.environ.get("HERMES_KANBAN_TASK")
    ):
        raise ValueError("GitHub App publication must run from the project host outside the worker")


@contextmanager
def app_callback():
    """Allow App authentication while the launcher or reviewer handles its verified PR."""
    state = APP_CALLBACK.set(True)
    try:
        yield
    finally:
        APP_CALLBACK.reset(state)


def default_config():
    home = os.environ.get("HERMES_KANBAN_HOME") or os.environ.get("HERMES_HOME")
    return (Path(home) if home else Path.home() / ".hermes") / "kanban-workflow" / "github-app.yaml"


def private_file(path):
    path = Path(path).expanduser()
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"Use a regular file owned by the operator with mode 0600: {path}")
    return path


def validate_project_config(config):
    required = {"app_id", "slug", "repositories"}
    if not isinstance(config, dict) or not required <= config.keys() <= required | {"installation_id"}:
        raise ValueError("Project github-app.yaml accepts app_id, slug, and repositories, with optional installation_id")
    app_id = config["app_id"]
    slug = config["slug"]
    allowed = config["repositories"]
    if type(app_id) not in (str, int) or not APP_ID.fullmatch(str(app_id)):
        raise ValueError("Provide the public GitHub App ID or client ID")
    if not isinstance(slug, str) or not APP_SLUG.fullmatch(slug):
        raise ValueError("Provide the GitHub App slug for its bot identity")
    if not isinstance(allowed, list) or not allowed or any(not valid_repo(repo) for repo in allowed):
        raise ValueError("List the GitHub App repositories as owner/repo entries")
    repositories = sorted({repo.casefold() for repo in allowed})
    if len(repositories) != len(allowed):
        raise ValueError("List each GitHub App repository once")
    settings = {"app_id": str(app_id), "slug": slug, "repositories": repositories}
    if "installation_id" in config:
        installation_id = config["installation_id"]
        if type(installation_id) not in (str, int) or not re.fullmatch(r"[1-9][0-9]*", str(installation_id)):
            raise ValueError("Provide a numeric GitHub App installation_id")
        settings["installation_id"] = int(installation_id)
    return settings


def project_key_location(home, *, create_directory=False):
    path = Path(home).resolve() / PROJECT_KEY
    directory = path.parent
    if directory.parent.resolve() != directory.parent:
        raise ValueError("Use the host runtime's own kanban-workflow directory for credentials")
    if create_directory:
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            directory.chmod(0o700)
    try:
        info = directory.lstat()
        if (directory.resolve() != directory or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError("Use an owner-only host credentials directory with mode 0700")
    except FileNotFoundError:
        raise ValueError(f"Store the GitHub App private key in the host-only file {path} (mode 0600)") from None
    try:
        repository = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--git-dir"], env={**git_env(), "LC_ALL": "C"},
            stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Could not verify that the host key is outside Git") from None
    if repository.returncode == 0:
        raise ValueError("Store the GitHub App private key outside Git repositories")
    if repository.returncode != 128 or b"not a git repository" not in repository.stderr:
        raise ValueError("Could not verify that the host key is outside Git")
    return path


def _project_key(home):
    path = project_key_location(home)
    try:
        key = private_file(path)
        if key.stat().st_nlink != 1:
            raise ValueError("Store the GitHub App key in a separate host-only file without hard links")
    except FileNotFoundError:
        raise ValueError(f"Store the GitHub App private key in the host-only file {path} (mode 0600)") from None
    return key


def read_project_config(home):
    from project_policy import read_project_setting

    config = read_project_setting(home, "github-app.yaml")
    return None if config is None else validate_project_config(config)


def load_config(path=None):
    host_only()
    from project_policy import read_yaml, recorded_repository

    default = default_config()
    path = default if path is None else Path(path).expanduser()
    runtime_path = path.name == "github-app.yaml" and path.parent.name == "kanban-workflow"
    home = path.parent.parent if runtime_path else None
    if home is not None and recorded_repository(home) is not None:
        config = read_project_config(home)
        if config is None:
            raise ValueError("The bound project workflow checkout has no github-app.yaml. See doc/GITHUB_APP.md.")
        return {**config, "private_key": str(_project_key(home))}
    if path != default and recorded_repository(default.parent.parent) is not None:
        raise ValueError("Use github-app.yaml in the bound project workflow checkout for this deployment")
    if not path.is_file():
        raise ValueError("GitHub App publication requires configuration. See doc/GITHUB_APP.md.")
    config = read_yaml(private_file(path))
    if config is None:
        raise ValueError(f"GitHub App configuration disappeared: {path}")
    if not isinstance(config.get("slug"), str) or not APP_SLUG.fullmatch(config["slug"]):
        raise ValueError("Configure the GitHub App slug")
    repos = config.get("repositories")
    if not isinstance(repos, list) or not repos or any(not valid_repo(repo) for repo in repos):
        raise ValueError("Configure the GitHub App repository allowlist as owner/repo entries")
    if not isinstance(config.get("private_key"), str) or not Path(config["private_key"]).expanduser().is_absolute():
        raise ValueError("Configure an absolute path to the host-only GitHub App private key")
    return config


def valid_repo(value):
    return isinstance(value, str) and REPO.fullmatch(value) and value.rsplit("/", 1)[-1] not in {".", ".."}


def urlsafe(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def command_env():
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "SYSTEMROOT") if key in os.environ}
    shim = str(Path(__file__).resolve().with_name("github-bin"))
    if "PATH" in env:
        env["PATH"] = os.pathsep.join(entry for entry in env["PATH"].split(os.pathsep) if entry != shim)
    return env


def sign(config):
    app_id = str(config.get("app_id", ""))
    if not APP_ID.fullmatch(app_id):
        raise ValueError("Configure the GitHub App ID or client ID")
    key = private_file(config["private_key"])
    now = int(time.time())
    claims = {"iat": now - 60, "exp": now + 480, "iss": app_id}
    unsigned = urlsafe(b'{"alg":"RS256","typ":"JWT"}') + b"." + urlsafe(json.dumps(claims).encode())
    result = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", str(key)], input=unsigned, capture_output=True,
        env=command_env(), timeout=15,
    )
    if result.returncode:
        raise ValueError("OpenSSL could not sign with the configured GitHub App private key")
    return (unsigned + b"." + urlsafe(result.stdout)).decode()


def api(path, bearer, payload=None, *, method=None):
    request = Request("https://api.github.com" + path, method=method,
                      data=None if payload is None else json.dumps(payload).encode(),
                      headers={
                          "Accept": "application/vnd.github+json",
                          "Authorization": f"Bearer {bearer}",
                          "Content-Type": "application/json",
                          "User-Agent": "hermes-kanban-app",
                          "X-GitHub-Api-Version": "2022-11-28",
                      })
    try:
        with build_opener(ProxyHandler({}), NoRedirect).open(request, timeout=20) as response:
            return json.load(response)
    except HTTPError as error:
        raise GitHubError(path, error.code) from None
    except (URLError, TimeoutError, json.JSONDecodeError):
        raise GitHubError(path) from None


def installation_token(config, repository, *, required_permissions=("contents", "pull_requests")):
    host_only()
    if not valid_repo(repository) or repository.casefold() not in {repo.casefold() for repo in config["repositories"]}:
        raise ValueError("Repository is outside the GitHub App allowlist")
    jwt = sign(config)
    slug = config["slug"]
    if api("/app", jwt).get("slug") != slug:
        raise ValueError("The private key did not authenticate the configured GitHub App identity")
    installation = api(f"/repos/{repository}/installation", jwt)
    if installation.get("app_slug") != slug or installation.get("suspended_at"):
        raise ValueError("The configured GitHub App installation is inactive for this repository")
    requested = dict.fromkeys(required_permissions, "write")
    return request_installation_token(jwt, installation, [repository], requested)


def request_installation_token(jwt, installation, repositories, requested):
    request_path = f"/app/installations/{int(installation['id'])}/access_tokens"
    response = api(request_path, jwt, {"repositories": [repo.split("/")[1] for repo in repositories],
                                       "permissions": requested})
    granted = response.get("permissions") or {}
    missing = [permission for permission in requested if granted.get(permission) != "write"]
    if missing:
        raise ValueError("GitHub App requires write permission for " + ", ".join(sorted(missing)))
    return access_token(response)


def access_token(response):
    token = response.get("token")
    if not isinstance(token, str) or not token or any(char.isspace() for char in token):
        raise ValueError("GitHub did not return a usable App installation token")
    return token


def deployment_token(config):
    """Use the deployment's installation grants in full for ordinary GitHub commands."""
    host_only()
    jwt = sign(config)
    slug = config["slug"]
    if api("/app", jwt).get("slug") != slug:
        raise ValueError("The private key did not authenticate the configured GitHub App identity")
    installation_id = config.get("installation_id")
    path = (f"/app/installations/{int(installation_id)}" if installation_id is not None
            else f"/repos/{config['repositories'][0]}/installation")
    installation = api(path, jwt)
    if installation.get("app_slug") != slug or installation.get("suspended_at"):
        raise ValueError("The configured GitHub App installation is inactive")
    return access_token(api(f"/app/installations/{int(installation['id'])}/access_tokens", jwt, {}))


def configured(home):
    from project_policy import recorded_repository

    repository = recorded_repository(home)
    path = (repository / "github-app.yaml" if repository is not None
            else home / "kanban-workflow/github-app.yaml")
    if repository is not None and not repository.is_dir():
        raise ValueError("The bound project workflow checkout is unavailable")
    return path.exists() or path.is_symlink()


def clean_env():
    """Retain the host's runtime settings while stripping personal auth and Git tracing."""
    excluded = {"GH_HOST", "GH_CONFIG_DIR", "GH_REPO", "GH_DEBUG", "DEBUG", "GIT_CURL_VERBOSE",
                "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"}
    return {key: value for key, value in os.environ.items()
            if key not in excluded and not key.startswith(("GIT_TRACE", "GIT_CONFIG", "GCM_TRACE"))}


def run(args, *, env, capture=False, cwd=None):
    try:
        result = subprocess.run(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=180)
    except (OSError, subprocess.SubprocessError):
        raise ValueError(f"Could not run the GitHub App {args[0]} command") from None
    if result.returncode:
        raise ValueError(f"GitHub App {args[0]} command failed (status {result.returncode})")
    return result.stdout.strip() if capture else None


def gh(config, repository, args):
    args = list(args)
    if len(args) < 2 or args[1] not in GH_OPERATIONS.get(args[0], set()):
        raise ValueError("Use an allowed PR or issue operation")
    group, operation, *options = args
    if any(arg.startswith(("--repo", "--hostname", "-R", "--web", "-w")) for arg in options):
        raise ValueError("The GitHub App command supplies the repository and uses the CLI transport")
    if operation != "create" and (not options or not re.fullmatch(r"[1-9][0-9]*", options[0])):
        raise ValueError("Use a numeric PR or issue identifier")
    if group == "pr" and operation == "close" and any(arg.startswith(("--delete-branch", "-d")) for arg in options):
        raise ValueError("Closing a pull request must preserve its branch")
    if operation == "merge" and (
        len(options) != 4 or options[1] not in {"--merge", "--squash", "--rebase"}
        or options[2] != "--match-head-commit" or not COMMIT.fullmatch(options[3])
    ):
        raise ValueError("Merge requires a known method and --match-head-commit SHA")
    if group == "issue":
        token = installation_token(config, repository, required_permissions=("issues",))
    else:
        token = installation_token(config, repository)
    with tempfile.TemporaryDirectory(prefix="hermes-github-config-") as config_dir:
        output = run(["gh", *args, "--repo", repository], cwd=config_dir, capture=True, env={
            **command_env(), "GH_CONFIG_DIR": config_dir, "GH_HOST": "github.com",
            "GH_TOKEN": token, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1",
        })
    if output:
        print(output.replace(token, "[redacted]"))


def git_env():
    return {**command_env(), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_PROTOCOL_FROM_USER": "0",
            "GIT_OPTIONAL_LOCKS": "0"}


def git_read(checkout, *args):
    return run(
        ["git", "-C", str(checkout), "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
        env=git_env(), capture=True,
    )


def host_git_status(checkout):
    """Report working tree changes without executing checkout-configured programs."""
    checkout = Path(checkout).resolve()
    for entry in git_read(checkout, "config", "--null", "--list").split("\0"):
        key, _, value = entry.partition("\n")
        key = key.casefold()
        if value and key.startswith("filter.") and key.endswith((".clean", ".process")):
            raise ValueError("Host verification cannot run a Git clean or process filter configured by the checkout")
    changes = git_read(
        checkout, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=dirty",
    ).splitlines()
    for item in git_read(checkout, "ls-files", "--stage", "-z").split("\0"):
        metadata, _, relative = item.partition("\t")
        if not metadata.startswith("160000 "):
            continue
        submodule = checkout / relative
        if not (submodule / ".git").exists():
            continue
        if submodule.resolve() != submodule or not submodule.is_relative_to(checkout) or submodule == checkout:
            raise ValueError("Host verification requires the submodule checkout to stay inside its parent")
        if Path(git_read(submodule, "rev-parse", "--show-toplevel")).resolve() != submodule:
            raise ValueError("Host verification could not identify the submodule checkout")
        if host_git_status(submodule):
            changes.append(f" M {relative}")
    return changes


def push_candidate(checkout, repository, sha, branch, token):
    host_only()
    if not valid_repo(repository) or not COMMIT.fullmatch(sha) or not TASK_BRANCH.fullmatch(branch):
        raise ValueError("GitHub App push requires a repository, a full commit SHA and its Kanban task branch")
    checkout = Path(checkout)
    env = git_env()
    # Read objects from the candidate while keeping its Git configuration, hooks and
    # network settings out of the credential-bearing process.
    common = Path(run(
        ["git", "-C", str(checkout), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        env=env, capture=True,
    ))
    objects = common / "objects"
    if not objects.is_dir() or os.pathsep in str(objects):
        raise ValueError("The Git candidate object store is unavailable")
    url = f"https://github.com/{repository}.git"
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    with tempfile.TemporaryDirectory(prefix="hermes-push-") as bare:
        run(["git", "init", "--bare", "--template=", bare], env=env)
        run(["git", "-C", bare, "-c", "credential.helper=", "-c", "http.followRedirects=false",
             "--config-env=http.extraHeader=HERMES_APP_GIT_HEADER", "push", "--no-verify", "--",
             url, f"{sha}:refs/heads/{branch}"],
            env={**env, "GIT_ALLOW_PROTOCOL": "https", "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(objects),
                 "HERMES_APP_GIT_HEADER": f"Authorization: Basic {basic}"})


def push(config, repository, sha, branch):
    """Host CLI compatibility for publishing a SHA from the current checkout."""
    host_only()
    if not valid_repo(repository) or not COMMIT.fullmatch(sha) or not TASK_BRANCH.fullmatch(branch):
        raise ValueError("GitHub App push requires a repository, a full commit SHA and its Kanban task branch")
    url = f"https://github.com/{repository}.git"
    if run(["git", "ls-remote", "--get-url", url], env=git_env(), capture=True) != url:
        raise ValueError("The checkout rewrites the GitHub HTTPS URL")
    push_candidate(Path.cwd(), repository, sha, branch, installation_token(config, repository))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("operation", choices=("check", "gh", "push"))
    parser.add_argument("repository")
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    try:
        config = load_config(args.config)
        if args.operation == "gh":
            gh(config, args.repository, args.arguments)
        elif args.operation == "push" and len(args.arguments) == 2:
            push(config, args.repository, *args.arguments)
        elif args.operation == "check" and not args.arguments:
            installation_token(config, args.repository)
            print(f"Verified the GitHub App installation for {config['slug']}[bot] on {args.repository}")
        else:
            parser.error("check takes no extra arguments and push takes SHA and BRANCH")
    except (KeyError, ValueError, OSError, subprocess.SubprocessError) as error:
        detail = "external GitHub App command failed" if isinstance(error, subprocess.SubprocessError) else str(error)
        print(f"GitHub App: {detail}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
