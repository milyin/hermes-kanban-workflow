"""Read project command requirements and reconcile their profile allowlists."""
# Copyright (c) 2026

import json
import subprocess

from deployment import deployment_home, hermes
from profile_names import installed_profile_names, profile_directory, profile_name
from project import write_runtime_text
from project_policy import read_project_setting, read_yaml
from runtime_packages import check_parents


SETTINGS = "command-approvals.yaml"
OWNERSHIP = "kanban-workflow/command-approvals.json"


def desired_approvals(home):
    """Read the operator's literal profile-to-command declarations."""
    settings = read_project_setting(home, SETTINGS) or {}
    for profile, commands in settings.items():
        profile_name(profile)
        if not isinstance(commands, list) or any(
            not isinstance(command, str) or not command or command != command.strip()
            or not command.isprintable() or any(char in command for char in "*?[")
            for command in commands
        ):
            raise ValueError(f"{SETTINGS} requires a list of literal, single-line commands for {profile}")
    return {profile: tuple(dict.fromkeys(commands)) for profile, commands in settings.items() if commands}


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
