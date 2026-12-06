"""Read the installed board defaults and project overrides."""
# Copyright (c) 2026

from pathlib import Path

from profile_names import profile_name
from project_policy import read_yaml


def board_settings(repository=None):
    code = Path(__file__).resolve().parent
    defaults = code / "board.yaml"
    if not defaults.is_file():
        defaults = code / "code" / "board.yaml"
    settings = {}
    for path in (defaults, repository / "board.yaml" if repository else None):
        if path is None or not path.is_file():
            continue
        values = read_yaml(path)
        if not isinstance(values, dict) or set(values) - {
            "board", "review_profile", "model_override_comment_authors",
        }:
            raise ValueError(f"Invalid board settings in {path}")
        settings.update(values)
    if "review_profile" in settings:
        settings["review_profile"] = profile_name(settings["review_profile"])
    authors = settings.get("model_override_comment_authors", [])
    if not isinstance(authors, list) or any(not isinstance(author, str) or not author for author in authors):
        raise ValueError("model_override_comment_authors must list comment authors")
    return settings
