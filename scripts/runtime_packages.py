"""Install the template's managed shared code and role skills."""
# Copyright (c) 2026

from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath
import stat
import tempfile
import unicodedata

from field_service_settings import PROFILE, directions


WORKFLOW_FILES = (
    "codex_runner.py", "codex_session.py", "repository.py", "kanban.py", "github_app.py", "roles.py", "role_evidence.py",
    "references.py", "components.py", "worker_sandbox.py", "evidence_only.py",
    "board_settings.py", "profile_github.py", "command_approvals.py", "worker.py", "worker_contract.py",
    "review_contracts.py", "copilot_runner.py", "card_settings.py", "upgrade_configuration.py", "github_signature.py",
    "profile_history.py", "profile_report.py", "host_admission.py", "admission_policy.py", "comment_text.py",
    "handoff_evidence.py", "model_choices.py", "worker_progress.py",
)
PROJECT_FILES = (
    "deployment.py", "field_service.py", "field_service_conflicts.py", "field_service_settings.py",
    "hermes_dashboard.py", "profile_names.py", "project_service.py", "service_guard.py",
    "project.py", "project_branches.py", "project_policy.py", "runtime_packages.py", "runtime_sources.py",
    "template_guard.py", "template_update.py", "workprompts.py", "worker_settings.py", "project_setup.py", "install_ui.py",
    "workflow_arguments.py",
)
LAUNCHER_FILES = {name: name for name in ("env.sh", ".hermes-env.sh", "update.sh", "quota.sh", "setup.sh")}
LAUNCHER_FILES["session.sh"] = "workflow/session.sh"
LAUNCHER_FILES["workflow"] = "scripts/workflow"
PREVIOUSLY_UNPACKAGED = {*(LAUNCHER_FILES.keys() - {"setup.sh", "workflow"}), "hermes_dashboard.py", "runtime_packages.py", "runtime_sources.py",
                         "template_guard.py", "template_update.py", "create-issue-task.sh"}
RETIRED_BUILTINS = {
    "wiki_reports.py": "workflow/wiki_reports.py",
    "worker_github.py": "workflow/worker_github.py",
    "publication.py": "workflow/publication.py",
    "create-issue-task.sh": "workflow/create-issue-task.sh",
}


@dataclass(frozen=True)
class ProfileDistribution:
    description: str
    model: str
    extra_skills: tuple = ()


PROFILE_DISTRIBUTIONS = {
    "developer": ProfileDistribution("Runs Codex for Kanban development tasks.", "gpt-6.1-terra"),
    "reviewer": ProfileDistribution("Independently reviews Kanban deliverables.", "gpt-6.2-sol", ("sdlc-review",)),
    "coordinator": ProfileDistribution("Coordinates the existing project backlog and releases.", "gpt-6.2-sol"),
    "architect": ProfileDistribution("Sets technical direction and reports to the operator.", "gpt-6.2-sol"),
}
FIELD_SERVICE_DISTRIBUTION = ProfileDistribution("Maintains the installed Hermes Kanban workflow.", "gpt-6.2-sol")


def profile_distributions(home):
    enabled = directions(home)
    if any(enabled.values()):
        return {**PROFILE_DISTRIBUTIONS, PROFILE: FIELD_SERVICE_DISTRIBUTION}
    return PROFILE_DISTRIBUTIONS


CODE_ROOT = Path("kanban-workflow/code")
OWNERSHIP_FILE = Path("kanban-workflow/runtime-packages.json")
BUILTINS = {**{name: f"workflow/{name}" for name in WORKFLOW_FILES},
            **{name: f"scripts/{name}" for name in PROJECT_FILES}, **LAUNCHER_FILES, **RETIRED_BUILTINS}
SKILL_ROOTS = {role: Path(f"profiles/{role}/skills/hermes-kanban-{role}") for role in PROFILE_DISTRIBUTIONS}
DASHBOARD_PLUGIN = "hermes-kanban-workflow"
DASHBOARD_ROOT = Path("plugins") / DASHBOARD_PLUGIN
DASHBOARD_SOURCE = "workflow/dashboard"
RETIRED_SKILLS = {"architect", "coordinator", "developer"}


def ignored(name):
    return name == "__pycache__" or name.endswith((".pyc", ".pyo"))


def info(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def check_directory(path):
    details = info(path)
    if details is not None and not stat.S_ISDIR(details.st_mode):
        raise ValueError(f"Expected a regular directory at {path}")
    return details is not None


def check_parents(root, path):
    check_directory(root)
    for directory in reversed(path.parent.relative_to(root).parents):
        check_directory(root / directory)
    check_directory(path.parent)


def read_file(path):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as file:
            details = os.fstat(file.fileno())
            if stat.S_ISREG(details.st_mode) and details.st_nlink == 1:
                return file.read(), 0o700 if details.st_mode & 0o111 else 0o600
    except OSError as error:
        raise ValueError(f"Expected a single-link regular managed file at {path}") from error
    raise ValueError(f"Expected a single-link regular managed file at {path}")


def read_tree(path):
    if check_directory(path):
        for entry in sorted(path.iterdir()):
            if ignored(entry.name):
                continue
            if entry.name.casefold() == ".git":
                raise ValueError(f"A managed package cannot contain Git metadata at {entry}")
            if entry.is_dir() and not entry.is_symlink():
                yield from read_tree(entry)
            else:
                yield entry, read_file(entry)


def managed_source(relative):
    path = PurePosixPath(relative)
    if (str(path) != relative or path.is_absolute() or ".." in path.parts or "\\" in relative
            or any(ignored(part) or part.casefold() == ".git" for part in path.parts)):
        return None
    if path.is_relative_to(CODE_ROOT) and path != CODE_ROOT:
        tail = path.relative_to(CODE_ROOT).as_posix()
        return BUILTINS.get(tail, f"workflow/code/{tail}")
    if path.is_relative_to(DASHBOARD_ROOT) and path != DASHBOARD_ROOT:
        return f"{DASHBOARD_SOURCE}/{path.relative_to(DASHBOARD_ROOT).as_posix()}"
    for role, root in SKILL_ROOTS.items():
        if path.is_relative_to(root) and path != root:
            return f"workflow/skills/{role}/{path.relative_to(root).as_posix()}"
    return None


def read_state(home):
    path = home / OWNERSHIP_FILE
    check_parents(home, path)
    if info(path) is None:
        return None
    try:
        state = json.loads(read_file(path)[0])
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Invalid managed package ownership at {path}") from error
    if (not isinstance(state, dict) or set(state) != {"version", "files", "legacy_aliases", "pending_files"}
            or type(state["version"]) is not int or state["version"] != 1):
        raise ValueError(f"Invalid managed package ownership at {path}")
    aliases = state["legacy_aliases"]
    maps = [state["files"]] if state["pending_files"] is None else [state["files"], state["pending_files"]]
    if (any(not isinstance(files, dict) or any(source != managed_source(relative) or not isinstance(source, str)
                                               for relative, source in files.items()) for files in maps)
            or not isinstance(aliases, list) or any(not isinstance(alias, str) or alias not in BUILTINS for alias in aliases)):
        raise ValueError(f"Invalid managed package ownership at {path}")
    return state


def read_ownership(home):
    state = read_state(Path(home))
    return None if state is None else state["files"]


def distribution_yaml(profile):
    distribution = FIELD_SERVICE_DISTRIBUTION if profile == PROFILE else PROFILE_DISTRIBUTIONS[profile]
    return (f"name: {profile}\nversion: 1.0.0\ndescription: {distribution.description}\n"
            "distribution_owned:\n  - SOUL.md\n")


def legacy_profile(home, role):
    staging = home / "kanban-workflow" / "profiles" / role
    distribution = staging / "distribution.yaml"
    check_parents(home, distribution)
    if info(distribution) is None or info(staging / "SOUL.md") is None:
        return False
    read_file(staging / "SOUL.md")
    return read_file(distribution)[0] == distribution_yaml(role).encode()


def write_atomic(path, content, mode):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        staged = Path(output.name)
        try:
            output.write(content)
            output.close()
            staged.chmod(mode)
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def save_state(home, files, legacy_aliases, *, pending_files=None):
    content = json.dumps({"version": 1, "files": files, "legacy_aliases": sorted(legacy_aliases),
                          "pending_files": pending_files},
                         indent=2, sort_keys=True).encode() + b"\n"
    write_atomic(home / OWNERSHIP_FILE, content, 0o600)


@dataclass(frozen=True)
class PackagePlan:
    home: Path
    files: dict
    sources: dict
    previous: dict
    claimed: dict
    legacy_aliases: set
    aliases_claimed: bool


def prepare(template, home):
    template, home = Path(template), Path(home)
    skill_sources = {}
    for role in SKILL_ROOTS:
        source = template / "workflow/skills" / role
        check_parents(template, source)
        if role in RETIRED_SKILLS and (not check_directory(source) or info(source / "SKILL.md") is None):
            continue
        skill_sources[role] = source
    state = read_state(home)
    previous = {} if state is None else dict(state["files"])
    aliases = set() if state is None else set(state["legacy_aliases"])
    if state is None:
        code = home / CODE_ROOT
        check_parents(home, code)
        if check_directory(code):
            raise ValueError(f"The managed code directory is occupied without installer ownership at {code}")
        staged = {role for role in PROFILE_DISTRIBUTIONS if legacy_profile(home, role)}
        for role, relative in SKILL_ROOTS.items():
            if role not in staged and role not in skill_sources:
                continue
            root = home / relative
            check_parents(home, root)
            if check_directory(root):
                if role not in staged:
                    raise ValueError(f"The managed skill directory is occupied without installer ownership at {root}")
                path = (relative / "SKILL.md").as_posix()
                previous[path] = managed_source(path)
        if staged:
            aliases.update(BUILTINS)

    claimed = {**previous, **((state or {}).get("pending_files") or {})}
    files, sources = {}, {}
    path_keys = {unicodedata.normalize("NFC", name).casefold(): name for name in claimed}

    def add(relative, path, value):
        name = relative.as_posix()
        source = path.relative_to(template).as_posix()
        key = unicodedata.normalize("NFC", name).casefold()
        if name in files or managed_source(name) != source or path_keys.get(key, name) != name:
            raise ValueError(f"Managed package source {source} would collide with another installed file")
        path_keys[key] = name
        files[name] = value
        sources[name] = source

    for name, source in BUILTINS.items():
        path = template / source
        if name in RETIRED_BUILTINS and info(path) is None:
            continue
        check_parents(template, path)
        add(CODE_ROOT / name, path, read_file(path))
    for source_root, destination in ((template / "workflow/code", CODE_ROOT),
                                     (template / DASHBOARD_SOURCE, DASHBOARD_ROOT), *(
            (source, SKILL_ROOTS[role]) for role, source in skill_sources.items())):
        check_parents(template, source_root)
        for path, value in read_tree(source_root):
            add(destination / path.relative_to(source_root), path, value)
    for role in skill_sources:
        root = SKILL_ROOTS[role]
        if (root / "SKILL.md").as_posix() not in files:
            raise ValueError(f"The source for managed skill {root.name} has no SKILL.md")

    plan = PackagePlan(home, files, sources, previous, claimed, aliases, state is not None)
    verify_destinations(plan)
    return plan


def verify_destinations(plan):
    for relative in plan.claimed.keys() | plan.files.keys():
        path = plan.home / relative
        check_parents(plan.home, path)
        if info(path) is None:
            continue
        value = read_file(path)
        if relative not in plan.claimed and value != plan.files[relative]:
            raise ValueError(f"The managed package would replace an unowned file at {path}")
    for name in BUILTINS:
        canonical = (CODE_ROOT / name).as_posix()
        if canonical not in plan.sources and canonical not in plan.claimed and name not in plan.legacy_aliases:
            continue
        alias = plan.home / CODE_ROOT.parent / name
        check_parents(plan.home, alias)
        if info(alias) is None:
            continue
        if alias.is_symlink() and alias.readlink() == Path("code") / name and plan.aliases_claimed:
            continue
        if name not in plan.legacy_aliases:
            raise ValueError(f"The managed package alias is occupied at {alias}")
        read_file(alias)


def deploy(plan):
    verify_destinations(plan)
    # Record both sets before replacements so a partial install can be retried.
    save_state(plan.home, plan.previous, plan.legacy_aliases, pending_files={**plan.claimed, **plan.sources})
    for relative, (content, mode) in plan.files.items():
        write_atomic(plan.home / relative, content, mode)
    for name in BUILTINS:
        alias = plan.home / CODE_ROOT.parent / name
        canonical = (CODE_ROOT / name).as_posix()
        if canonical not in plan.sources:
            if canonical in plan.claimed or name in plan.legacy_aliases:
                alias.unlink(missing_ok=True)
            continue
        target = Path("code") / name
        if alias.is_symlink() and alias.readlink() == target:
            continue
        with tempfile.TemporaryDirectory(dir=alias.parent) as stage:
            staged = Path(stage) / name
            staged.symlink_to(target)
            staged.replace(alias)
    for relative in plan.claimed.keys() - plan.sources.keys():
        (plan.home / relative).unlink(missing_ok=True)
    save_state(plan.home, plan.sources, ())
