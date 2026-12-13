"""Read and validate the project's named worker presets."""

from profile_names import profile_name
from project_policy import read_yaml
from workprompts import recorded_repository


AGENTS = ("codex", "copilot")
EFFORTS = {
    "codex": ("none", "minimal", "low", "medium", "high", "xhigh"),
    "copilot": ("none", "minimal", "low", "medium", "high", "xhigh", "max"),
}
CODEX_MODEL_FILE = "default-codex-model"


def worker_path(checkout, profile):
    directory = checkout / profile_name(profile)
    if directory.is_symlink() or directory.exists() and not directory.is_dir():
        raise ValueError(f"{directory} must be a regular profile directory")
    return directory / "worker.yaml"


def validate_worker(settings, label):
    if set(settings) - {"agent", "model", "prompt", "host_mode", "effort", "unsafe"} or any(
        not isinstance(value, str) or not value.strip() for key, value in settings.items() if key not in {"host_mode", "unsafe"}
    ):
        raise ValueError(f"{label} contains an unknown setting or an empty string")
    if settings.get("agent", "codex") not in AGENTS:
        raise ValueError(f"{label} agent must be codex or copilot")
    if "host_mode" in settings and (
        type(settings["host_mode"]) is not bool or settings.get("agent") != "copilot"
    ):
        raise ValueError(f"{label} host_mode must be a boolean and requires agent: copilot")
    if "effort" in settings and settings["effort"] not in EFFORTS[settings.get("agent", "codex")]:
        raise ValueError(f"{label} reasoning effort is unavailable for the selected worker")
    if "unsafe" in settings and type(settings["unsafe"]) is not bool:
        raise ValueError(f"{label} unsafe must be a boolean")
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
    return worker_launch(home, settings, overrides)


def worker_launch(home, settings, overrides=None):
    overrides = overrides or {}
    preset = settings.get("agent", "codex")
    agent = overrides.get("agent", preset)
    model = overrides.get("model", settings.get("model") if agent == preset else None)
    if model is None:
        model = "auto" if agent == "copilot" else (
            home / "kanban-workflow" / CODEX_MODEL_FILE
        ).read_text(encoding="utf-8").strip()
    return agent, model, settings.get("prompt"), agent == preset == "copilot" and settings.get("host_mode", False)


def launch_options(settings, overrides):
    """Card values take precedence, including an explicit false Unsafe value."""
    preset = settings.get("agent", "codex")
    agent = overrides.get("agent", preset)
    inherited = settings if agent == preset else {}
    effort = overrides.get("effort", inherited.get("effort"))
    if effort is not None and effort not in EFFORTS[agent]:
        raise ValueError(f"Reasoning effort {effort!r} is unavailable for {agent}")
    return effort, overrides.get("unsafe", inherited.get("unsafe", False))
