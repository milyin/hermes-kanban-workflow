"""Merge upstream template and project workflow updates before refreshing Hermes."""
# Copyright (c) 2026

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

from project import deployment_home, github_repo, workspace_from_home
from template_guard import protect, protect_if_deployed, tracked_paths


SOURCE_REF = "refs/hermes/runtime-source"
PENDING_REF = "refs/hermes/runtime-update-pending"
UPSTREAM_KEY = "hermes.templateUpstream"
UPDATE_ENV = "HERMES_TEMPLATE_UPDATE_COMMIT"


def git(template, *args, check=True, data=None):
    return subprocess.run(
        ["git", "--no-replace-objects", "-C", str(template), *args],
        text=True, capture_output=True, check=check, input=data,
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


def initial_baseline(template, head, legacy_entry):
    if legacy_entry:
        previous = revision(template, "ORIG_HEAD")
        reflog = git(template, "reflog", "-1", "--format=%gs").stdout.strip()
        if (previous and previous != head and reflog.endswith(": Fast-forward") and reflog.startswith("merge ")
                and ancestor(template, previous, head)
                and git(template, "cat-file", "-e", f"{previous}:scripts/template_update.py", check=False).returncode):
            return previous
    return head


def merge(repository, target, *, kind="template"):
    if ancestor(repository, target, "HEAD"):
        return
    result = git(repository, "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "-c",
                 f"user.name=Hermes {kind} update", "-c", "user.email=hermes@localhost", "merge",
                 "--no-edit", "--no-overwrite-ignore", "--", target, check=False)
    if result.stdout:
        print(result.stdout, end="")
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


def update_project_workflow(home, template_branch):
    from workprompts import edit_lock, registered_repository

    repository = registered_repository(home)
    if repository is None:
        return None
    kind = "project workflow"
    with edit_lock(repository):
        if not git(repository, "remote").stdout.strip():
            print(f"Project workflow uses local Git at {repository}.", flush=True)
            return None
        require_clean(repository, kind=kind)
        head, branch = revision(repository), current_branch(repository)
        if not head or not branch:
            raise ValueError(f"Switch the project workflow checkout to its tracking branch before updating: {repository}")
        remote, source, tracking = tracked_upstream(repository, branch)
        validate_upstream(repository, remote, source, tracking, kind)
        upstream = fetch_upstream(repository, remote, source, tracking, head, branch, kind=kind)
        merge(repository, upstream, kind=kind)
        require_clean(repository, kind=kind)
        updated = revision(repository)
    print(f"Updated project workflow to {updated[:12]} on {branch}.", flush=True)
    review_branch = "hermes-project/" + template_branch.removeprefix("hermes-local/")
    return repository, upstream, updated, remote, source, review_branch


def verify_runtime_capture(template, home):
    # The installer may be running under an updater from before package capture.
    baseline = revision(template, SOURCE_REF)
    pending = revision(template, PENDING_REF)
    if baseline and pending:
        from runtime_sources import capture_runtime

        if capture_runtime(template, home, baseline, also_installed=pending) != baseline:
            raise ValueError("Managed runtime files still have uncaptured changes. Rerun ./update.sh with the "
                             "updated template before refreshing Hermes.")


def publish_pull_request(checkout, upstream, head, remote, source, branch, *, project=False):
    label = "Project workflow" if project else "Workflow"
    diff = git(checkout, "diff", "--quiet", "--no-ext-diff", "--no-textconv", upstream, head, "--", check=False)
    if diff.returncode == 0:
        print(f"No local {label.lower()} changes to publish.")
        return
    if diff.returncode != 1:
        diff.check_returncode()

    fetch_url = git(checkout, "remote", "get-url", remote).stdout.strip()
    push_urls = git(checkout, "remote", "get-url", "--push", "--all", remote).stdout.splitlines()
    urls = (fetch_url, *push_urls)
    if not push_urls or any(not url.lower().startswith(("https://github.com/", "ssh://git@github.com/", "git@github.com:"))
                            for url in urls):
        raise ValueError(f"--create-pr requires a GitHub remote for the {label.lower()} checkout.")
    repository = github_repo(fetch_url)
    if any(github_repo(url) != repository for url in push_urls):
        raise ValueError("--create-pr requires matching GitHub fetch and push repositories.")
    if not shutil.which("gh"):
        raise ValueError("Install and sign in to the GitHub CLI (gh) to use --create-pr.")

    base = source.removeprefix("refs/heads/")
    if base == branch:
        raise ValueError("--create-pr requires a different upstream and installation branch.")
    options = ["--repo", f"github.com/{repository}", "--head", branch, "--base", base]
    env = {**os.environ, "GH_PROMPT_DISABLED": "1"}

    def gh(*args, body=None):
        return subprocess.run(
            ["gh", "pr", *args, *options], cwd=checkout, env=env, text=True,
            capture_output=True, check=True, input=body,
        ).stdout.strip()

    def find_open_pr():
        pull_requests = json.loads(gh("list", "--state", "open", "--json",
                                     "url,baseRefName,headRefName,isCrossRepository"))
        return next((pr["url"] for pr in pull_requests
                     if pr["headRefName"] == branch and pr["baseRefName"] == base and not pr["isCrossRepository"]), None)

    url = find_open_pr()
    git(checkout, "push", "--no-follow-tags", "--", remote, f"{head}:refs/heads/{branch}")
    if url is None:
        try:
            if project:
                title = "Publish local Hermes project workflow changes"
                body = "Bring the locally committed project workflow changes into the configured project branch."
            else:
                title = "Backport local Hermes Kanban workflow changes"
                body = "Bring the local managed workflow changes captured by ./update.sh into the shared template."
            url = gh("create", "--title", title, "--body-file", "-", body=body)
        except subprocess.CalledProcessError:
            # GitHub may have created the PR before the CLI reported an error.
            url = find_open_pr()
            if url is None:
                raise
    print(f"{label} pull request: {url}")


def run_update(template, workspace, home, *, legacy_entry, create_pr=False):
    from runtime_sources import capture_runtime

    require_clean(template)
    head = revision(template)
    checkout_branch = current_branch(template)
    if not head or not checkout_branch:
        raise ValueError("The template has a detached HEAD. Switch to its tracking branch before updating.")
    settings = upstream_settings(template, checkout_branch, home.parent.name)
    remote, source, tracking, branch = (settings[key] for key in ("remote", "source", "tracking", "branch"))
    upstream = fetch_upstream(template, remote, source, tracking, head, checkout_branch)

    saved = revision(template, SOURCE_REF)
    pending = revision(template, PENDING_REF)
    if pending and not saved:
        raise ValueError("The unfinished update is missing its runtime source checkpoint.")
    baseline = saved or initial_baseline(template, head, legacy_entry)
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
    protect_if_deployed(template, workspace, home)

    if deployment_home(workspace) != home or workspace_from_home(home) != workspace:
        raise ValueError("The deployment binding changed during the update.")
    project = update_project_workflow(home, branch)
    installer = template / "install.sh"
    if installer.is_symlink() or not installer.is_file():
        raise ValueError("The updated template has no regular install.sh file.")
    installed = revision(template)
    git(template, "update-ref", PENDING_REF, installed)
    result = subprocess.run(["bash", str(installer), "update", str(workspace)],
                            env={**os.environ, UPDATE_ENV: installed})
    if result.returncode:
        return result.returncode
    if revision(template) != installed:
        raise ValueError("The template changed while the installed Hermes workflow was refreshing.")
    git(template, "update-ref", "--stdin", data=f"update {SOURCE_REF} {installed}\ndelete {PENDING_REF} {installed}\n")
    print(f"Installed template revision {installed[:12]} on {branch}.", flush=True)
    if create_pr:
        targets = [(False, (template, upstream, installed, remote, source, branch))]
        if project is not None:
            targets.append((True, project))
        failed = False
        for is_project, target in targets:
            try:
                publish_pull_request(*target, project=is_project)
            except (OSError, ValueError, subprocess.CalledProcessError) as error:
                detail = error.stderr.strip() if isinstance(error, subprocess.CalledProcessError) and error.stderr else str(error)
                print(f"Pull request creation failed for {target[0]} after refreshing Hermes. {detail}", file=sys.stderr)
                failed = True
        return int(failed)
    return 0


def update(template, workspace, *, legacy_entry=False, create_pr=False):
    template, workspace = Path(template).resolve(), Path(workspace).resolve()
    try:
        if Path(git(template, "rev-parse", "--show-toplevel").stdout.strip()).resolve() != template:
            raise ValueError(f"The template directory must be a Git checkout root: {template}")
        home = deployment_home(workspace)
        if not home.is_dir() or home.is_symlink() or workspace_from_home(home) != workspace:
            raise ValueError(f"There is no Hermes deployment bound to {workspace}.")
        lock = git_path(template, "hermes-template-update.lock")
        with lock.open("a") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            return run_update(template, workspace, home, legacy_entry=legacy_entry, create_pr=create_pr)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            detail = error.stderr.strip()
        else:
            detail = str(error)
        print(f"Update failed: {detail}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("template", type=Path)
    parser.add_argument("workspace", type=Path)
    parser.add_argument("--create-pr", action="store_true")
    args = parser.parse_args()
    raise SystemExit(update(args.template, args.workspace, create_pr=args.create_pr))
