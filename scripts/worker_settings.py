"""Read and validate the project's named worker presets."""

from hashlib import sha256
import json
import os

from model_choices import identifier, validate_effort
from profile_names import profile_name
from project_policy import read_yaml
from runtime_packages import check_parents, info, read_file, write_atomic
from workprompts import recorded_repository


AGENTS = ("codex", "copilot")
CODEX_MODEL_FILE = "default-codex-model"
LEGACY_COPILOT_MODE = "host_mode"


def worker_path(checkout, profile):
    directory = checkout / profile_name(profile)
    if directory.is_symlink() or directory.exists() and not directory.is_dir():
        raise ValueError(f"{directory} must be a regular profile directory")
    return directory / "worker.yaml"


def validate_worker(settings, label):
    if set(settings) - {"agent", "model", "prompt", LEGACY_COPILOT_MODE, "effort", "unsafe"} or any(
        not isinstance(value, str) or not value.strip() for key, value in settings.items() if key not in {LEGACY_COPILOT_MODE, "unsafe"}
    ):
        raise ValueError(f"{label} contains an unknown setting or an empty string")
    if settings.get("agent", "codex") not in AGENTS:
        raise ValueError(f"{label} agent must be codex or copilot")
    # Existing presets may still carry the retired key. It never affects launch settings.
    if LEGACY_COPILOT_MODE in settings and (
        type(settings[LEGACY_COPILOT_MODE]) is not bool or settings.get("agent") != "copilot"
    ):
        raise ValueError(f"{label} {LEGACY_COPILOT_MODE} must be a boolean on an older Copilot preset")
    if "effort" in settings:
        # Keep older presets readable so the settings editor can repair an incompatible pair.
        validate_effort("codex", None, settings["effort"])
    if "unsafe" in settings and type(settings["unsafe"]) is not bool:
        raise ValueError(f"{label} unsafe must be a boolean")
    model = settings.get("model")
    if model is not None:
        try:
            identifier(model)
        except ValueError as error:
            raise ValueError(f"{label} model must be a single model ID of at most 200 characters") from error
    return settings


def read_worker(checkout, profile):
    if checkout is None:
        return {}
    if not checkout.is_dir():
        raise ValueError(f"The project workflow checkout is unavailable at {checkout}")
    path = worker_path(checkout, profile)
    return validate_worker(read_yaml(path) or {}, path)


def resolve_worker(home, profile, overrides=None):
    settings = read_worker(recorded_repository(home), profile)
    return worker_launch(home, settings, overrides)


def worker_launch(home, settings, overrides=None, *, codex_default=None):
    overrides = overrides or {}
    preset = settings.get("agent", "codex")
    agent = overrides.get("agent", preset)
    model = overrides.get("model", settings.get("model") if agent == preset else None)
    if model is None:
        if agent == "copilot":
            model = "auto"
        elif codex_default is not None:
            model = codex_default
        else:
            model = (home / "kanban-workflow" / CODEX_MODEL_FILE).read_text(encoding="utf-8").strip()
    return agent, model, settings.get("prompt")


def unsafe_grant_path(home, profile):
    path = home / "kanban-workflow" / "worker-access" / f"{profile_name(profile)}.grant"
    check_parents(home, path)
    return path


def unsafe_grant_value(home, checkout, profile, settings):
    from project_branches import INSTALLATION_ID

    identity_path = home / INSTALLATION_ID
    identity = read_file(identity_path)[0].decode().strip() if info(identity_path) is not None else None
    _, model, _ = worker_launch(home, settings)
    return sha256(json.dumps([str(home), identity, str(checkout), profile, model, settings],
                             sort_keys=True).encode()).hexdigest().encode() + b"\n"


def approved_unsafe(home, checkout, profile, settings):
    if checkout is None or settings.get("unsafe") is not True:
        return False
    try:
        path = unsafe_grant_path(home, profile)
        details = info(path)
        return bool(details and details.st_uid == os.getuid() and details.st_mode & 0o077 == 0
                    and details.st_size == 65 and
                    read_file(path)[0] == unsafe_grant_value(home, checkout, profile, settings))
    except (OSError, ValueError):
        return False


def record_unsafe_grant(home, checkout, profile, settings):
    path = unsafe_grant_path(home, profile)
    if settings.get("unsafe") is True:
        write_atomic(path, unsafe_grant_value(home, checkout, profile, settings), 0o600)
    else:
        path.unlink(missing_ok=True)


def launch_options(home, checkout, profile, settings, overrides):
    """Card values take precedence, including an explicit false Unsafe value."""
    preset = settings.get("agent", "codex")
    agent = overrides.get("agent", preset)
    inherited = settings if agent == preset else {}
    effort = overrides.get("effort", inherited.get("effort"))
    unsafe = overrides["unsafe"] if "unsafe" in overrides else approved_unsafe(home, checkout, profile, inherited)
    return effort, unsafe
