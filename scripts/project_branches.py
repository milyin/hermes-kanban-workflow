"""Synchronize project overrides on an installation's own Git branch."""
# Copyright (c) 2026

import os
from pathlib import Path
import re
import secrets
import subprocess

from project import write_runtime_text

BRANCH_KEY = "hermes.projectBranch"
INSTALLATION_ID = Path("kanban-workflow/installation-id")


def installation_id(home):
    path = home / INSTALLATION_ID
    if path.is_file():
        value = path.read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", value):
            raise ValueError(f"Invalid installation ID at {path}")
        return value
    slug = re.sub(r"[^a-z0-9]+", "-", home.parent.name.lower()).strip("-") or "installation"
    value = f"{slug[:48].rstrip('-')}-{secrets.token_hex(4)}"
    write_runtime_text(path, value + "\n")
    return value


def git(repo, *args, check=True):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    for key in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
        env.pop(key, None)
    return subprocess.run(["git", "--no-replace-objects", "-C", str(repo), *args],
                          env=env, text=True, capture_output=True, check=check, timeout=90)


def project_branch(repo):
    value = git(repo, "config", "--local", "--get", BRANCH_KEY, check=False).stdout.strip()
    if not value:
        return None
    if not re.fullmatch(r"hermes-project/[a-z0-9][a-z0-9-]{0,62}", value):
        raise ValueError("Invalid installation branch in the project workflow repository")
    return value


def require_branch(repo, branch):
    current = git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.strip()
    if current != branch:
        raise ValueError(f"Switch the project workflow checkout to its installation branch {branch}")


def installation_branch(home):
    return f"hermes-project/{installation_id(home)}"


def configure_branch(repo, home):
    branch = installation_branch(home)
    recorded = project_branch(repo)
    if recorded:
        if recorded != branch:
            raise ValueError(f"{repo} is already assigned to another Hermes installation.")
        require_branch(repo, branch)
        return branch
    # Start at the current commit so adoption retains unpublished project changes.
    if git(repo, "rev-parse", "--verify", "HEAD", check=False).returncode:
        git(repo, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    else:
        existing = git(repo, "rev-parse", "--verify", f"refs/heads/{branch}", check=False)
        if existing.returncode:
            git(repo, "-c", "core.hooksPath=/dev/null", "switch", "--no-overwrite-ignore",
                "--no-track", "-c", branch)
        else:
            if existing.stdout != git(repo, "rev-parse", "HEAD").stdout:
                raise ValueError(f"The project workflow installation branch {branch} already has other commits")
            git(repo, "-c", "core.hooksPath=/dev/null", "switch", "--no-overwrite-ignore", branch)
    git(repo, "config", "--local", BRANCH_KEY, branch)
    return branch


def commit_workflow_edits(repo):
    """Save direct edits to the project overrides without touching other staged work."""
    branch = project_branch(repo)
    if branch is None:
        return
    require_branch(repo, branch)
    records = git(repo, "status", "--porcelain=v1", "--untracked-files=all", "-z").stdout.split("\0")
    paths = []
    for record in filter(None, records):
        state, name = record[:2], record[3:]
        if state[0] not in (" ", "?"):
            raise ValueError("Commit or unstage the staged project workflow changes before automatic synchronization.")
        path = repo / name
        override = Path(name)
        if any(part.startswith(".") for part in override.parts):
            continue
        if override.suffix not in {".md", ".yaml", ".yml"} and not (
            re.fullmatch(r"[a-z0-9][a-z0-9_-]*/escalate/[^/]+\.log", name)
        ):
            continue
        if path.resolve() != path or state[1] not in ("M", "D", "?"):
            continue
        paths.append(name)
    if not paths:
        return
    git(repo, "add", "--", *paths)
    try:
        git(repo, "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
            "-c", "user.name=Hermes", "-c", "user.email=hermes@localhost",
            "commit", "--only", "-m", "Save project workflow override edits", "--", *paths)
    except subprocess.CalledProcessError:
        git(repo, "reset", "--quiet", "HEAD", "--", *paths, check=False)
        raise


def sync_project_branch(repo, *, pull=True, prepare_push=None):
    """Sync under the project workflow lock, or return a prepared push for the caller."""
    branch = project_branch(repo)
    if branch is None:
        return
    require_branch(repo, branch)
    if not git(repo, "remote", "get-url", "origin", check=False).stdout.strip():
        return
    ref = f"refs/heads/{branch}"
    remote = git(repo, "ls-remote", "--refs", "origin", ref, check=False)
    if remote.returncode:
        raise ValueError(f"Could not read the project workflow branch {branch}. Check Git access and retry.")
    remote_head = remote.stdout.split()[0] if remote.stdout.strip() else None
    head = git(repo, "rev-parse", "HEAD").stdout.strip()
    if remote_head == head:
        return
    if remote_head and pull:
        fetched = git(repo, "fetch", "--no-tags", "--no-recurse-submodules", "--", "origin", ref, check=False)
        if fetched.returncode:
            raise ValueError(f"Could not fetch the project workflow branch {branch}. Retry after restoring Git access.")
        remote_head = git(repo, "rev-parse", "FETCH_HEAD").stdout.strip()
        if git(repo, "merge-base", "--is-ancestor", remote_head, head, check=False).returncode:
            result = git(repo, "-c", "core.hooksPath=/dev/null", "merge", "--ff-only",
                         "--no-overwrite-ignore", remote_head, check=False)
            if result.returncode:
                raise ValueError(f"Could not fast-forward the project workflow branch {branch}. "
                                 "Resolve local edits or reconcile the two histories and retry.")
            return
    if prepare_push is not None:
        return prepare_push(repo, branch, head, remote_head)
    result = git(repo, "push", "--no-follow-tags", "--set-upstream", "--", "origin", f"HEAD:{ref}", check=False)
    if result.returncode:
        raise ValueError(f"Project workflow commits are saved locally. Could not publish {branch} to origin. "
                         "Check credentials or branch history and retry.")
