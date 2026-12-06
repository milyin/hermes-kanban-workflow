"""Reconcile the installed workflow and the shared upstream Git repository."""
# Copyright (c) 2026

import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

from deployment import deployment_home, source_checkout
from project import github_repo
from template_guard import protect, protect_if_deployed, tracked_paths


SOURCE_REF = "refs/hermes/runtime-source"
INSTALLED_REF = "refs/hermes/runtime-installed"
PENDING_REF = "refs/hermes/runtime-update-pending"
UPSTREAM_KEY = "hermes.templateUpstream"
UPDATE_ENV = "HERMES_TEMPLATE_UPDATE_COMMIT"


def git(template, *args, check=True, data=None):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    for key in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
        env.pop(key, None)
    return subprocess.run(
        ["git", "--no-replace-objects", "-C", str(template), *args],
        env=env, text=True, capture_output=True, check=check, input=data, timeout=90,
    )


def revision(template, ref="HEAD"):
    return git(template, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False).stdout.strip()


def ancestor(template, older, newer):
    return git(template, "merge-base", "--is-ancestor", older, newer, check=False).returncode == 0


def git_path(template, filename):
    return template / git(template, "rev-parse", "--git-path", filename).stdout.strip()


def conflict_instructions(repository, kind):
    return (f"A {kind} merge is unresolved at {repository}. Resolve the conflicts, stage the files, and commit "
            "the merge, or run git merge --abort there. Then rerun the update.")


def require_clean(repository, *, kind="template"):
    if git_path(repository, "MERGE_HEAD").exists():
        raise ValueError(conflict_instructions(repository, kind))
    if any(git_path(repository, filename).exists()
           for filename in ("rebase-apply", "rebase-merge", "CHERRY_PICK_HEAD", "REVERT_HEAD")):
        raise ValueError(f"Finish the Git operation in the {kind} checkout before updating: {repository}")
    if git(repository, "-c", "core.fsmonitor=false", "status", "--porcelain=v1", "--untracked-files=all",
           "--ignore-submodules=none").stdout:
        raise ValueError(f"The {kind} checkout has local changes. Commit or stash them before updating: {repository}")


def tracked_upstream(repository, branch):
    remote = git(repository, "config", "--get", f"branch.{branch}.remote", check=False).stdout.strip()
    source = git(repository, "config", "--get", f"branch.{branch}.merge", check=False).stdout.strip()
    tracking = git(repository, "for-each-ref", "--format=%(upstream)", f"refs/heads/{branch}").stdout.strip()
    return remote, source, tracking


def validate_upstream(repository, remote, source, tracking, kind):
    if (not remote or remote.startswith("-") or not source.startswith("refs/heads/")
            or not tracking.startswith(f"refs/remotes/{remote}/")
            or any(git(repository, "check-ref-format", ref, check=False).returncode for ref in (source, tracking))
            or git(repository, "config", "--get", f"remote.{remote}.url", check=False).returncode):
        raise ValueError(f"The {kind} branch must track a branch on a configured Git remote: {repository}")


def upstream_settings(template, current_branch, installation_name):
    saved = git(template, "config", "--local", "--get", UPSTREAM_KEY, check=False)
    if saved.returncode == 0:
        settings = json.loads(saved.stdout)
    else:
        remote, source, tracking = tracked_upstream(template, current_branch)
        slug = re.sub(r"[^a-z0-9]+", "-", installation_name.lower()).strip("-") or "installation"
        branch = f"hermes-local/{slug[:64].rstrip('-')}"
        settings = {"remote": remote, "source": source, "tracking": tracking, "branch": branch}
    if not isinstance(settings, dict) or set(settings) != {"remote", "source", "tracking", "branch"} or not all(
            isinstance(value, str) and value for value in settings.values()):
        raise ValueError("The template repository has invalid saved upstream settings.")
    remote, source, tracking, branch = (settings[key] for key in ("remote", "source", "tracking", "branch"))
    validate_upstream(template, remote, source, tracking, "template")
    if not branch.startswith("hermes-local/") or git(template, "check-ref-format", f"refs/heads/{branch}", check=False).returncode:
        raise ValueError("The template repository has an invalid installation branch.")
    if current_branch != branch and revision(template, f"refs/heads/{branch}"):
        raise ValueError(f"Switch the template checkout to {branch} before updating.")
    if saved.returncode != 0:
        git(template, "config", "--local", UPSTREAM_KEY, json.dumps(settings))
    return settings


def merge(repository, target, *, kind="template"):
    if ancestor(repository, target, "HEAD"):
        return
    result = git(repository, "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "-c",
                 f"user.name=Hermes {kind} update", "-c", "user.email=hermes@localhost", "merge",
                 "--no-edit", "--no-overwrite-ignore", "--", target, check=False)
    if result.stdout:
        print(result.stdout, end="", flush=True)
    if result.returncode:
        if git_path(repository, "MERGE_HEAD").exists():
            raise ValueError(conflict_instructions(repository, kind))
        detail = result.stderr.strip()
        raise ValueError(f"Git could not merge the {kind} while preserving local files. {detail}")


def current_branch(repository):
    return git(repository, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.strip()


def fetch_upstream(repository, remote, source, tracking, original_head, branch, *, kind="template"):
    print(f"Fetching the {kind} from {remote}/{source.removeprefix('refs/heads/')}.", flush=True)
    git(repository, "fetch", "--no-tags", "--no-recurse-submodules", "--", remote, f"+{source}:{tracking}")
    if revision(repository) != original_head or current_branch(repository) != branch:
        raise ValueError(f"The {kind} checkout changed during the fetch: {repository}")
    require_clean(repository, kind=kind)
    return revision(repository, tracking)


def verify_runtime_capture(template, home):
    # The installer may be running under an updater from before package capture.
    baseline = revision(template, SOURCE_REF)
    pending = revision(template, PENDING_REF)
    if baseline and pending:
        from runtime_sources import capture_runtime

        if capture_runtime(template, home, baseline, also_installed=pending) != baseline:
            raise ValueError("Managed runtime files still have uncaptured changes. Rerun ./update.sh with the "
                             "updated template before refreshing Hermes.")


def publish_pull_request(checkout, upstream, head, remote, source, branch, describe):
    diff = git(checkout, "diff", "--quiet", "--no-ext-diff", "--no-textconv", upstream, head, "--", check=False)
    if diff.returncode == 0:
        return
    if diff.returncode != 1:
        diff.check_returncode()

    fetch_url = git(checkout, "remote", "get-url", remote).stdout.strip()
    push_urls = git(checkout, "remote", "get-url", "--push", "--all", remote).stdout.splitlines()
    repository = "milyin/hermes-kanban-workflow"
    if not push_urls or any(github_repo(url) != repository for url in (fetch_url, *push_urls)):
        raise ValueError(f"Field Service can publish only to {repository}. Set the workflow Git origin and retry.")
    if not shutil.which("gh"):
        raise ValueError("Install and sign in to the GitHub CLI (gh) to publish Field Service pull requests.")

    base = source.removeprefix("refs/heads/")
    if base == branch:
        raise ValueError("Field Service must publish from the installation branch.")
    options = ["--repo", f"github.com/{repository}", "--head", branch, "--base", base]
    env = {**os.environ, "GH_PROMPT_DISABLED": "1"}

    def gh(*args, body=None):
        return subprocess.run(
            ["gh", "pr", *args], cwd=checkout, env=env, text=True, capture_output=True,
            check=True, input=body, timeout=90,
        ).stdout.strip()

    def find_open_pr():
        pull_requests = json.loads(gh("list", *options, "--state", "open", "--json",
                                     "url,baseRefName,headRefName,headRefOid,isCrossRepository,body"))
        return next((pr for pr in pull_requests
                     if pr["headRefName"] == branch and pr["baseRefName"] == base and not pr["isCrossRepository"]), None)

    pr = find_open_pr()
    receipt = f"<!-- hermes-field-service:{head} -->"
    if pr and pr["headRefOid"] == head and receipt in (pr["body"] or ""):
        print(f"Workflow pull request: {pr['url']}")
        return
    title, body = describe(checkout, upstream, head)
    body = body.rstrip() + f"\n\n{receipt}\n"
    git(checkout, "push", "--no-follow-tags", "--", remote, f"{head}:refs/heads/{branch}")
    if pr:
        gh("edit", pr["url"], "--repo", f"github.com/{repository}", "--title", title, "--body-file", "-", body=body)
    else:
        try:
            url = gh("create", *options, "--draft", "--title", title, "--body-file", "-", body=body)
        except subprocess.CalledProcessError:
            pr = find_open_pr()
            if pr is None:
                raise
            url = pr["url"]
        print(f"Workflow pull request: {url}")
        return
    print(f"Workflow pull request: {pr['url']}")


def run_update(template, root, home, *, downstream, describe=None):
    from runtime_sources import capture_runtime

    require_clean(template)
    head = revision(template)
    checkout_branch = current_branch(template)
    if not head or not checkout_branch:
        raise ValueError("The template has a detached HEAD. Switch to its tracking branch before updating.")
    from project_branches import installation_id

    identity = installation_id(home) if template == source_checkout(home) else home.parent.name
    settings = upstream_settings(template, checkout_branch, identity)
    remote, source, tracking, branch = (settings[key] for key in ("remote", "source", "tracking", "branch"))
    upstream = fetch_upstream(template, remote, source, tracking, head, checkout_branch)

    saved = revision(template, SOURCE_REF)
    pending = revision(template, PENDING_REF)
    if pending and not saved:
        raise ValueError("The unfinished update is missing its runtime source checkpoint.")
    baseline = saved or head
    previously_installed = revision(template, INSTALLED_REF)
    if not previously_installed:
        previously_installed = baseline
        git(template, "update-ref", INSTALLED_REF, previously_installed)
    captured = capture_runtime(template, home, baseline, also_installed=pending or None)
    if revision(template, captured) != captured:
        raise ValueError("Could not verify the captured runtime source commit.")
    git(template, "update-ref", SOURCE_REF, captured)

    guarded = not template.stat().st_mode & 0o222
    try:
        if guarded:
            directories, files = tracked_paths(template)
            for path in [*directories, *files]:
                path.chmod(stat.S_IMODE(path.stat().st_mode) | stat.S_IWUSR)
        if checkout_branch != branch:
            start = baseline if not saved else head
            git(template, "-c", "core.hooksPath=/dev/null", "switch", "--no-track", "-c", branch, start)
        merge(template, captured)
        merge(template, upstream)
        require_clean(template)
    finally:
        if guarded and not git_path(template, "MERGE_HEAD").exists():
            protect(template)
    protect_if_deployed(template, root, home)

    if deployment_home(root) != home:
        raise ValueError("The deployment changed during the update.")
    installed = revision(template)
    if downstream and (installed != previously_installed or pending):
        installer = template / "install.sh"
        if installer.is_symlink() or not installer.is_file():
            raise ValueError("The updated workflow has no regular install.sh file.")
        git(template, "update-ref", PENDING_REF, installed)
        result = subprocess.run(["bash", str(installer), "update"],
                                env={**os.environ, UPDATE_ENV: installed}, cwd=root)
        if result.returncode:
            return result.returncode
        if revision(template) != installed:
            raise ValueError("The workflow changed while the installed Hermes workflow was refreshing.")
        git(template, "update-ref", "--stdin", data=(
            f"update {SOURCE_REF} {installed}\nupdate {INSTALLED_REF} {installed}\n"
            f"delete {PENDING_REF} {installed}\n"
        ))
        print(f"Installed workflow revision {installed[:12]}.", flush=True)
    if describe is not None:
        publish_pull_request(template, upstream, installed, remote, source, branch, describe)
    return 0


def update(template, root, *, downstream, describe=None):
    template, root = Path(template).resolve(), Path(root).resolve()
    try:
        if template != source_checkout(deployment_home(root)):
            raise ValueError("Field Service requires the workflow source inside the Hermes runtime.")
        if Path(git(template, "rev-parse", "--show-toplevel").stdout.strip()).resolve() != template:
            raise ValueError(f"The template directory must be a Git checkout root: {template}")
        home = deployment_home(root)
        if not home.is_dir() or home.is_symlink():
            raise ValueError(f"There is no Hermes deployment bound to {root}.")
        lock = git_path(template, "hermes-template-update.lock")
        with lock.open("a") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            return run_update(template, root, home, downstream=downstream, describe=describe)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            detail = error.stderr.strip()
        else:
            detail = str(error)
        print(f"Update failed: {detail}", file=sys.stderr)
        return 1
