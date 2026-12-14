"""Read settings from the bound project workflow checkout."""
# Copyright (c) 2026

import os
import stat

from workprompts import recorded_repository


def read_yaml(path):
    import yaml

    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ValueError(f"Could not open {path} as a regular YAML file") from error
    with os.fdopen(descriptor, encoding="utf-8") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError(f"{path} must be a regular YAML file")
        try:
            settings = yaml.safe_load(file)
        except (ValueError, RecursionError, yaml.YAMLError) as error:
            raise ValueError(f"{path} must contain valid YAML") from error
    if not isinstance(settings, dict):
        raise ValueError(f"{path} must contain a YAML mapping")
    return settings


def read_project_setting(home, filename):
    repository = recorded_repository(home)
    if repository is None:
        return None
    if not repository.is_dir():
        raise ValueError(f"The project workflow checkout is unavailable at {repository}")
    return read_yaml(repository / filename)


def project_repositories(home):
    """Return repository destinations and release policy from the project workflow."""
    import re
    import subprocess

    from project import relative_path

    repo_pattern = re.compile(r"[a-z0-9][a-z0-9-]*/[a-z0-9_.-]+", re.IGNORECASE | re.ASCII)
    login_pattern = re.compile(r"[a-z0-9][a-z0-9-]{0,38}", re.IGNORECASE | re.ASCII)
    data = read_project_setting(home, "repositories.yaml")
    if data is None:
        return {"repositories": []}
    if set(data) - {"operator", "repositories"}:
        raise ValueError("repositories.yaml supports operator and repositories")
    operator = data.get("operator")
    if operator is not None and (not isinstance(operator, str) or not login_pattern.fullmatch(operator)):
        raise ValueError("repositories.yaml operator must be a GitHub login")
    repos = data.get("repositories", {})
    if not isinstance(repos, dict):
        raise ValueError("repositories.yaml repositories must map GitHub owner/repo keys to settings")
    entries = {}
    for name, options in repos.items():
        if not isinstance(name, str) or not repo_pattern.fullmatch(name) or name.endswith(("/.", "/..", ".git")):
            raise ValueError(f"Invalid GitHub repository in repositories.yaml: {name!r}")
        repository = name.lower()
        if repository in entries or not isinstance(options, dict) or set(options) - {
            "base_branch", "final_branch", "approvers", "required_checks", "source_url", "path",
        }:
            raise ValueError(f"Invalid or duplicate settings for {repository} in repositories.yaml")
        base = options.get("base_branch")
        final = options.get("final_branch", base)
        for branch in (base, final):
            if (not isinstance(branch, str) or branch.startswith("-") or
                    subprocess.run(["git", "check-ref-format", f"refs/heads/{branch}"],
                                   capture_output=True).returncode):
                raise ValueError(f"Configure valid base and final branches for {repository}")
        source = options.get("source_url", repository)
        if not isinstance(source, str) or not repo_pattern.fullmatch(source):
            raise ValueError(f"source_url for {repository} must be a GitHub owner/repo")
        if "path" in options:
            relative = options["path"]
            if not isinstance(relative, str):
                raise ValueError(f"path for {repository} must be relative to the card directory")
            relative_path(relative)
        for key in ("approvers", "required_checks"):
            values = options.get(key, [])
            if not isinstance(values, list) or any(
                not isinstance(value, str) or not value.strip() for value in values
            ):
                raise ValueError(f"{key} for {repository} must be a list of strings")
        entries[repository] = {**options, "url": repository, "source_url": source.lower(),
                               "base_branch": base, "final_branch": final}
    return {"operator": operator, "repositories": list(entries.values())}
