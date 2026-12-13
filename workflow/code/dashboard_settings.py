"""Read and update operator settings for the deployment that installed this helper."""

from hashlib import sha256
import json
import re
import stat
import sys

import yaml

from board_settings import board_defaults_path, board_settings
from deployment import installation_lock
from kanban import hermes_home, workprompt_repository
from profile_names import installed_profile_names, profile_name
from project_branches import INSTALLATION_ID, project_branch, require_branch
from project_policy import read_yaml
from roles import DEFAULT_IMPLEMENTER
from runtime_packages import info, profile_distributions, read_file, write_atomic
from settings_inventory import inventory
from worker_settings import CODEX_MODEL_FILE, read_worker, resolve_worker, validate_worker, worker_path
from workprompts import StalePrompt, binding_lock, edit_lock, prompt_commit, read_prompt, update_prompt_locked


class Conflict(ValueError):
    """The applicable settings changed or belong to another installation."""


def file_identity(path):
    if (details := info(path)) is not None:
        return [details.st_dev, details.st_ino, details.st_ctime_ns, details.st_mtime_ns, details.st_size]
    return None


def version(home, checkout, *state):
    # Include the binding even when two installations inherit identical values.
    return sha256(json.dumps([str(home), str(checkout), file_identity(home / INSTALLATION_ID),
                              *state]).encode()).hexdigest()


def routing(home, checkout):
    path = checkout / "board.yaml" if checkout else None
    token = version(home, checkout, "review", file_identity(board_defaults_path()), file_identity(path)) if path else None
    overrides = (read_yaml(path) or {}) if path else {}
    return {
        "effective": board_settings(override=overrides).get("review_profile"),
        "default": board_settings().get("review_profile"),
        "override": "review_profile" in overrides,
        "version": token,
        "choices": sorted(set(installed_profile_names(home)) - {DEFAULT_IMPLEMENTER}),
    }


def model(home, checkout, profile):
    token = version(home, checkout, "model", profile, file_identity(worker_path(checkout, profile)),
                    file_identity(home / "kanban-workflow" / CODEX_MODEL_FILE)) if checkout else None
    settings = read_worker(checkout, profile)
    return {
        "version": token if profile != "default" and settings.get("agent", "codex") == "codex" else None,
        "override": "model" in settings,
    }


def prompt(home, checkout, profile, revision):
    committed = bool(read_prompt(checkout, profile, revision=revision, required=False).strip()) if revision else False
    return {
        "version": version(home, checkout, "prompt", profile, revision) if revision else None,
        "committed": committed,
    }


def available(read):
    try:
        return read()
    except (ValueError, OSError):
        return None


def profile_sources(home, checkout, revision):
    installed = set(installed_profile_names(home))
    distributed = available(lambda: profile_distributions(home)) or {}
    for profile in sorted(installed | distributed.keys()):
        yield {
            "profile": profile,
            "installed": profile in installed,
            "model": available(lambda: model(home, checkout, profile)),
            "prompt": available(lambda: prompt(home, checkout, profile, revision)),
        }


def workflow_settings(home):
    checkout = available(workprompt_repository)
    revision = available(lambda: prompt_commit(checkout)) if checkout else None
    profiles = list(profile_sources(home, checkout, revision))
    return {
        "bound": checkout is not None,
        "revision": revision,
        "routing": available(lambda: routing(home, checkout)),
        "profiles": profiles,
        "inventory": inventory(home, checkout, profiles),
    }


def check_version(state, expected):
    if not state["version"] or state["version"] != expected:
        raise Conflict


def write_yaml_override(path, settings):
    details = info(path)
    if details is not None:
        read_file(path)  # Reject symlinks, special files and hard links before replacing a target.
    if settings:
        mode = stat.S_IMODE(details.st_mode) if details else 0o600
        write_atomic(path, yaml.safe_dump(settings, sort_keys=False).encode(), mode)
    elif details:
        path.unlink()


def save_routing(home, checkout, value, expected):
    state = routing(home, checkout)
    check_version(state, expected)
    if value is not None and value not in state["choices"]:
        raise ValueError("Select an installed profile separate from the default implementer")
    path = checkout / "board.yaml"
    before = read_yaml(path) or {}
    after = {**before, "review_profile": value}
    if value is None:
        del after["review_profile"]
    board_settings(override=after)
    if before != after:
        write_yaml_override(path, after)
    return routing(home, checkout)


def save_model(home, checkout, profile, value, expected):
    check_version(model(home, checkout, profile), expected)
    path = worker_path(checkout, profile)
    before = read_worker(checkout, profile)
    after = {**before, "model": value}
    if value is None:
        del after["model"]
    validate_worker(after, path)
    if value is None:
        read_file(home / "kanban-workflow" / CODEX_MODEL_FILE)[0].decode()
    if before != after:
        write_yaml_override(path, after)
    # Use the same resolver as dispatch. The returned model ID is intentional.
    _, effective, _, _ = resolve_worker(home, profile)
    return {**model(home, checkout, profile), "effective": effective}


def save(home, data):
    if not isinstance(data, dict) or set(data) != {"setting", "profile", "value", "version"}:
        raise ValueError("Send one setting, profile, value and version")
    setting, profile, value, expected = (data[key] for key in ("setting", "profile", "value", "version"))
    if (setting not in ("review", "model", "prompt") or not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected)
            or value is not None and (not isinstance(value, str) or len(value) > 65536 or "\0" in value)
            or setting == "model" and value is not None and len(value) > 200):
        raise ValueError("Invalid settings edit")
    if setting == "review":
        if profile is not None:
            raise ValueError("Default review routing is a project setting")
    else:
        profile = profile_name(profile)
    with installation_lock(home.parent) as locked_home, binding_lock(home):
        if locked_home != home or (home / "kanban-workflow/uninstalled").exists():
            raise Conflict
        checkout = workprompt_repository()
        if checkout is None:
            raise Conflict
        with edit_lock(checkout):
            # Installer-managed checkouts are assigned to a single installation branch.
            identity_path = home / INSTALLATION_ID
            branch = project_branch(checkout)
            if info(identity_path) is not None or branch is not None:
                if branch is None or info(identity_path) is None:
                    raise Conflict
                identity = read_file(identity_path)[0].decode().strip()
                if branch != f"hermes-project/{identity}":
                    raise Conflict
                require_branch(checkout, branch)
            if setting == "review":
                return save_routing(home, checkout, value, expected)
            if profile not in set(installed_profile_names(home)) | profile_distributions(home).keys():
                raise ValueError("Select a configured Hermes profile")
            if setting == "model":
                return save_model(home, checkout, profile, value, expected)
            revision = prompt_commit(checkout)
            check_version(prompt(home, checkout, profile, revision), expected)
            revision = update_prompt_locked(checkout, profile, expected_commit=revision, text=value)
            return {**prompt(home, checkout, profile, revision), "revision": revision}


def main():
    home = hermes_home()
    try:
        result = save(home, json.load(sys.stdin)) if sys.argv[1:] == ["save"] else workflow_settings(home)
    except (Conflict, StalePrompt):
        result = {"status_code": 409, "error": "Settings changed or belong to another installation. Reload and retry."}
    except (OSError, ValueError, RecursionError):
        # Validation and Git errors can contain private values or host paths.
        result = {"status_code": 400, "error": "Settings could not be applied. Check the input and source files, then reload."}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
