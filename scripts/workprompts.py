"""Manage committed profile prompts and memory in the project workflow repository."""
# Copyright (c) 2026

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import re
import subprocess
import tempfile


from profile_names import profile_name


# Profiles with initial guidance seeded by the installer.
PROFILES = ("architect", "coordinator", "developer", "reviewer")
WORKPROMPTS_ROOT_FILE = Path("kanban-workflow/workprompts-root")
COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
FACT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,79}")
OCCURRENCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,159}")
DEFAULT_PROMPTS = {
    profile: "# Project guidance\n\nAdd guidance for this profile.\n"
    for profile in PROFILES
}


def filename(profile):
    return f"{profile_name(profile)}/prompt.md"


def _git_args(path, *args):
    return ["git", "--no-replace-objects", "-C", str(path), "-c", "core.fsmonitor=false",
            "-c", f"core.hooksPath={os.devnull}", "-c", "core.filesRefLockTimeout=1000", *args]


def _git_env(index=None):
    env = {
        "PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Hermes", "GIT_AUTHOR_EMAIL": "hermes@localhost",
        "GIT_COMMITTER_NAME": "Hermes", "GIT_COMMITTER_EMAIL": "hermes@localhost",
    }
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return env


def _git(path, *args, data=None, index=None, check=True):
    stdin = {"stdin": subprocess.DEVNULL} if data is None else {"input": data}
    result = subprocess.run(_git_args(path, *args), env=_git_env(index), capture_output=True, **stdin)
    if check and result.returncode:
        # Arguments and Git diagnostics can contain user-controlled config values.
        raise ValueError(f"Git {args[0]} failed in the project workflow prompts repository {path}")
    return result


def _git_text(path, *args, **kwargs):
    return _git(path, *args, **kwargs).stdout.decode("utf-8").rstrip("\n")


def _checkout(path):
    path = Path(path).expanduser().resolve()
    root = _git(path, "rev-parse", "--show-toplevel", check=False)
    if root.returncode or Path(os.fsdecode(root.stdout).rstrip("\n")).resolve() != path:
        raise ValueError(f"Choose a separate Git checkout for project workflow prompts: {path}")
    return path


def _head(path):
    return _git_text(path, "rev-parse", "--quiet", "--verify", "HEAD^{commit}", check=False) or None


def prompt_commit(path):
    revision = _head(_checkout(path))
    if revision is None:
        raise ValueError("The project workflow prompts repository has no committed prompts yet")
    return revision


def _entry(path, revision, name):
    if revision is None:
        return None
    tree = _git(path, "ls-tree", "-z", revision, "--", name).stdout
    if not tree:
        return None
    mode, kind, oid = tree.split(b"\t", 1)[0].decode("ascii").split()
    if kind != "blob" or mode not in {"100644", "100755"}:
        raise ValueError(f"{name} must be a regular file in the project workflow prompts repository")
    return mode, oid


def _read_text(path, name, entry):
    try:
        text = _git(path, "cat-file", "blob", entry[1]).stdout.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"The committed file {name} must contain UTF-8 text") from error
    if "\0" in text:
        raise ValueError(f"The committed file {name} contains a NUL character")
    return text


def read_prompt(path, profile, *, revision=None, required=True):
    name = filename(profile)
    path = _checkout(path)
    revision = _head(path) if revision is None else revision
    if not isinstance(revision, str) or not COMMIT.fullmatch(revision):
        raise ValueError("Provide the complete Git commit ID for the work prompt")
    if _git_text(path, "rev-parse", "--verify", f"{revision}^{{commit}}", check=False) != revision:
        raise ValueError("The specified project workflow prompts revision is unavailable")
    if entry := _entry(path, revision, name):
        return _read_text(path, name, entry)
    if required:
        raise ValueError(f"No committed work prompt for {profile} at {revision}")
    return ""


def read_memory(path, profile, revision, *, include_logs=False):
    profile_name(profile)
    facts, escalations = {}, {}
    memory_dir, escalation_dir = f"{profile}/memory/", f"{profile}/escalate/"
    entries = _git(path, "ls-tree", "-r", "-z", revision, "--", memory_dir, escalation_dir).stdout
    for record in entries.split(b"\0")[:-1]:
        identity, name = record.split(b"\t", 1)
        name = os.fsdecode(name)
        mode, _, oid = identity.decode("ascii").split()
        folder, _, leaf = name.rpartition("/")
        slug, _, suffix = leaf.rpartition(".")
        if not FACT_NAME.fullmatch(slug) or mode not in {"100644", "100755"}:
            continue
        if folder + "/" == memory_dir and suffix == "md":
            facts[slug] = _read_text(path, name, (mode, oid))
        elif folder + "/" == escalation_dir and (suffix == "md" or suffix == "log" and include_logs):
            escalations.setdefault(slug, {})["summary" if suffix == "md" else "log"] = _read_text(
                path, name, (mode, oid))
    return {"facts": facts, "escalations": {slug: entry for slug, entry in escalations.items() if "summary" in entry}}


def _content_bytes(content):
    if not isinstance(content, str) or "\0" in content:
        raise ValueError("Work prompts must contain UTF-8 text without NUL characters")
    try:
        return content.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError("Work prompts must contain valid UTF-8 text") from error


@contextmanager
def edit_lock(path):
    """Serialize checkout updates with managed project commits."""
    git_dir = Path(_git_text(path, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    with (git_dir / "hermes-workprompts.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _check_targets(path, head, names):
    attributes = _git(path, "check-attr", "-z", "filter", "--", *names).stdout.split(b"\0")
    selected = {value.decode("utf-8") for value in attributes[2::3] if value not in (b"unset", b"unspecified")}
    if selected:
        settings = _git(path, "config", "--null", "--list").stdout
        for line in settings.split(b"\0"):
            key, _, value = line.partition(b"\n")
            section, _, option = os.fsdecode(key).rpartition(".")
            if (value and section.startswith("filter.") and section.removeprefix("filter.") in selected
                    and option in {"clean", "smudge", "process"}):
                raise ValueError("An executable Git filter applies to a work prompt")
    for name in names:
        target = path / name
        for parent in Path(name).parents:
            if (path / parent).is_symlink():
                raise ValueError(f"Parent directory of {name} must not be a symbolic link")
        entry = _entry(path, head, name)
        if entry is None and (target.exists() or target.is_symlink()):
            raise ValueError(f"Commit or move the existing {name} before initializing project workflow prompts")
        # A Git index flag such as assume-unchanged can hide local edits from status.
        dirty = entry is not None and (
            target.is_symlink() or not target.is_file()
            or _git_text(path, "hash-object", f"--path={name}", "--", name) != entry[1]
        )
        if dirty or _git(path, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=all",
                         "--", name).stdout:
            raise ValueError(f"{name} has local or staged changes. Commit or move them before editing it")


def _commit_prompts(path, head, changes, message):
    from project_branches import project_branch, require_branch

    if branch := project_branch(path):
        require_branch(path, branch)
    # Build the commit from HEAD plus only the requested files. The user's index is independent.
    with tempfile.TemporaryDirectory(prefix="hermes-workprompts-") as directory:
        index = Path(directory) / "index"
        _git(path, "read-tree", head or "--empty", index=index)
        for name, content in changes.items():
            if content is None:
                _git(path, "update-index", "--force-remove", "--", name, index=index)
                continue
            entry = _entry(path, head, name)
            mode = entry[0] if entry else "100644"
            blob = _git_text(path, "hash-object", "-w", "--stdin", data=content)
            _git(path, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{name}", index=index)
        tree = _git_text(path, "write-tree", index=index)
    parent = ("-p", head) if head else ()
    revision = _git_text(path, "commit-tree", "--no-gpg-sign", tree, *parent, "-m", message)
    old_tree = head or _git_text(path, "hash-object", "-t", "tree", "-w", "--stdin", data=b"")
    old_ref = head or "0" * len(revision)

    args = _git_args(path, "update-ref", "-m", message, "--stdin")
    applied = False
    try:
        with subprocess.Popen(args, env=_git_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True) as update:
            update.stdin.write(f"start\nupdate HEAD {revision} {old_ref}\nprepare\n")
            update.stdin.flush()
            if update.stdout.readline().strip() != "start: ok" or update.stdout.readline().strip() != "prepare: ok":
                raise ValueError("The project workflow prompts repository changed while preparing the commit. Read it again and retry")
            # Git checks the worktree and index before replacing the affected paths.
            _git(path, "read-tree", "--no-sparse-checkout", "-m", "-u", old_tree, revision)
            applied = True
            update.stdin.write("commit\n")
            update.stdin.flush()
            if update.stdout.readline().strip() != "commit: ok":
                raise ValueError("Git could not finish the project workflow prompts commit")
    except (OSError, ValueError):
        current = _head(path)
        if current == revision:
            return revision
        if applied and current == head:
            _git(path, "read-tree", "--no-sparse-checkout", "-m", "-u", revision, old_tree)
        raise
    return revision


def default_files(*, templates=None, sandbox_policy=None):
    supplied = {} if templates is None else templates
    defaults = {filename(profile): _content_bytes(text) for profile, text in {**DEFAULT_PROMPTS, **supplied}.items()}
    if sandbox_policy is not None:
        import yaml

        defaults["codex-sandbox.yaml"] = _content_bytes(yaml.safe_dump(sandbox_policy, sort_keys=False))
        defaults["repositories.yaml"] = b"repositories: {}\n"
    return defaults


def initialize(path, *, templates=None, sandbox_policy=None):
    path = Path(path).expanduser().resolve()
    defaults = default_files(templates=templates, sandbox_policy=sandbox_policy)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not (path / ".git").exists() and not any(path.iterdir()):
        _git(path, "init", "--template=", "--initial-branch=main")
    path = _checkout(path)
    with edit_lock(path):
        head = _head(path)
        missing = {name: content for name, content in defaults.items() if _entry(path, head, name) is None}
        if missing:
            _check_targets(path, head, missing)
            _commit_prompts(path, head, missing, "Initialize project workflow prompts")
    return path


class StalePrompt(ValueError):
    """The checkout advanced after the operator loaded the prompt metadata."""


def update_prompt_locked(path, profile, *, expected_commit, text):
    """Commit a prompt replacement in the registered checkout with edit_lock held."""
    name = filename(profile)
    desired = _content_bytes(text)
    if not desired.strip():
        raise ValueError("Enter a nonempty project prompt")
    head = _head(path)
    if head is None or head != expected_commit:
        raise StalePrompt("Reload the committed project prompt before editing")
    _check_targets(path, head, (name,))
    entry = _entry(path, head, name)
    if entry and _read_text(path, name, entry) == text:
        return head
    return _commit_prompts(path, head, {name: desired}, f"Update {profile} project prompt")


def _escalation_changes(path, head, profile, name, edit):
    summary = f"{profile}/escalate/{name}.md"
    log = f"{profile}/escalate/{name}.log"
    if edit is None:
        return {summary: None, log: None}
    if not isinstance(edit, dict) or not edit or set(edit) - {"summary", "occurrences"}:
        raise ValueError("An escalation needs a summary or occurrences. Use null to resolve it")
    changes = {}
    summary_entry = _entry(path, head, summary)
    log_entry = _entry(path, head, log)
    if "summary" in edit:
        changes[summary] = _content_bytes(edit["summary"])
        if not changes[summary].strip():
            raise ValueError("Write an escalation summary or use null to resolve it")
    elif summary_entry is None:
        raise ValueError(f"Create escalation {name} with a summary before logging occurrences")
    occurrences = edit.get("occurrences", {})
    if not isinstance(occurrences, dict):
        raise ValueError("Supply occurrences as an object keyed by stable event ID")
    history = _read_text(path, log, log_entry) if log_entry else ""
    seen = {line.split("\t")[1] for line in history.splitlines() if line.count("\t") >= 2}
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows = []
    for event_id, observation in occurrences.items():
        if (not OCCURRENCE_ID.fullmatch(event_id) or not isinstance(observation, str)
                or not observation.strip() or "\0" in observation):
            raise ValueError("Use a stable event ID and a nonempty observation for each occurrence")
        if event_id not in seen:
            rows.append(f"{timestamp}\t{event_id}\t{' '.join(observation.split())}\n")
    if rows or log_entry is None:
        prefix = history if not history or history.endswith("\n") else history + "\n"
        changes[log] = _content_bytes(prefix + "".join(rows))
    return changes


def edit_memory(path, profile, *, expected_commit, facts, escalations):
    profile_name(profile)
    if not isinstance(facts, dict) or not isinstance(escalations, dict):
        raise ValueError("Supply facts and escalations as objects keyed by fact name")
    if any(not FACT_NAME.fullmatch(name) for name in (*facts, *escalations)):
        raise ValueError("Use lowercase fact names with letters, digits, hyphens or underscores")
    if not isinstance(expected_commit, str) or not COMMIT.fullmatch(expected_commit):
        raise ValueError("Supply the complete Git revision returned by read")
    path = _checkout(path)
    with edit_lock(path):
        head = _head(path)
        if head is None or _git(path, "merge-base", "--is-ancestor", expected_commit, head, check=False).returncode:
            raise ValueError("The project workflow revision changed. Read the current memory and retry")
        updates = {f"{profile}/memory/{name}.md": None if text is None else _content_bytes(text)
                   for name, text in facts.items()}
        for name, edit in escalations.items():
            updates.update(_escalation_changes(path, head, profile, name, edit))
        changes = {}
        for name, desired in updates.items():
            entry = _entry(path, head, name)
            current = _git(path, "cat-file", "blob", entry[1]).stdout if entry else None
            if current != desired:
                changes[name] = desired
        if changes and head != expected_commit and any(
            _entry(path, head, name) != _entry(path, expected_commit, name) for name in updates
        ):
            raise ValueError("The profile memory or escalation changed. Read the current files and retry")
        from project_branches import sync_project_branch

        if changes:
            _check_targets(path, head, changes)
            head = _commit_prompts(path, head, changes, f"Update {profile} project memory and escalations")
        sync_project_branch(path, pull=False)
        return head


def commit_github_app(path, settings, *, key_installation):
    """Commit the public settings locally, then finish the staged host key import."""
    from github_app import validate_project_config
    import yaml

    name = "github-app.yaml"
    desired = yaml.safe_dump(settings, sort_keys=False).encode("utf-8")
    path = _checkout(path)
    with edit_lock(path):
        head = _head(path)
        if head is None:
            raise ValueError("Initialize the project workflow repository before configuring its GitHub App")
        _check_targets(path, head, (name,))
        entry = _entry(path, head, name)
        had_repositories = False
        if entry:
            stored = _git(path, "cat-file", "blob", entry[1]).stdout
            try:
                config = yaml.safe_load(stored)
                previous = validate_project_config(config)
                had_repositories = "repositories" in config
            except (ValueError, yaml.YAMLError):
                previous = None
        else:
            previous = None
        with key_installation(previous) as install_key:
            revision = head if previous == settings and not had_repositories else _commit_prompts(
                path, head, {name: desired}, "Configure project GitHub App",
            )
            install_key()
            from project_branches import sync_project_branch

            sync_project_branch(path, pull=False)
            return revision


def migrate_github_app_repositories(path):
    """Commit removal of the obsolete setting without staging other project edits."""
    from github_app import validate_project_config
    from project_policy import read_yaml
    import yaml

    path = _checkout(path)
    name = "github-app.yaml"
    with edit_lock(path):
        config = read_yaml(path / name)
        if config is None or "repositories" not in config:
            return None
        head = _head(path)
        _check_targets(path, head, (name,))
        desired = yaml.safe_dump(validate_project_config(config), sort_keys=False).encode("utf-8")
        return _commit_prompts(path, head, {name: desired}, "Use GitHub App installation repository grants")


def recorded_repository(runtime):
    runtime = Path(runtime).expanduser().resolve()
    marker = runtime / WORKPROMPTS_ROOT_FILE
    if not marker.exists() and not marker.is_symlink():
        return None
    if marker.is_symlink() or not marker.is_file() or marker.parent.resolve() != marker.parent:
        raise ValueError(f"The project workflow prompts binding must be a regular file inside {runtime}")
    value = marker.read_text(encoding="utf-8").removesuffix("\n")
    repository = Path(value)
    if not repository.is_absolute() or "\n" in value or repository.resolve() != repository:
        raise ValueError(f"Invalid project workflow prompts binding in {marker}")
    return repository


def registered_repository(runtime):
    repository = recorded_repository(runtime)
    return _checkout(repository) if repository is not None else None


@contextmanager
def binding_lock(runtime, *, blocking=True):
    marker = runtime / WORKPROMPTS_ROOT_FILE
    if marker.parent.resolve() != marker.parent:
        raise ValueError(f"The project workflow prompts binding must be stored inside {runtime}")
    fd = os.open(marker.with_name("workprompts-root.lock"),
                 os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield None
        else:
            yield lock


def register(runtime, path, *, replace=False):
    runtime = Path(runtime).expanduser().resolve()
    path = _checkout(path)
    if path.is_relative_to(runtime) or runtime.is_relative_to(path) or "\n" in str(path):
        raise ValueError("Use a separate project workflow prompts directory outside the Hermes runtime")
    marker = runtime / WORKPROMPTS_ROOT_FILE
    marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with binding_lock(runtime):
        previous = recorded_repository(runtime)
        if previous == path:
            return path
        if previous is not None and not replace:
            raise ValueError(f"The Hermes runtime already uses project workflow prompts from {previous}")
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=marker.parent, delete=False) as out:
            staged = Path(out.name)
            try:
                out.write(str(path) + "\n")
                out.close()
                staged.replace(marker)
            finally:
                staged.unlink(missing_ok=True)
    return path
