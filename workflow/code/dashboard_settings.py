"""Read and update operator settings for the deployment that installed this helper."""

from hashlib import sha256
import json
import re
import stat
import sys

import yaml

from board_settings import board_defaults_path, board_settings
from deployment import UNINSTALLED, installation_lock
from kanban import hermes_home, workprompt_repository
from model_choices import IncompatibleChoice, NATIVE_EFFORTS, identifier
from project_setup import validated_worker_choice
from profile_names import LOCAL_SOUL, installed_profile_names, profile_directory, profile_name
from project_branches import INSTALLATION_ID, project_branch, require_branch
from project_policy import read_yaml
from roles import DEFAULT_IMPLEMENTER
from runtime_packages import check_parents, info, profile_distributions, read_file, write_atomic
from worker_settings import (CODEX_MODEL_FILE, launch_options, read_worker, record_unsafe_grant,
                             resolve_worker, unsafe_grant_path, validate_worker, worker_launch, worker_path)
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
            "worker": available(lambda: worker_editor(home, checkout, profile)),
            "prompt": available(lambda: prompt(home, checkout, profile, revision)),
        }


def workflow_settings(home):
    from settings_inventory import inventory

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
    if not state or not state["version"] or state["version"] != expected:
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
        validated_worker_choice(home, after)
        write_yaml_override(path, after)
    # Use the same resolver as dispatch. The returned model ID is intentional.
    _, effective, _, _ = resolve_worker(home, profile)
    return {**model(home, checkout, profile), "effective": effective}


def native_setting(home, profile, setting):
    if profile not in installed_profile_names(home):
        raise ValueError("Select an installed Hermes profile")
    path = profile_directory(home, profile) / ("SOUL.md" if setting == "soul" else "config.yaml")
    check_parents(home, path)
    return path


def model_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/@+~-]{0,199}", value):
        raise ValueError("Enter a model ID for the configured provider")
    return value


def native_state(home, profile, setting):
    path = native_setting(home, profile, setting)
    before = file_identity(path)
    text = read_file(path)[0].decode() if before else ""
    state = {"source": "Runtime/" + path.relative_to(home).as_posix(),
             "version": version(home, None, setting, profile, before)}
    if setting == "soul":
        value = text
        if len(value) > 65536 or "\0" in value:
            raise ValueError("SOUL is too large to edit in the dashboard")
    else:
        config = read_yaml(path) or {}
        model = config.get("model")
        agent = config.get("agent") or {}
        value = model.get("default") if isinstance(model, dict) else model
        if value == "":
            value = None
        if value is not None:
            model_id(value)
        effort = agent.get("reasoning_effort") if isinstance(agent, dict) else None
        if isinstance(effort, dict):
            effort = "none" if effort.get("enabled") is False else effort.get("effort")
        if effort == "":
            effort = None
        if effort is not None:
            identifier(effort, "Effort", limit=64)
        provider = model.get("provider") if isinstance(model, dict) else None
        state.update(provider=provider, effort=effort, effort_syntax=NATIVE_EFFORTS,
                     model_overrides=bool(isinstance(agent, dict) and agent.get("reasoning_overrides")))
    if file_identity(path) != before:
        raise Conflict
    return {**state, "value": value}


def save_native(home, profile, setting, value, expected):
    path = native_setting(home, profile, setting)
    before = native_state(home, profile, setting)
    check_version(before, expected)
    if setting == "hermes_model":
        # Older clients submit the model alone and leave the existing effort untouched.
        if isinstance(value, str):
            value = {"model": value, "effort": before["effort"]}
        if not isinstance(value, dict) or set(value) != {"model", "effort"}:
            raise ValueError("Send both the Hermes model and effort")
        model, effort = value["model"], value["effort"]
        if model is not None:
            model_id(model)
        if effort is not None:
            identifier(effort, "Effort", limit=64)
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", effort):
                raise IncompatibleChoice("Enter a single Hermes effort identifier or clear effort.")
        changed = model != before["value"] or effort != before["effort"]
        cfg = read_yaml(path) or {}
        if model != before["value"]:
            stored = cfg.get("model")
            fields = dict(stored) if isinstance(stored, dict) else {}
            if model is None:
                fields.pop("default", None)
            else:
                fields["default"] = model
            if fields:
                cfg["model"] = fields
            else:
                cfg.pop("model", None)
        if effort != before["effort"]:
            agent = cfg.setdefault("agent", {})
            if not isinstance(agent, dict):
                raise ValueError("Hermes agent settings must be a mapping")
            if effort is None:
                agent.pop("reasoning_effort", None)
                if not agent:
                    cfg.pop("agent")
            else:
                agent["reasoning_effort"] = (effort if effort in NATIVE_EFFORTS
                                             else {"enabled": True, "effort": effort})
        content = yaml.safe_dump(cfg, sort_keys=False).encode()
    else:
        if not isinstance(value, str):
            raise ValueError("Provide SOUL text")
        changed = before["value"] != value
        content = value.encode()
    check_version(native_state(home, profile, setting), expected)
    if changed:
        if setting == "soul":
            # Keep operator-entered SOUL text out of Field Service capture and publication.
            marker = path.with_name(LOCAL_SOUL)
            if info(marker):
                read_file(marker)
            else:
                write_atomic(marker, b"local\n", 0o600)
        details = info(path)
        write_atomic(path, content, stat.S_IMODE(details.st_mode) if details else 0o600)
    return native_state(home, profile, setting)


def worker_editor(home, checkout, profile):
    review_profile = board_settings(checkout).get("review_profile")
    if checkout is None or profile == "default" and profile != review_profile:
        return None
    path = worker_path(checkout, profile)
    grant = unsafe_grant_path(home, profile)
    token = version(home, checkout, "worker", profile, file_identity(path), file_identity(grant),
                    file_identity(home / "kanban-workflow" / CODEX_MODEL_FILE))
    settings = read_worker(checkout, profile)
    if info(path) is not None:
        read_file(path)
    default_model = available(lambda: read_file(home / "kanban-workflow" / CODEX_MODEL_FILE)[0].decode().strip())
    agent, model, _, host_mode = worker_launch(home, settings)
    effort, unsafe = launch_options(home, checkout, profile, settings, {})
    return {"version": token, "source": f"Project/{profile}/worker.yaml",
            "codex_default": default_model, "approval_source": "Runtime/" + grant.relative_to(home).as_posix(),
            "value": {key: settings[key] for key in ("agent", "model", "effort", "unsafe") if key in settings},
            "effective": {"agent": agent, "model": model, "effort": effort, "unsafe": unsafe, "host_mode": host_mode}}


class PreflightFailed(ValueError):
    """The selected Copilot configuration did not pass the existing managed preflight."""


def save_worker(home, checkout, profile, value, expected):
    if not isinstance(value, dict) or set(value) != {"configuration", "approve_unsafe"}:
        raise ValueError("Send worker values and access confirmation")
    fields = value["configuration"]
    if not isinstance(fields, dict) or set(fields) - {"agent", "model", "effort", "unsafe"}:
        raise ValueError("Invalid worker settings")
    state = worker_editor(home, checkout, profile)
    check_version(state, expected)
    path = worker_path(checkout, profile)
    before = read_worker(checkout, profile)
    after = dict(before)
    for key, field in fields.items():
        if field is None:
            after.pop(key, None)
        else:
            after[key] = field
    if after.get("agent", "codex") != before.get("agent", "codex"):
        after.pop("host_mode", None)
        if "unsafe" not in fields:
            after.pop("unsafe", None)
    validate_worker(after, path)
    unsafe_requested = after.get("unsafe", False)
    changed = after != before
    if not changed and (not unsafe_requested or state["effective"]["unsafe"]):
        return state
    agent, model, effort, host_mode = validated_worker_choice(home, after)
    if unsafe_requested and value["approve_unsafe"] is not True:
        raise ValueError("Explicit confirmation is required for Unsafe profile defaults")
    if agent == "copilot":
        from project_setup import check_copilot

        try:
            options = {} if effort is None else {"effort": effort}
            check_copilot(home, checkout, model, host_mode=host_mode, **options)
        except (OSError, ValueError) as error:
            raise PreflightFailed from error
    check_version(worker_editor(home, checkout, profile), expected)
    if not unsafe_requested:
        record_unsafe_grant(home, checkout, profile, after)
    if changed:
        write_yaml_override(path, after)
    if unsafe_requested:
        record_unsafe_grant(home, checkout, profile, after)
    return worker_editor(home, checkout, profile)


def profile_controls(home, profile):
    profile_name(profile)
    if profile not in installed_profile_names(home):
        return {"installed": False}
    checkout = available(workprompt_repository)
    return {"installed": True, "deployment": version(home, None, "profile-actions"),
            "model": available(lambda: native_state(home, profile, "hermes_model")),
            "soul": available(lambda: native_state(home, profile, "soul")),
            "worker": available(lambda: worker_editor(home, checkout, profile))}


def save(home, data):
    if not isinstance(data, dict) or set(data) != {"setting", "profile", "value", "version"}:
        raise ValueError("Send one setting, profile, value and version")
    setting, profile, value, expected = (data[key] for key in ("setting", "profile", "value", "version"))
    if (setting not in ("review", "model", "prompt", "hermes_model", "soul", "worker")
            or not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected)
            or setting not in ("worker", "hermes_model") and value is not None
            and (not isinstance(value, str) or len(value) > 65536 or "\0" in value)
            or setting == "model" and value is not None and len(value) > 200):
        raise ValueError("Invalid settings edit")
    if setting == "review":
        if profile is not None:
            raise ValueError("Default review routing is a project setting")
    else:
        profile = profile_name(profile)
    with installation_lock(home.parent) as locked_home:
        if locked_home != home or (home / UNINSTALLED).exists() or (home / UNINSTALLED).is_symlink():
            raise Conflict
        if setting in ("hermes_model", "soul"):
            return save_native(home, profile, setting, value, expected)
        with binding_lock(home):
            return save_project(home, setting, profile, value, expected)


def save_project(home, setting, profile, value, expected):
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
        if setting == "worker":
            return save_worker(home, checkout, profile, value, expected)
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
    except IncompatibleChoice as error:
        result = {"status_code": 422, "error": str(error)}
    except PreflightFailed:
        result = {"status_code": 422, "error": "Copilot preflight failed. Check setup and deployment credentials on the host."}
    except (OSError, ValueError, RecursionError):
        # Validation and Git errors can contain private values or host paths.
        result = {"status_code": 400, "error": "Settings could not be applied. Check the input and source files, then reload."}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
