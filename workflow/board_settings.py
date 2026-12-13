"""Read the installed board defaults and project overrides."""
# Copyright (c) 2026

from pathlib import Path

from profile_names import profile_name
from project_policy import read_yaml


def board_defaults_path():
    code = Path(__file__).resolve().parent
    defaults = code / "board.yaml"
    if not defaults.is_file():
        defaults = code / "code" / "board.yaml"
    return defaults


def board_settings(repository=None, *, override=None):
    paths = [board_defaults_path()]
    if repository is not None and override is None:
        paths.append(repository / "board.yaml")
    layers = [read_yaml(path) for path in paths if path.is_file()]
    if override is not None:
        layers.append(override)
    settings = {}
    for layer in layers:
        if not isinstance(layer, dict) or set(layer) - {"board", "review_profile", "model_override_comment_authors"}:
            raise ValueError("Invalid board settings")
        settings.update(layer)
    if "review_profile" in settings:
        settings["review_profile"] = profile_name(settings["review_profile"])
    authors = settings.get("model_override_comment_authors", [])
    if not isinstance(authors, list) or any(not isinstance(author, str) or not author for author in authors):
        raise ValueError("model_override_comment_authors must list comment authors")
    return settings
