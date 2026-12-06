"""Acquire a project workspace checkout alongside the template."""
# Copyright (c) 2026

import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unicodedata

from project import (
    HOME_NAME, WORKSPACE_NAME, deployment_home, github_repo, run_git, require_dedicated_install_parent,
    validate_git_workspace,
)


ORIGIN_REFS = "refs/remotes/origin/"
TEMPLATE_NAME = ".hermes-kanban-workflow"
WORKPROMPTS_NAME = ".hermes-kanban-project-workflow"
DEPLOYMENT_NAMES = frozenset((HOME_NAME, TEMPLATE_NAME, WORKPROMPTS_NAME))


def without_git_suffix(value):
    value = value.rstrip("/")
    return value[:-4] if value.lower().endswith(".git") else value


def github_clone_url(value):
    github_repo(value)
    if "://" in value or value.startswith("git@"):
        return value
    return f"https://github.com/{without_git_suffix(value)}.git"


def workspace_destination(parent):
    parent = Path(parent).resolve(strict=True)
    require_dedicated_install_parent(parent / HOME_NAME)
    destination = parent / WORKSPACE_NAME
    if destination.is_symlink() or destination.exists() and not destination.is_dir():
        raise ValueError(f"The workspace destination {destination} is occupied.")
    deployment_home(destination, external=True)
    return destination


def destination_key(name):
    return unicodedata.normalize("NFC", name).casefold()


def workprompts_destination(workspace, template, value):
    parent = workspace.parent
    path = Path(os.path.abspath(parent / Path(value).expanduser()))
    if path.parent.resolve() != parent:
        raise ValueError(f"Choose a project workflow prompts checkout directly under {parent}.")
    path = parent / path.name
    reserved = {destination_key(workspace.name), HOME_NAME, TEMPLATE_NAME}
    if template.parent == parent:
        reserved.add(destination_key(template.name))
    if (destination_key(path.name) in reserved or path.is_relative_to(template) or template.is_relative_to(path)):
        raise ValueError("Choose a project workflow prompts checkout alongside the project workspace and template.")
    if path.is_symlink() or path.exists() and not path.is_dir():
        raise ValueError(f"The project workflow prompts path {path} is occupied.")
    if path.is_dir() and any(path.iterdir()):
        validate_git_workspace(path)
        common = git_common_directory(path)
        for checkout in (workspace, template):
            checkout_common = git_common_directory(checkout)
            if checkout_common is not None and common is not None and checkout_common.samefile(common):
                raise ValueError(f"Project workflow prompts must use a separate Git repository from {checkout}.")
    return path


def git_common_directory(path):
    result = run_git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return None if result.returncode else Path(result.stdout.rstrip("\n"))


def verify_independent_workspace(path):
    own = run_git(path, "rev-parse", "--absolute-git-dir")
    shared = git_common_directory(path)
    if own.returncode or shared is None or Path(own.stdout.rstrip("\n")).resolve() != shared.resolve():
        raise ValueError(f"The workspace destination {path} must be an independent Git checkout.")


def validate_download_checkout(checkout, url):
    validate_git_workspace(checkout)
    origin = run_git(checkout, "config", "--local", "--get", "remote.origin.url")
    if origin.returncode or github_repo(origin.stdout.rstrip("\n")) != github_repo(url):
        raise ValueError(f"{checkout} must have origin {github_repo(url)}")


def _has_origin(checkout):
    result = run_git(checkout, "config", "--local", "--get", "remote.origin.url")
    if result.returncode not in (0, 1):
        raise ValueError(f"Could not inspect the Git origin for {checkout}.")
    return result.returncode == 0


def destination_state(destination, source):
    if destination.is_symlink() or destination.exists() and not destination.is_dir():
        raise ValueError(f"The destination {destination} is occupied by a different checkout or files.")
    if not destination.exists():
        return "missing"
    if not any(destination.iterdir()):
        return "empty"
    try:
        if source is None:
            validate_git_workspace(destination)
            if _has_origin(destination):
                raise ValueError(f"{destination} already has an origin. Enter its GitHub repository to reuse it.")
        else:
            validate_download_checkout(destination, source)
        verify_independent_workspace(destination)
    except ValueError as error:
        raise ValueError(f"The destination {destination} is occupied by a different checkout or files.") from error
    return "checkout"


def branch_name(value):
    if (not isinstance(value, str) or not value or value == "HEAD" or value.startswith("-")
            or subprocess.run(["git", "check-ref-format", f"refs/heads/{value}"], capture_output=True).returncode):
        raise ValueError("Enter a valid Git branch name, such as main.")
    return value


def git_commit(checkout, ref="HEAD"):
    result = run_git(checkout, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return result.stdout.strip() if result.returncode == 0 else None


def current_branch(checkout):
    result = run_git(checkout, "symbolic-ref", "--quiet", "HEAD")
    return result.stdout.strip().removeprefix("refs/heads/") if result.returncode == 0 else None


def clean_checkout(checkout):
    result = run_git(checkout, "-c", "core.fsmonitor=false", "status", "--porcelain=v1",
                     "--untracked-files=all", "--ignore-submodules=none")
    if result.returncode:
        raise ValueError(f"Could not inspect local Git changes in {checkout}.")
    if result.stdout:
        raise ValueError(f"{checkout} has local changes. Commit or stash them before switching branches or installing defaults.")


def fast_forwardable(checkout, local, remote):
    return run_git(checkout, "merge-base", "--is-ancestor", local, remote).returncode == 0


def _git_checked(checkout, *args, error):
    result = run_git(checkout, *args)
    if result.returncode:
        raise ValueError(error)
    return result.stdout.strip()


def _switch(checkout, *args):
    _git_checked(
        checkout, "-c", "core.hooksPath=/dev/null", "switch", "--no-overwrite-ignore", "--no-recurse-submodules", *args,
        error=f"Could not switch branches safely in {checkout}. Resolve conflicting or ignored local files and retry.",
    )


def _checkout_branch(checkout, branch, *, existing=False, announce=None):
    selected = ORIGIN_REFS + branch
    if existing:
        current = current_branch(checkout)
        if current == branch:
            return
        if current is None:
            raise ValueError(f"{checkout} has a detached HEAD. Preserve that work and check out {branch} before retrying.")
        clean_checkout(checkout)
        if git_commit(checkout, f"refs/heads/{branch}"):
            _switch(checkout, "--", branch)
            return
        _git_checked(checkout, "fetch", "--prune", "--no-prune-tags", "--no-tags", "--no-recurse-submodules", "origin",
                     "+refs/heads/*:refs/remotes/origin/*", error=f"Could not fetch origin branches for {checkout}.")
        if not git_commit(checkout, selected):
            run_git(checkout, "remote", "set-head", "origin", "--auto")
    if git_commit(checkout, selected):
        if existing:
            # Some single-branch clones have no matching origin fetch refspec.
            _switch(checkout, "-c", branch, "--no-track", selected)
            _track_branch(checkout, branch)
        else:
            _switch(checkout, "-C", branch, "--track", selected)
        return

    default = run_git(checkout, "symbolic-ref", "--quiet", ORIGIN_REFS + "HEAD").stdout.strip()
    if default.startswith(ORIGIN_REFS) and git_commit(checkout, default):
        _switch(checkout, "-c", branch, "--no-track", default)
        if announce is not None:
            print(f"Created local branch {branch} from the remote default {default.removeprefix(ORIGIN_REFS)} in {announce}.")
        return
    refs = _git_checked(checkout, "for-each-ref", "--format=%(refname)", ORIGIN_REFS, "refs/tags/",
                        error="Could not inspect the remote Git branch list.").splitlines()
    if any(ref != ORIGIN_REFS + "HEAD" for ref in refs) or existing and git_commit(checkout):
        raise ValueError(f"Branch {branch} is absent and the remote default is unavailable. Select an existing Git branch.")
    _git_checked(checkout, "symbolic-ref", "HEAD", f"refs/heads/{branch}",
                 error=f"Could not select branch {branch} in the empty repository.")
    if announce is not None:
        print(f"The remote repository is empty. Using branch {branch} in {announce}.")


def _track_branch(checkout, branch):
    for key, value in (("remote", "origin"), ("merge", f"refs/heads/{branch}")):
        _git_checked(checkout, "config", "--local", "--replace-all", f"branch.{branch}.{key}", value,
                     error=f"Could not configure origin tracking for {branch} in {checkout}.")


def _clone(source, checkout):
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "clone", "--origin", "origin", "--no-local",
                    "--no-checkout", "--", source, str(checkout)], check=True)


def publish_download(checkout, destination, empty):
    # A fresh destination is reserved with mkdir before the final rename.
    # An existing empty destination must still be the same directory.
    reserved = empty is None
    if reserved:
        try:
            destination.mkdir()
        except FileExistsError as error:
            raise ValueError(f"The destination {destination} appeared during download.") from error
        empty = destination.lstat()
    try:
        before = destination.lstat()
        if (not stat.S_ISDIR(before.st_mode) or (before.st_dev, before.st_ino) != (empty.st_dev, empty.st_ino)
                or any(destination.iterdir())):
            raise ValueError(f"The destination {destination} changed during download.")
        checkout.chmod(stat.S_IMODE(empty.st_mode))
        checkout.rename(destination)
    finally:
        if reserved and checkout.exists():
            try:
                before = destination.lstat()
                if (before.st_dev, before.st_ino) == (empty.st_dev, empty.st_ino):
                    destination.rmdir()
            except OSError:
                pass


def _select_local_branch(checkout, branch):
    current = current_branch(checkout)
    if current == branch:
        return
    if current is None:
        raise ValueError(f"{checkout} has a detached HEAD. Check out {branch} before retrying.")
    clean_checkout(checkout)
    if git_commit(checkout, f"refs/heads/{branch}"):
        _switch(checkout, "--", branch)
    elif git_commit(checkout):
        _switch(checkout, "-c", branch, "--no-track")
    else:
        _git_checked(checkout, "symbolic-ref", "HEAD", f"refs/heads/{branch}",
                     error=f"Could not select branch {branch} in {checkout}.")


def _acquire_checkout(destination, source, branch, *, workspace):
    branch = branch_name(branch)
    source = github_clone_url(source) if source is not None else None
    state = destination_state(destination, source)
    if state == "checkout":
        if source is None:
            _select_local_branch(destination, branch)
        else:
            _checkout_branch(destination, branch, existing=True, announce=destination)
        if workspace and git_commit(destination) is None:
            clean_checkout(destination)
            _commit_empty_workspace(destination)
        return destination
    empty = destination.lstat() if state == "empty" else None
    if source is None:
        print(f"Initializing a local Git repository at {destination}.")
    else:
        print(f"Cloning the GitHub repository into {destination}.")
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".hermes-clone-") as temporary:
        checkout = Path(temporary) / "repository"
        if source is None:
            subprocess.run(["git", "init", "--quiet", "--template=", f"--initial-branch={branch}", str(checkout)], check=True)
        else:
            _clone(source, checkout)
            validate_download_checkout(checkout, source)
            _checkout_branch(checkout, branch, announce=destination)
        if workspace:
            if git_commit(checkout) is None:
                _commit_empty_workspace(checkout)
            deployment_home(destination, external=True)
        publish_download(checkout, destination, empty)
    return destination


def acquire_workspace(parent, source, branch="main"):
    return _acquire_checkout(workspace_destination(parent), source, branch, workspace=True)


def acquire_workprompts(destination, source, branch="main"):
    return _acquire_checkout(Path(destination), source, branch, workspace=False)


def _verify_workprompts_lineage(stage, checkout, branch, before, base):
    if before is None or before == base:
        return
    _git_checked(stage, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--", checkout.as_uri(),
                 f"refs/heads/{branch}", error=f"Could not inspect local branch {branch} in {checkout}.")
    if not base or not fast_forwardable(stage, before, base):
        raise ValueError(f"Local branch {branch} in {checkout} contains work outside the remote history. "
                         "Preserve or publish those commits yourself, then retry with a reconciled branch.")


def _sync_workprompts(checkout, stage, branch, previous, revision):
    if current_branch(checkout) != branch or git_commit(checkout) != previous:
        raise ValueError(f"The local branch in {checkout} changed during setup. Review it and retry.")
    if previous == revision:
        return
    clean_checkout(checkout)
    staged_ref = "refs/hermes/verified-workflow"
    _git_checked(stage, "update-ref", staged_ref, revision, error="Could not retain the verified workflow revision.")
    _git_checked(checkout, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--", stage.as_uri(),
                 f"+{staged_ref}:{ORIGIN_REFS}{branch}",
                 error=f"The workflow branch was verified on GitHub but could not be fetched into {checkout}.")
    if previous is None:
        _switch(checkout, "-C", branch, "--no-track", revision)
    else:
        _git_checked(checkout, "-c", "core.hooksPath=/dev/null", "-c", "submodule.recurse=false",
                     "merge", "--ff-only", "--no-overwrite-ignore", revision,
                     error=f"Could not update {checkout} without overwriting local work. Resolve the conflicts and retry.")
    _track_branch(checkout, branch)


def _workflow_publish_error(branch, result):
    message = f"Could not publish or verify the project workflow defaults on {branch}."
    if not result.returncode:
        return f"{message} The push completed, but GitHub readback did not confirm the defaults. Retry setup."
    detail = result.stderr.lower()
    if any(marker in detail for marker in ("gh006", "gh013", "protected branch", "repository rule")):
        return f"{message} GitHub branch protection or repository rules rejected the push. Choose a writable branch or ask an administrator for access."
    if any(marker in detail for marker in ("authentication failed", "permission denied", "write access", "could not read username", "repository not found", "403")):
        return f"{message} GitHub denied authentication or write access. Sign in with a Git credential that can push to this repository, then retry."
    return f"{message} Check that the selected branch allows pushes, then retry setup."


def publish_workprompts(checkout, branch="main", *, sandbox_policy):
    """Commit missing defaults locally or seed and verify the selected GitHub branch."""
    from workprompts import initialize, missing_defaults

    if not isinstance(sandbox_policy, dict):
        raise ValueError("Provide the default Codex sandbox policy for the project workflow repository.")
    checkout = Path(checkout).resolve(strict=True)
    branch = branch_name(branch)
    validate_git_workspace(checkout)
    verify_independent_workspace(checkout)
    if current_branch(checkout) != branch:
        raise ValueError(f"Check out {branch} in {checkout} before publishing project workflow defaults.")
    if not _has_origin(checkout):
        return initialize(checkout, sandbox_policy=sandbox_policy)
    source = _git_checked(checkout, "config", "--local", "--get", "remote.origin.url",
                          error=f"Configure the GitHub origin for {checkout} before publishing workflow defaults.")
    github_repo(source)
    before = git_commit(checkout)
    ref = f"refs/heads/{branch}"
    for last_attempt in (False, True):
        with tempfile.TemporaryDirectory(dir=checkout.parent, prefix=".workflow-publish-") as temporary:
            stage = Path(temporary) / "repository"
            _clone(source, stage)
            _checkout_branch(stage, branch)
            base = git_commit(stage)
            remote = git_commit(stage, ORIGIN_REFS + branch)
            if remote and not missing_defaults(stage, remote, sandbox_policy=sandbox_policy):
                if before and not missing_defaults(checkout, before, sandbox_policy=sandbox_policy):
                    # No seed is required. Preserve an existing checkout and its local revisions.
                    return checkout
                clean_checkout(checkout)
                _verify_workprompts_lineage(stage, checkout, branch, before, base)
                _sync_workprompts(checkout, stage, branch, before, remote)
                return checkout
            clean_checkout(checkout)
            _verify_workprompts_lineage(stage, checkout, branch, before, base)
            initialize(stage, sandbox_policy=sandbox_policy)
            seed = git_commit(stage)
            pushed = run_git(stage, "push", "--no-verify", "--", "origin", f"{seed}:{ref}")
            verified = run_git(stage, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--", "origin", ref)
            published = git_commit(stage, "FETCH_HEAD") if verified.returncode == 0 else None
            if published and not missing_defaults(stage, published, sandbox_policy=sandbox_policy):
                if pushed.returncode or fast_forwardable(stage, seed, published):
                    _sync_workprompts(checkout, stage, branch, before, published)
                    print(f"Verified the project workflow defaults on the GitHub branch {branch}.")
                    return checkout
            if not published or published == remote or last_attempt:
                raise ValueError(_workflow_publish_error(branch, pushed))
            # A concurrent push moved the branch. Start again from the live branch,
            # filling only the defaults still absent there.


def _commit_empty_workspace(checkout):
    _git_checked(checkout, "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                 "-c", "user.name=Hermes", "-c", "user.email=hermes@localhost", "commit", "--allow-empty",
                 "-m", "Initialize repository", error=f"Could not create an initial local commit in {checkout}.")
