"""Per-card worker overrides stored outside the card's editable description."""

from kanban import card_dir, load
from worker_settings import validate_worker


ROLES = ("developer", "reviewer")
EFFORTS = {
    "codex": ("none", "minimal", "low", "medium", "high", "xhigh"),
    "copilot": ("none", "minimal", "low", "medium", "high", "xhigh", "max"),
}


def validate_card_settings(value):
    if not isinstance(value, dict) or set(value) - set(ROLES):
        raise ValueError("Configure only the Developer and Reviewer workers")
    result = {}
    for role, settings in value.items():
        if not isinstance(settings, dict) or set(settings) - {"agent", "model", "effort", "unsafe"}:
            raise ValueError(f"Invalid {role} worker configuration")
        worker = {key: settings[key] for key in ("agent", "model") if key in settings}
        validate_worker(worker, role)
        if "effort" in settings and (settings["effort"] not in EFFORTS.get(worker.get("agent"), EFFORTS["copilot"])):
            raise ValueError(f"Invalid {role} reasoning effort")
        if "unsafe" in settings and type(settings["unsafe"]) is not bool:
            raise ValueError(f"{role} unsafe must be a boolean")
        if settings:
            result[role] = settings
    return result


def settings_path(scope):
    directory = card_dir(scope, create=False)
    if directory.resolve() != directory:
        raise ValueError("The workflow card directory must be inside the installation")
    return directory / "worker-settings.json"


def read_card_settings(scope):
    path = settings_path(scope)
    if path.is_symlink():
        raise ValueError("The card worker settings must be a regular file")
    return validate_card_settings(load(path, {}))
