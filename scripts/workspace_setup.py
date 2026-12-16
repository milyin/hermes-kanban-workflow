"""Acquire the project workflow repository."""
# Copyright (c) 2026

from pathlib import Path
import stat
import subprocess
import tempfile

from install_progress import run_stage
from install_ui import progress
from project import github_repo, run_git, validate_git_checkout


ORIGIN_REFS = "refs/remotes/origin/"
WORKPROMPTS_NAME = ".hermes-kanban-project-workflow"


def without_git_suffix(value):
    value = value.rstrip("/")
    return value[:-4] if value.lower().endswith(".git") else value


def github_clone_url(value):
    github_repo(value)
    if "://" in value or value.startswith("git@"):
        return value
    return f"https://github.com/{without_git_suffix(value)}.git"




def workprompts_destination(root, template):
    path = root / WORKPROMPTS_NAME
    if path == template or path.is_symlink() or path.exists() and not path.is_dir():
        raise ValueError(f"The project workflow prompts path {path} is occupied.")
    if path.is_dir() and any(path.iterdir()):
        validate_git_checkout(path)
        verify_independent_checkout(path)
        common = git_common_directory(path)
        template_common = git_common_directory(template)
        if template_common is not None and common.samefile(template_common):
            raise ValueError("Use a separate Git repository for the project workflow.")
    return path


def git_common_directory(path):
    result = run_git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return None if result.returncode else Path(result.stdout.rstrip("\n"))


def verify_independent_checkout(path):
    own = run_git(path, "rev-parse", "--absolute-git-dir")
    shared = git_common_directory(path)
    if own.returncode or shared is None or Path(own.stdout.rstrip("\n")).resolve() != shared.resolve():
        raise ValueError(f"The project workflow destination {path} must be an independent Git checkout.")


def validate_download_checkout(checkout, url):
    validate_git_checkout(checkout)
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
            validate_git_checkout(destination)
            if _has_origin(destination):
                raise ValueError(f"{destination} already has an origin. Enter its GitHub repository to reuse it.")
        else:
            validate_download_checkout(destination, source)
        verify_independent_checkout(destination)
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


def _checkout_branch(checkout, branch, *, existing=False, announce=None, verbose=False):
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
        run_stage(
            "Fetching project workflow branches", f"into {checkout}",
            ["git", "--no-replace-objects", "-C", str(checkout), "fetch", "--prune", "--no-prune-tags",
             "--no-tags", "--no-recurse-submodules", "origin", "+refs/heads/*:refs/remotes/origin/*"],
            verbose=verbose, fallback="Check Git access to the project workflow repository.",
        )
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
            progress(f"Created local branch {branch} from the remote default {default.removeprefix(ORIGIN_REFS)} in {announce}.")
        return
    refs = _git_checked(checkout, "for-each-ref", "--format=%(refname)", ORIGIN_REFS, "refs/tags/",
                        error="Could not inspect the remote Git branch list.").splitlines()
    if any(ref != ORIGIN_REFS + "HEAD" for ref in refs) or existing and git_commit(checkout):
        raise ValueError(f"Branch {branch} is absent and the remote default is unavailable. Select an existing Git branch.")
    _git_checked(checkout, "symbolic-ref", "HEAD", f"refs/heads/{branch}",
                 error=f"Could not select branch {branch} in the empty repository.")
    if announce is not None:
        progress(f"The remote repository is empty. Using branch {branch} in {announce}.")


def _track_branch(checkout, branch):
    for key, value in (("remote", "origin"), ("merge", f"refs/heads/{branch}")):
        _git_checked(checkout, "config", "--local", "--replace-all", f"branch.{branch}.{key}", value,
                     error=f"Could not configure origin tracking for {branch} in {checkout}.")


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


def acquire_workprompts(destination, source, branch="main", *, verbose=False):
    destination = Path(destination)
    branch = branch_name(branch)
    source = github_clone_url(source) if source is not None else None
    state = destination_state(destination, source)
    if state == "checkout":
        if source is None:
            _select_local_branch(destination, branch)
        else:
            _checkout_branch(destination, branch, existing=True, announce=destination, verbose=verbose)
        progress(f"Using the existing project workflow repository at {destination}.")
        return destination
    empty = destination.lstat() if state == "empty" else None
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".hermes-clone-") as temporary:
        checkout = Path(temporary) / "repository"
        if source is None:
            run_stage(
                "Initializing the local project workflow repository", f"at {destination}",
                ["git", "init", "--quiet", "--template=", f"--initial-branch={branch}", str(checkout)],
                fallback="Check Git and write permissions in the installation directory.", verbose=verbose,
            )
        else:
            run_stage(
                "Cloning the project workflow repository", f"into {destination}",
                ["git", "-c", "core.hooksPath=/dev/null", "clone", "--origin", "origin", "--no-local",
                 "--no-checkout", "--", source, str(checkout)],
                fallback="Check Git access to the project workflow repository.", verbose=verbose,
            )
            validate_download_checkout(checkout, source)
            _checkout_branch(checkout, branch, announce=destination)
        publish_download(checkout, destination, empty)
    return destination
