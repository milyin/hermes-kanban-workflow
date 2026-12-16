"""Per-card worker overrides stored outside the card's editable description."""

from kanban import card_dir, load
from worker_settings import validate_worker


ROLES = ("developer", "reviewer")


def validate_card_settings(value):
    if not isinstance(value, dict) or set(value) - set(ROLES):
        raise ValueError("Configure only the Developer and Reviewer workers")
    result = {}
    for role, settings in value.items():
        if not isinstance(settings, dict) or set(settings) - {"agent", "model", "effort", "unsafe"}:
            raise ValueError(f"Invalid {role} worker configuration")
        validate_worker(settings, role)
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
