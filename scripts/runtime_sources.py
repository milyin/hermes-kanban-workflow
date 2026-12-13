"""Capture edits to installed workflow sources without changing the template checkout."""
# Copyright (c) 2026

from contextlib import ExitStack
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import tempfile

from profile_names import LOCAL_SOUL, PROFILE_NAME
from runtime_packages import (BUILTINS, CODE_ROOT, DASHBOARD_ROOT, DASHBOARD_SOURCE, PREVIOUSLY_UNPACKAGED, PROFILE_DISTRIBUTIONS, RETIRED_BUILTINS, RETIRED_SKILLS, SKILL_ROOTS,
                              distribution_yaml, ignored, managed_source, read_state)


REVISION = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _git(template, *args, data=None, index=None):
    env = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
           "GIT_AUTHOR_NAME": "Hermes", "GIT_AUTHOR_EMAIL": "hermes@localhost",
           "GIT_COMMITTER_NAME": "Hermes", "GIT_COMMITTER_EMAIL": "hermes@localhost"}
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    stdin = {"stdin": subprocess.DEVNULL} if data is None else {"input": data}
    result = subprocess.run(["git", "--no-replace-objects", "-C", str(template), "-c", "core.fsmonitor=false",
                             "-c", f"core.hooksPath={os.devnull}", *args], env=env, capture_output=True, **stdin)
    if result.returncode:
        raise ValueError(f"Git {args[0]} failed while capturing installed workflow edits in {template}")
    return result.stdout


def _open_directory(root, path, stack):
    for directory in path.parts:
        root = os.open(directory, DIRECTORY, dir_fd=root)
        stack.callback(os.close, root)
    return root


def _read_file(parent, name, display):
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(descriptor, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"Expected a regular managed runtime file at {display}")
        return ("100755" if info.st_mode & 0o111 else "100644", file.read())


def _runtime_entry(root, name):
    """Read one allowlisted regular file without following links inside the runtime."""
    path = Path(name)
    try:
        with ExitStack() as stack:
            return _read_file(_open_directory(root, path.parent, stack), path.name, name)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ValueError(f"Could not safely read the managed runtime file {name}") from error


def _runtime_file(root, name):
    entry = _runtime_entry(root, name)
    return None if entry is None else entry[1]


def _walk_runtime_tree(root, prefix, *, exclude=()):
    files = {}
    for name in sorted(os.listdir(root)):
        if name in exclude or ignored(name):
            continue
        relative = prefix / name
        if name.casefold() == ".git" or "\\" in name:
            raise ValueError(f"Invalid managed runtime path {relative}")
        try:
            mode = os.stat(name, dir_fd=root, follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode):
                with ExitStack() as stack:
                    subdir = _open_directory(root, Path(name), stack)
                    files.update(_walk_runtime_tree(subdir, relative))
            else:
                files[relative.as_posix()] = _read_file(root, name, relative)
        except OSError as error:
            raise ValueError(f"Could not safely read the managed runtime path {relative}") from error
    return files


def _runtime_tree(root, directory, *, exclude=()):
    with ExitStack() as stack:
        try:
            parent = _open_directory(root, Path(directory), stack)
        except FileNotFoundError:
            return {}
        except OSError as error:
            raise ValueError(f"Could not safely open the managed runtime directory {directory}") from error
        return _walk_runtime_tree(parent, Path(), exclude=exclude)


def _directory_exists(root, directory):
    with ExitStack() as stack:
        try:
            _open_directory(root, directory, stack)
        except FileNotFoundError:
            return False
        except OSError as error:
            raise ValueError(f"Could not safely open the managed runtime directory {directory}") from error
        return True


def _sources(root):
    for profile in (*PROFILE_DISTRIBUTIONS, "field_service"):
        # The installer regenerates its staging copy after capturing the active prompt.
        if profile == "field_service" and _runtime_file(root,
                "kanban-workflow/profiles/field_service/distribution.yaml") is None:
            continue
        if _runtime_file(root, f"profiles/{profile}/{LOCAL_SOUL}") is None:
            yield f"workflow/{profile}.md", (f"profiles/{profile}/SOUL.md",)
    locations = [Path()]
    with ExitStack() as stack:
        try:
            profiles = _open_directory(root, Path("profiles"), stack)
        except FileNotFoundError:
            pass
        else:
            for name in sorted(os.listdir(profiles)):
                if PROFILE_NAME.fullmatch(name) and stat.S_ISDIR(os.stat(
                    name, dir_fd=profiles, follow_symlinks=False,
                ).st_mode):
                    locations.append(Path("profiles") / name)
    plugin_dirs = []
    for location in locations:
        plugin = location / "plugins/hermes-kanban-role"
        if _directory_exists(root, plugin):
            plugin_dirs.append(plugin)
    if plugin_dirs:
        yield "workflow/role-plugin.yaml", tuple(f"{directory}/plugin.yaml" for directory in plugin_dirs)
        yield "workflow/role_plugin.py", tuple(f"{directory}/__init__.py" for directory in plugin_dirs)


def _check_generated(root, home):
    for profile in (*PROFILE_DISTRIBUTIONS, "field_service"):
        name = f"kanban-workflow/profiles/{profile}/distribution.yaml"
        current = _runtime_file(root, name)
        if profile == "field_service" and current is None:
            continue
        if current != distribution_yaml(profile).encode():
            raise ValueError(f"Generated runtime file {name} has changed or is missing. "
                             "Save any local edits separately and restore the installed version before updating.")
    name = "scripts/hermes-kanban-proxy.sh"
    content = _runtime_file(root, name)
    if content is not None:
        launcher = shlex.join([str(home / "workflow-venv/bin/python"), str(home / "kanban-workflow/code/proxy_cron.py")])
        if content != f'#!/usr/bin/env bash\nset -euo pipefail\nexec {launcher} "$@"\n'.encode():
            raise ValueError(f"Generated runtime file {name} has changed. Save local edits and restore the installed version.")


def _source_entries(template, revision):
    if not isinstance(revision, str) or not REVISION.fullmatch(revision):
        raise ValueError("Provide the full commit ID of the template installation")
    if _git(template, "rev-parse", "--verify", f"{revision}^{{commit}}").strip().decode("ascii") != revision:
        raise ValueError("The template installation revision must identify a commit")
    entries = {}
    for entry in _git(template, "ls-tree", "-r", "-z", revision).split(b"\0"):
        if entry:
            metadata, name = entry.split(b"\t", 1)
            entries[os.fsdecode(name)] = metadata.decode("ascii").split()
    return entries


def _source_bytes(template, name, entry, *, text=True):
    mode, kind, oid = entry
    if kind != "blob" or mode not in {"100644", "100755"}:
        raise ValueError(f"Expected a regular template source at {name}")
    original = _git(template, "cat-file", "blob", oid)
    if text:
        original = original.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return original


def _runtime_alias(root, path, target):
    with ExitStack() as stack:
        try:
            parent = _open_directory(root, path.parent, stack)
            info = os.stat(path.name, follow_symlinks=False, dir_fd=parent)
            if stat.S_ISLNK(info.st_mode):
                if os.readlink(path.name, dir_fd=parent) != target:
                    raise ValueError(f"Compatibility alias {path} must point to {target}")
                return True, None
            _, data = _read_file(parent, path.name, path)
            return False, data
        except FileNotFoundError:
            return False, None
        except OSError as error:
            raise ValueError(f"Could not safely read the compatibility alias {path}") from error


def _record_copy_edits(changes, name, mode, edited):
    if len(edited) > 1:
        copies = ", ".join(path for paths in edited.values() for path in paths)
        raise ValueError(f"Installed copies of {name} differ: {copies}. Reconcile them before updating.")
    if edited:
        changes[name] = (mode, next(iter(edited)))


def _capture_builtins(changes, template, root, entries, other_entries, state):
    for name, source in BUILTINS.items():
        last, attempted = entries.get(source), (other_entries or {}).get(source)
        if last is None and attempted is None:
            continue
        code = CODE_ROOT / name
        flat = CODE_ROOT.parent / name
        canonical = _runtime_entry(root, code)
        linked, legacy = _runtime_alias(root, flat, f"code/{name}")
        if legacy is not None and state is not None and name not in state["legacy_aliases"]:
            raise ValueError(f"Compatibility alias {flat} was replaced by a file. Reconcile it before updating.")
        if linked and canonical is None:
            raise ValueError(f"Managed runtime file {code} is missing. Restore or reconcile it before updating.")
        if last and not linked and legacy is None:
            if name in RETIRED_BUILTINS and other_entries is not None and attempted is None and canonical is None:
                continue
            previously_owned = (state or {}).get("files", {})
            pending_owned = (state or {}).get("pending_files") or {}
            first_deploy = (name in PREVIOUSLY_UNPACKAGED and code.as_posix() not in previously_owned
                            and (canonical is None or code.as_posix() in pending_owned))
            if not first_deploy:
                raise ValueError(f"Managed runtime file {flat} is missing. Restore or reconcile it before updating.")
        expected = {(entry[0], _source_bytes(template, source, entry, text=False)) for entry in (last, attempted) if entry}
        legacy_expected = {data for _, data in expected}
        if source not in {"scripts/project.py", "scripts/project_policy.py"}:
            legacy_expected |= {data.replace(b"\r\n", b"\n").replace(b"\r", b"\n") for data in legacy_expected}
        edited = {}
        if canonical is not None and canonical not in expected:
            edited.setdefault(canonical[1], []).append(code.as_posix())
        if legacy is not None and legacy not in legacy_expected:
            edited.setdefault(legacy, []).append(flat.as_posix())
        mode = canonical[0] if canonical is not None else (last or attempted)[0]
        _record_copy_edits(changes, source, mode, edited)


def _capture_tree(changes, template, root, source, destination, entries, other_entries, owned, *, required=(), exclude=()):
    present = _runtime_tree(root, destination, exclude=exclude)
    last = {key.removeprefix(source + "/"): entry for key, entry in entries.items() if key.startswith(source + "/")}
    attempted = {key.removeprefix(source + "/"): entry for key, entry in (other_entries or {}).items()
                 if key.startswith(source + "/")}
    for relative in sorted(last.keys() | attempted.keys() | present.keys()):
        if any(ignored(part) for part in Path(relative).parts):
            continue
        name = f"{source}/{relative}"
        deployed = f"{destination}/{relative}"
        if managed_source(deployed) != name:
            raise ValueError(f"Managed runtime path {deployed} cannot be mapped to {name}")
        content = present.get(relative)
        if content is None:
            if relative in required and relative in last:
                raise ValueError(f"Managed runtime file {deployed} is missing. Restore or reconcile it before updating.")
            if relative in last and owned.get(deployed) == name and (other_entries is None or relative in attempted):
                changes[name] = None
            continue
        expected = {(entry[0], _source_bytes(template, name, entry, text=False))
                    for entry in (last.get(relative), attempted.get(relative)) if entry}
        if relative in required and deployed not in owned and expected:
            # The old installer wrote SKILL.md as text with owner read/write permissions.
            expected.update({("100644", data.replace(b"\r\n", b"\n").replace(b"\r", b"\n"))
                             for _, data in expected})
        if content not in expected:
            changes[name] = content


def _capture_changes(template, home, baseline, *, also_installed=None):
    entries = _source_entries(template, baseline)
    other_entries = _source_entries(template, also_installed) if also_installed and also_installed != baseline else None
    legacy_launcher = shlex.join([str(home / "workflow-venv/bin/python"),
                                  str(home / "kanban-workflow/kanban.py")]).encode()
    changes = {}
    try:
        root = os.open(home, DIRECTORY)
    except OSError as error:
        raise ValueError(f"Could not safely open the workflow runtime directory {home}") from error
    try:
        if "workflow/kanban.py" in entries:
            _check_generated(root, home)
        state = read_state(home)
        if state is None and _directory_exists(root, CODE_ROOT):
            raise ValueError(f"The managed code directory {CODE_ROOT} is occupied without installer ownership.")
        owned = {} if state is None else state["files"]
        _capture_builtins(changes, template, root, entries, other_entries, state)
        _capture_tree(changes, template, root, "workflow/code", CODE_ROOT, entries, other_entries, owned, exclude=BUILTINS)
        if any(source.startswith(DASHBOARD_SOURCE + "/") for source in owned.values()):
            _capture_tree(changes, template, root, DASHBOARD_SOURCE, DASHBOARD_ROOT, entries, other_entries, owned)
        for role, destination in SKILL_ROOTS.items():
            source = f"workflow/skills/{role}"
            attempted = other_entries
            required = ("SKILL.md",)
            if role in RETIRED_SKILLS:
                manifest = f"{source}/SKILL.md"
                if manifest not in entries and manifest not in (other_entries or {}):
                    continue
                if other_entries is not None and manifest not in other_entries:
                    attempted = {}
                    required = ()
            if state is None and _directory_exists(root, destination):
                staging = f"kanban-workflow/profiles/{role}"
                if (_runtime_file(root, f"{staging}/distribution.yaml") != distribution_yaml(role).encode()
                        or not _runtime_file(root, f"{staging}/SOUL.md")):
                    raise ValueError(f"The managed skill directory {destination} is occupied without installer ownership.")
            _capture_tree(changes, template, root, source, destination, entries, attempted, owned, required=required)
        for name, installed in _sources(root):
            if name not in entries:
                continue
            is_prompt = installed[0].endswith("/SOUL.md")
            expected = {_source_bytes(template, name, entry, text=not is_prompt)
                        for entry in (entries[name], (other_entries or {}).get(name)) if entry}
            # Older revisions installed the expanded launcher and normalized newlines.
            legacy_prompts = {source.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
                              for source in expected if is_prompt and b"@LAUNCHER@" in source}
            expected.update(legacy_prompts)
            edited = {}
            for deployed in installed:
                content = _runtime_file(root, deployed)
                if content is None:
                    raise ValueError(f"Managed runtime file {deployed} is missing. Restore or reconcile it before updating.")
                if legacy_prompts and content not in expected:
                    content = content.replace(legacy_launcher, b"@LAUNCHER@")
                if content not in expected:
                    edited.setdefault(content, []).append(deployed)
            _record_copy_edits(changes, name, entries[name][0], edited)
    finally:
        os.close(root)
    return changes


def capture_runtime(template, home, baseline, *, also_installed=None):
    """Return the baseline or a child commit containing only mapped runtime edits."""
    template = Path(template)
    home = Path(home).absolute()
    changes = _capture_changes(template, home, baseline, also_installed=also_installed)
    if not changes:
        return baseline
    with tempfile.TemporaryDirectory(prefix="hermes-runtime-capture-") as temporary:
        index = Path(temporary) / "index"
        _git(template, "read-tree", baseline, index=index)
        for name, change in changes.items():
            if change is None:
                _git(template, "update-index", "--force-remove", "--", name, index=index)
        for name, change in changes.items():
            if change is None:
                continue
            mode, content = change
            oid = _git(template, "hash-object", "-w", "--stdin", data=content).strip().decode("ascii")
            _git(template, "update-index", "--add", "--cacheinfo", f"{mode},{oid},{name}", index=index)
        tree = _git(template, "write-tree", index=index).strip().decode("ascii")
    return _git(template, "commit-tree", "--no-gpg-sign", tree, "-p", baseline,
                "-m", "Capture installed Hermes Kanban workflow edits").strip().decode("ascii")
