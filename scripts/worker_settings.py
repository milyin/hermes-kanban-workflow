"""Read and validate the project's named worker presets."""

from profile_names import profile_name
from project_policy import read_yaml
from workprompts import recorded_repository


AGENTS = ("codex", "copilot")
CODEX_MODEL_FILE = "default-codex-model"


def worker_path(checkout, profile):
    directory = checkout / profile_name(profile)
    if directory.is_symlink() or directory.exists() and not directory.is_dir():
        raise ValueError(f"{directory} must be a regular profile directory")
    return directory / "worker.yaml"


def validate_worker(settings, label):
    if set(settings) - {"agent", "model", "prompt", "host_mode"} or any(
        not isinstance(value, str) or not value.strip() for key, value in settings.items() if key != "host_mode"
    ):
        raise ValueError(f"{label} accepts nonempty agent, model, and prompt strings")
    if settings.get("agent", "codex") not in AGENTS:
        raise ValueError(f"{label} agent must be codex or copilot")
    if "host_mode" in settings and (
        type(settings["host_mode"]) is not bool or settings.get("agent") != "copilot"
    ):
        raise ValueError(f"{label} host_mode must be a boolean and requires agent: copilot")
    model = settings.get("model")
    if model is not None and (model.startswith("-") or any(char.isspace() or not char.isprintable() for char in model)):
        raise ValueError(f"{label} model must be a single model ID")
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
    overrides = overrides or {}
    preset = settings.get("agent", "codex")
    agent = overrides.get("agent", preset)
    model = overrides.get("model", settings.get("model") if agent == preset else None)
    if model is None:
        model = "auto" if agent == "copilot" else (
            home / "kanban-workflow" / CODEX_MODEL_FILE
        ).read_text(encoding="utf-8").strip()
    return agent, model, settings.get("prompt"), agent == "copilot" and settings.get("host_mode", False)
