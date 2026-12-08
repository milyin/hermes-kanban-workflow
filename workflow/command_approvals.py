"""Resolve shipped command requirements and reconcile their profile allowlists."""
# Copyright (c) 2026

import json
import subprocess

from deployment import deployment_home, hermes
from github_app import _project_key, read_project_config
from profile_github import PUSH_REF, PUSH_URL, repository_for_url
from profile_names import installed_profile_names, profile_directory
from project import write_runtime_text
from project_policy import read_yaml
from runtime_packages import check_parents


WIKI_SETTINGS = "kanban-workflow/wiki-report.yaml"
OWNERSHIP = "kanban-workflow/command-approvals.json"

# The Architect prompt is also used by the scheduled strategic/plan job.
# The other profiles and built-in jobs require no additional terminal exceptions.
PROFILE_REQUIREMENTS = {"architect": ("wiki-report",)}


def wiki_url(value):
    if (not isinstance(value, str) or not PUSH_URL.fullmatch(value) or not value.endswith(".wiki.git")
            or value.rsplit("/", 1)[-1].removesuffix(".wiki.git") in {"", ".", ".."}):
        raise ValueError("Provide the literal GitHub HTTPS Wiki URL, ending in .wiki.git")
    return value


def wiki_branch(value):
    if (not isinstance(value, str) or value.startswith("refs/") or not PUSH_REF.fullmatch(f"HEAD:{value}")
            or subprocess.run(["git", "check-ref-format", f"refs/heads/{value}"], capture_output=True).returncode):
        raise ValueError("Provide the Wiki branch name (for example master)")
    return value


def read_wiki_settings(home):
    path = home / WIKI_SETTINGS
    check_parents(home, path)
    settings = read_yaml(path)
    if settings is None:
        return None
    if settings.keys() != {"url", "branch"}:
        raise ValueError("Wiki reporting requires both url and branch")
    return {"url": wiki_url(settings["url"]), "branch": wiki_branch(settings["branch"])}


def desired_approvals(wiki):
    """Return profile-to-command requirements for the supplied local configuration."""
    if wiki is None:
        return {}
    command = f"git push -- {wiki_url(wiki['url'])} HEAD:{wiki_branch(wiki['branch'])}"
    return {role: (command,) for role, features in PROFILE_REQUIREMENTS.items() if "wiki-report" in features}


def wiki_prerequisites(home, wiki):
    if wiki is None:
        return "Wiki reporting needs a destination URL and branch."
    try:
        config = read_project_config(home)
        if config is None:
            return "Wiki reporting needs GitHub App settings and a host PEM key."
        if repository_for_url(wiki["url"]) not in config["repositories"]:
            return "Wiki reporting needs its repository listed in the GitHub App settings."
        _project_key(home)
    except (OSError, ValueError):
        return "Wiki reporting needs valid GitHub App settings and a private host PEM key."
    return None


def _allowlist(config, profile):
    import yaml

    entries = config.get("command_allowlist", [])
    if isinstance(entries, str):
        try:
            entries = yaml.safe_load(entries)
        except yaml.YAMLError:
            entries = None
    if not isinstance(entries, list) or any(not isinstance(entry, str) for entry in entries):
        raise ValueError(f"Repair command_allowlist for {profile} before reconciling workflow approvals")
    return entries


def reconcile_approvals(root, desired):
    """Apply a trusted profile-to-command mapping under the deployment installation lock.

    Remove only obsolete entries added by this reconciler. Field Service can call
    this after applying the operator's authorization policy to the desired rules.
    """
    home = deployment_home(root)
    state_path = home / OWNERSHIP
    check_parents(home, state_path)
    previous = read_yaml(state_path) or {}
    for entries in previous.values():
        if not isinstance(entries, list) or any(not isinstance(entry, str) for entry in entries):
            raise ValueError("Invalid workflow command approval ownership")

    installed = set(installed_profile_names(home))
    if missing := desired.keys() - installed:
        raise ValueError(f"Install the profiles before applying workflow approvals ({', '.join(sorted(missing))})")
    owned, pending, changes = {}, dict(previous), {}
    for profile in sorted((previous.keys() | desired.keys()) & installed):
        path = profile_directory(home, profile) / "config.yaml"
        check_parents(home, path)
        current = _allowlist(read_yaml(path) or {}, profile)
        old = previous.get(profile, [])
        required = tuple(dict.fromkeys(desired.get(profile, ())))
        updated = current.copy()
        for rule in old:
            if rule not in required and rule in updated:
                updated.remove(rule)
        for rule in required:
            if rule not in updated:
                updated.append(rule)
        additions = [rule for rule in required if rule in old or rule not in current]
        if additions:
            owned[profile] = additions
            pending[profile] = list(dict.fromkeys([*old, *additions]))
        if updated != current:
            changes[profile] = updated

    # Keep both the old and new ownership until all writes succeed so a rerun
    # can complete a partial change without mistaking a managed rule for a local one.
    if pending != previous:
        write_runtime_text(state_path, json.dumps(pending, indent=2) + "\n")
    for profile, entries in changes.items():
        try:
            hermes(root, "config", "set", "command_allowlist", json.dumps(entries), profile=profile, capture=True)
        except subprocess.CalledProcessError:
            raise ValueError(f"Hermes could not set command_allowlist for {profile}") from None
        if _allowlist(read_yaml(profile_directory(home, profile) / "config.yaml") or {}, profile) != entries:
            raise ValueError(f"Hermes did not save command_allowlist for {profile}")
    if owned != pending:
        write_runtime_text(state_path, json.dumps(owned, indent=2) + "\n")
