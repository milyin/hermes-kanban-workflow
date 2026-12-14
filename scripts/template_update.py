"""Reconcile the installed workflow and the shared upstream Git repository."""
# Copyright (c) 2026

import ast
from contextlib import contextmanager
from difflib import SequenceMatcher
import fcntl
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from urllib.parse import urlencode

from deployment import UNINSTALLED, deployment_home, installation_lock, source_checkout
from project import github_repo
from template_guard import protect, protect_if_deployed, tracked_paths


SOURCE_REF = "refs/hermes/runtime-source"
INSTALLED_REF = "refs/hermes/runtime-installed"
PENDING_REF = "refs/hermes/runtime-update-pending"
PUBLICATION_REF = "refs/hermes/field-service-publication"
PUBLICATION_REPOSITORY = "milyin/hermes-kanban-workflow"
UPSTREAM_KEY = "hermes.templateUpstream"
UPDATE_ENV = "HERMES_TEMPLATE_UPDATE_COMMIT"
MERGE_IDENTITY = ("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                  "-c", "user.name=Hermes workflow update", "-c", "user.email=hermes@localhost")


def git(template, *args, check=True, data=None, raw=False, index=None):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    for key in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
        env.pop(key, None)
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return subprocess.run(
        ["git", "--no-replace-objects", "-C", str(template), *args],
        env=env, text=not raw, capture_output=True, check=check, input=data, timeout=90,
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


def upstream_settings(template, current_branch, installation_name, *, save=True):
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
    if saved.returncode != 0 and save:
        git(template, "config", "--local", UPSTREAM_KEY, json.dumps(settings))
    return settings


class MergeConflict(ValueError):
    def __init__(self, repository, target, paths, *, aborted=False):
        self.target = target
        self.local = revision(repository)
        self.paths = paths
        self.aborted = aborted
        self.pinned_from = None
        message = ("Field Service could not merge without dropping changes. The active workflow is unchanged."
                   if aborted else conflict_instructions(repository, "workflow"))
        super().__init__(message)


def unmerged_paths(repository):
    return [path for path in git(repository, "diff", "--name-only", "--diff-filter=U", "-z").stdout.split("\0") if path]


def merge_text(base, local, incoming):
    """Combine independent token edits that Git's line merge saw as overlapping."""
    tokenize = re.compile(r"\w+|[^\w\s]|\s+").findall
    before, ours, theirs = [tokenize(value) for value in (base, local, incoming)]
    if not before or max(map(len, (before, ours, theirs))) > 2500:
        return None

    def edits(after):
        return {(i, j, tuple(after[a:b]))
                for tag, i, j, a, b in SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
                if tag != "equal"}

    result = []
    end = 0
    start = -1
    for i, j, replacement in sorted(edits(ours) | edits(theirs)):
        if i < end or i == start:
            return None
        result.extend(before[end:i])
        result.extend(replacement)
        start, end = i, j
    return "".join(result + before[end:])


def text_conflict(repository, path):
    entries = git(repository, "--literal-pathspecs", "ls-files", "-u", "-z", "--", path).stdout
    stages = [entry.partition("\t")[0].split() for entry in entries.split("\0") if entry]
    if len(stages) != 3 or len({stage[0] for stage in stages}) != 1 or stages[0][0] not in {"100644", "100755"}:
        return None
    try:
        blobs = [git(repository, "cat-file", "blob", oid, raw=True).stdout.decode("utf-8") for _, oid, _ in stages]
    except UnicodeError:
        return None
    if any("\0" in blob or len(blob) > 40000 for blob in blobs):
        return None
    return blobs


def stage_text_resolution(repository, path, combined):
    if combined is None or any(line.startswith(("<<<<<<< ", "=======", ">>>>>>> ")) for line in combined.splitlines()):
        return False
    if path.endswith(".py"):
        try:
            ast.parse(combined)
        except (SyntaxError, ValueError):
            return False
    file = repository / path
    if file.resolve() != file or not file.is_file():
        return False
    file.write_text(combined, encoding="utf-8", newline="")
    git(repository, "--literal-pathspecs", "add", "--", path)
    return True


def resolve_text_conflict(repository, path):
    blobs = text_conflict(repository, path)
    return blobs is not None and stage_text_resolution(repository, path, merge_text(*blobs))


def matching_paths(names, patterns):
    return [path for path in names.split("\0") if path and any(fnmatchcase(path, rule) for rule in patterns)]


def merge(repository, target, *, keep_local=None, pinned_from="HEAD", resolve_remaining=None):
    if ancestor(repository, target, "HEAD"):
        return
    needs_pins = keep_local and (pinned_from != target or not ancestor(repository, "HEAD", target))
    staged = ("--no-ff", "--no-commit") if needs_pins else ()
    result = git(repository, *MERGE_IDENTITY, "merge", "--no-edit", "--no-overwrite-ignore",
                 *staged, "--", target, check=False)
    if result.stdout:
        print(result.stdout, end="", flush=True)
    if not git_path(repository, "MERGE_HEAD").exists():
        if result.returncode:
            raise ValueError(f"Git could not merge the template while preserving local files. {result.stderr.strip()}")
        return
    paths = unmerged_paths(repository)
    if keep_local is None:
        raise MergeConflict(repository, target, paths)
    try:
        if keep_local:
            changed = git(repository, "diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD").stdout
            pinned = matching_paths(changed, keep_local)
            if pinned:
                git(repository, "--literal-pathspecs", "restore", "--source=" + pinned_from,
                    "--staged", "--worktree", "--", *pinned)
        unresolved = [path for path in unmerged_paths(repository) if not resolve_text_conflict(repository, path)]
        if unresolved and resolve_remaining is not None:
            resolve_remaining(repository, unresolved)
            unresolved = unmerged_paths(repository)
        if not unresolved:
            git(repository, *MERGE_IDENTITY, "commit", "--no-edit")
            print("Merged workflow changes after resolving conflicts and applying local rules.", flush=True)
            return
    except (OSError, ValueError, subprocess.SubprocessError):
        git(repository, "merge", "--abort")
        raise
    git(repository, "merge", "--abort")
    raise MergeConflict(repository, target, unresolved, aborted=True)


def retain_local_files(repository, captured, rules):
    changed = git(repository, "diff", "--name-only", "--no-renames", "-z", captured, "HEAD").stdout
    if pinned := matching_paths(changed, rules):
        git(repository, "--literal-pathspecs", "restore", "--source=" + captured, "--staged", "--worktree", "--", *pinned)
        git(repository, *MERGE_IDENTITY, "commit", "-m", "Retain installation-specific workflow files")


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


def publication_tip(repository, upstream, head, keep_local):
    """Build a publishable tree without including paths reserved for this installation."""
    previous = revision(repository, PUBLICATION_REF)
    pinned = ()
    if keep_local:
        changed = git(repository, "diff", "--name-only", "--no-renames", "-z", upstream, head).stdout
        pinned = matching_paths(changed, keep_local)
    if not pinned and (not previous or ancestor(repository, previous, head)):
        return head
    with tempfile.TemporaryDirectory(prefix="hermes-publication-") as directory:
        index = Path(directory) / "index"
        git(repository, "read-tree", head, index=index)
        if pinned:
            git(repository, "--literal-pathspecs", "restore", "--source=" + upstream, "--staged",
                "--ignore-skip-worktree-bits", "--", *pinned, index=index)
        tree = git(repository, "write-tree", index=index).stdout.strip()

    if previous and ancestor(repository, upstream, previous):
        old_tree = git(repository, "rev-parse", previous + "^{tree}").stdout.strip()
        if old_tree == tree:
            return previous
    # Keep the installed branch out of the public ancestry as well as out of the patch.
    parents = ["-p", upstream]
    if previous and not ancestor(repository, previous, upstream):
        parents.extend(("-p", previous))
    return git(repository, "-c", "user.name=Hermes", "-c", "user.email=hermes@localhost",
               "commit-tree", tree, *parents, "-m", "Prepare shared workflow changes for publication").stdout.strip()


def publication_token(home, checkout, repository, head, previous, *required_permissions):
    from github_app import installation_token, load_config

    permissions = ["contents", *required_permissions]
    revisions = [head, f"^{previous}"] if previous else [head]
    if git(checkout, "rev-list", "--full-history", "-1", *revisions, "--", ".github/workflows/").stdout:
        permissions.append("workflows")
    try:
        config = load_config(home / "kanban-workflow/github-app.yaml")
        return installation_token(config, repository, required_permissions=permissions)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError(f"Field Service could not authenticate the deployment GitHub App for {repository}. "
                         f"Check its configuration, installation access, and write permissions "
                         f"({', '.join(permissions)}). See doc/GITHUB_APP.md. {error}") from None


UNCONFIRMED_REF = object()


class PublicationRefChanged(ValueError):
    """The confirmed target moved or the proposed update is not a fast-forward."""


def push_publication_ref(checkout, send, url, branch, head, expected_head):
    ref = f"refs/heads/{branch}"
    if expected_head is UNCONFIRMED_REF:
        send("push", "--no-follow-tags", "--", url, f"{head}:{ref}")
        return
    if expected_head is not None and not ancestor(checkout, expected_head, head):
        raise PublicationRefChanged("The draft would not advance the confirmed branch. Reconcile it and preview again.")
    # Git checks the explicit lease against the advertised ref and the remote verifies the
    # advertised old value during the ref transaction. The ancestry check preserves fast-forward only.
    try:
        output = send("push", "--porcelain", "--no-follow-tags", f"--force-with-lease={ref}:{expected_head or ''}",
                      "--", url, f"{head}:{ref}")
    except (ValueError, subprocess.SubprocessError) as error:
        advertised = send("ls-remote", "--refs", "--", url, ref)
        if (advertised.partition("\t")[0] or None) != expected_head:
            raise PublicationRefChanged("The confirmed remote branch changed. Preview the push again.") from error
        raise
    # Git can skip the lease when no ref update is needed. A concurrent writer
    # reaching the same head still invalidates confirmation before we touch a PR.
    if expected_head != head and any(line.startswith("=\t") for line in output.splitlines()):
        raise PublicationRefChanged("The confirmed remote branch changed. Preview the push again.")


def push_publication(checkout, repository, branch, head, token, *, expected_head=UNCONFIRMED_REF):
    from github_app import git_env, git_read, run
    from profile_github import git_environment

    url = f"https://github.com/{repository}.git"
    env = git_env()
    objects = git_read(checkout, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    # Use the source objects without applying its Git transport settings or push hooks.
    with tempfile.TemporaryDirectory(prefix="hermes-publication-git-") as directory:
        run(["git", "init", "--bare", "--template=", directory], env=env)
        env = git_environment(env, token, url)
        env.update(GIT_OBJECT_DIRECTORY=objects, GIT_ALLOW_PROTOCOL="https", GH_TOKEN=token)
        push_publication_ref(checkout, lambda *args: run(["git", "-C", directory, *args], env=env, capture=True),
                             url, branch, head, expected_head)


def publish_pull_request(checkout, home, upstream, head, remote, source, branch, describe, *, draft_only=False,
                         expected_head=UNCONFIRMED_REF):
    from github_app import GitHubError, api

    diff = git(checkout, "diff", "--quiet", "--no-ext-diff", "--no-textconv", upstream, head, "--", check=False)
    if diff.returncode == 0:
        return {"head": head, "draft": None} if draft_only else None
    if diff.returncode != 1:
        diff.check_returncode()

    fetch_url = git(checkout, "remote", "get-url", remote).stdout.strip()
    push_urls = git(checkout, "remote", "get-url", "--push", "--all", remote).stdout.splitlines()
    repository = PUBLICATION_REPOSITORY
    if not push_urls or any(github_repo(url) != repository for url in (fetch_url, *push_urls)):
        raise ValueError(f"Field Service can publish only to {repository}. Set the workflow Git origin and retry.")

    base = source.removeprefix("refs/heads/")
    if base == branch:
        raise ValueError("Field Service must publish from the installation branch.")
    token = publication_token(home, checkout, repository, head, upstream, "pull_requests")

    endpoint = f"/repos/{repository}/pulls"
    query = urlencode({"head": f"{repository.split('/')[0]}:{branch}", "base": base, "state": "open"})

    def find_open_pr():
        return next((pr for pr in api(f"{endpoint}?{query}", token)
                     if pr["head"]["ref"] == branch and pr["base"]["ref"] == base
                     and (pr["head"]["repo"] or {}).get("full_name", "").casefold() == repository), None)

    def readback(pr):
        if not pr or pr.get("draft") is not True or pr["head"]["sha"] != head or receipt not in (pr["body"] or ""):
            raise ValueError("Field Service could not verify the draft and its published head.")
        url = f"https://github.com/{repository}/pull/{int(pr['number'])}"
        return {"draft": url, "head": head}

    pr = find_open_pr()
    receipt = f"<!-- hermes-field-service:{head} -->"
    if draft_only and pr and pr.get("draft") is not True:
        raise ValueError("The open Field Service pull request must be a draft before publishing revisions.")
    if pr and pr["head"]["sha"] == head and receipt in (pr["body"] or ""):
        if expected_head is not UNCONFIRMED_REF:
            if expected_head != head:
                raise PublicationRefChanged("The confirmed remote branch changed. Preview the push again.")
            push_publication(checkout, repository, branch, head, token, expected_head=expected_head)
        git(checkout, "update-ref", PUBLICATION_REF, head)
        print(f"Workflow pull request: {pr['html_url']}")
        return readback(pr) if draft_only else None
    title, body = describe(checkout, upstream, head)
    changes = {"title": title, "body": body.rstrip() + f"\n\n{receipt}\n"}
    if draft_only:
        pr = find_open_pr()
        if pr and pr.get("draft") is not True:
            raise ValueError("The open Field Service pull request must be a draft before updating it.")
    if expected_head is UNCONFIRMED_REF:
        push_publication(checkout, repository, branch, head, token)
    else:
        push_publication(checkout, repository, branch, head, token, expected_head=expected_head)
    git(checkout, "update-ref", PUBLICATION_REF, head)
    if pr is None:
        try:
            pr = api(endpoint, token, {**changes, "head": branch, "base": base, "draft": True})
        except GitHubError as error:
            if error.status != 422 or (pr := find_open_pr()) is None:
                raise
            if draft_only and pr.get("draft") is not True:
                raise ValueError("The open Field Service pull request must be a draft before updating it.")
            api(f"{endpoint}/{pr['number']}", token, changes, method="PATCH")
    else:
        api(f"{endpoint}/{pr['number']}", token, changes, method="PATCH")
    print(f"Workflow pull request: {pr['html_url']}")
    return readback(find_open_pr()) if draft_only else None


def run_update(template, root, home, *, downstream, describe=None, keep_local=(), approve_command=None,
               expected_upstream=None, expected_tree=None, quiet=False, reconcile=None):
    from runtime_sources import capture_runtime
    from upgrade_configuration import approval_args, reconcile_upgrade

    if (target := revision(template, "MERGE_HEAD")):
        raise MergeConflict(template, target, unmerged_paths(template))
    require_clean(template)
    head = revision(template)
    checkout_branch = current_branch(template)
    if not head or not checkout_branch:
        raise ValueError("The template has a detached HEAD. Switch to its tracking branch before updating.")
    from project_branches import installation_id

    settings = upstream_settings(template, checkout_branch, installation_id(home))
    remote, source, tracking, branch = (settings[key] for key in ("remote", "source", "tracking", "branch"))
    upstream = fetch_upstream(template, remote, source, tracking, head, checkout_branch)
    if expected_upstream is not None and upstream != expected_upstream:
        raise ValueError("The inbound revision changed. Preview the pull again.")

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
    if expected_tree is not None and git(template, "rev-parse", captured + "^{tree}").stdout.strip() != expected_tree:
        raise ValueError("Managed runtime edits changed. Preview the pull again.")
    if (home / UNINSTALLED).exists() or (home / UNINSTALLED).is_symlink():
        raise ValueError("Workflow is uninstalled.")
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
        rules = keep_local if downstream else ()
        merge(template, captured, keep_local=rules, pinned_from=captured)
        if reconcile is None:
            try:
                merge(template, upstream, keep_local=rules, pinned_from=captured)
            except MergeConflict as conflict:
                conflict.pinned_from = captured
                raise
        else:
            reconcile(template, upstream, captured)
        if downstream and keep_local:
            # An upstream-only pass may have merged changes before these rules were configured.
            retain_local_files(template, captured, keep_local)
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
        result = subprocess.run(["bash", str(installer), "update", *approval_args(approve_command)],
                                env={**os.environ, UPDATE_ENV: installed}, cwd=root, capture_output=quiet)
        if result.returncode:
            return result.returncode
        if revision(template) != installed:
            raise ValueError("The workflow changed while the installed Hermes workflow was refreshing.")
        git(template, "update-ref", "--stdin", data=(
            f"update {SOURCE_REF} {installed}\nupdate {INSTALLED_REF} {installed}\n"
            f"delete {PENDING_REF} {installed}\n"
        ))
        print(f"Installed workflow revision {installed[:12]}.", flush=True)
    else:
        with installation_lock(root):
            reconcile_upgrade(root, home, approve_command=approve_command)
    if describe is not None:
        candidate = publication_tip(template, upstream, installed, keep_local)
        publish_pull_request(template, home, upstream, candidate, remote, source, branch, describe)
    return 0


@contextmanager
def template_lease(template, home, *, blocking=True):
    if template != source_checkout(home):
        raise ValueError("Field Service requires the workflow source inside the Hermes runtime.")
    if Path(git(template, "rev-parse", "--show-toplevel").stdout.strip()).resolve() != template:
        raise ValueError(f"The template directory must be a Git checkout root: {template}")
    if not home.is_dir() or home.is_symlink():
        raise ValueError("The deployment is unavailable.")
    lease = git_path(template, "hermes-template-update.lock")
    fd = os.open(lease, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "a") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode) or os.fstat(file.fileno()).st_nlink != 1:
            raise ValueError("Invalid Field Service lock file.")
        try:
            fcntl.flock(file, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
        else:
            yield True


def update(template, root, *, downstream, describe=None, keep_local=(), on_conflict=None, on_complete=None,
           approve_command=None):
    template, root = Path(template).resolve(), Path(root).resolve()
    try:
        home = deployment_home(root)
        with template_lease(template, home):
            try:
                status = run_update(template, root, home, downstream=downstream, describe=describe, keep_local=keep_local,
                                    approve_command=approve_command)
                if status == 0 and on_complete is not None:
                    on_complete()
                return status
            except MergeConflict as conflict:
                print(f"Update paused: {conflict}", file=sys.stderr)
                if on_conflict is not None:
                    on_conflict(conflict)
                return 1
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            detail = error.stderr.strip()
        else:
            detail = str(error)
        print(f"Update failed: {detail}", file=sys.stderr)
        return 1
