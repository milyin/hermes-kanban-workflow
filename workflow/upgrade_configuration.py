"""Reconcile declared deployment requirements during a Field Service update."""
# Copyright (c) 2026

import json
import re
import shlex
import shutil

from command_approvals import (SETTINGS, check_native_rules, desired_approvals, read_allowlist,
                               read_owned_approvals, report_approval_prerequisites, save_allowlist)
from deployment import environment
from github_app import private_file
from profile_names import PROFILE_NAME, installed_profile_names
from project import write_runtime_text
from project_policy import read_project_setting, read_yaml
from runtime_packages import check_parents, info, write_atomic
from workprompts import migrate_github_app_repositories, registered_repository


AUTHORIZATION = "kanban-workflow/upgrade-command-approvals.json"
PREREQUISITES = "upgrade-prerequisites.yaml"
APPROVE = "--approve-command"
EXECUTABLE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*")


def add_upgrade_options(parser):
    parser.add_argument(APPROVE, metavar="COMMAND",
                        help="authorize one exact declared command for this deployment")


def approval_args(command):
    return () if command is None else (f"{APPROVE}={command}",)


def _missing_executables(root, home):
    data = read_project_setting(home, PREREQUISITES) or {}
    executables = data.get("executables", {})
    if data.keys() - {"executables"} or not isinstance(executables, dict) or any(
        not isinstance(name, str) or not EXECUTABLE.fullmatch(name)
        or not isinstance(action, str) or not action.strip() or not action.isprintable()
        for name, action in executables.items()
    ):
        raise ValueError(f"{PREREQUISITES} requires an executables mapping from tool names to operator instructions")
    path = environment(root, home=home)["PATH"]
    return {name: action for name, action in executables.items() if not shutil.which(name, path=path)}


def read_upgrade_authorization(home):
    path = home / AUTHORIZATION
    check_parents(home, path)
    stored = read_yaml(path) or {}
    if any(not isinstance(rule, str) or not isinstance(profiles, list)
           or any(not isinstance(profile, str) or not PROFILE_NAME.fullmatch(profile) for profile in profiles)
           for rule, profiles in stored.items()):
        raise ValueError(f"Repair local upgrade command authorization in {path}")
    return stored


def _reconcile_command_approvals(root, home, explicit):
    desired = desired_approvals(home)
    if explicit is not None and not any(explicit in commands for commands in desired.values()):
        raise ValueError(f"Declare the exact command under its publishing profile in {SETTINGS} before opting in")
    if not desired:
        return

    # Validate before displaying commands or persisting operator consent.
    check_native_rules(root, desired)
    previous = read_upgrade_authorization(home)
    setup_owned = read_owned_approvals(home)
    installed = set(installed_profile_names(home))
    current = {profile: read_allowlist(home, profile) for profile in sorted(installed & desired.keys())}
    profiles_by_rule = {}
    for profile, commands in desired.items():
        for rule in commands:
            profiles_by_rule.setdefault(rule, []).append(profile)

    authorized = dict(previous)
    additions = {}
    for rule, profiles in profiles_by_rule.items():
        if rule != explicit and rule not in previous:
            continue
        seen = set(previous.get(rule, ()))
        seen.update(profile for profile, entries in setup_owned.items() if rule in entries)
        for profile in profiles:
            if profile in current and rule not in current[profile] and (rule == explicit or profile not in seen):
                additions.setdefault(profile, []).append(rule)
        authorized[rule] = sorted(seen | installed)

    # Record profiles before writing allowlists. A missing entry after an interrupted
    # write, like a revoked entry, requires explicit reauthorization.
    if authorized != previous:
        write_runtime_text(home / AUTHORIZATION, json.dumps(authorized, indent=2) + "\n")
    for profile, added in additions.items():
        entries = [*current[profile], *added]
        save_allowlist(root, home, profile, entries)
        current[profile] = entries

    for rule, profiles in profiles_by_rule.items():
        uninstalled = [profile for profile in profiles if profile not in installed]
        missing = [profile for profile in profiles if profile in current and rule not in current[profile]]
        approved = [profile for profile in profiles if profile in current and rule in current[profile]]
        if uninstalled:
            print(f"Install the profiles required for `{rule}`: {', '.join(uninstalled)}.")
        if missing:
            print(f"Local command approval missing for {', '.join(missing)}: {rule}")
        if missing or (uninstalled and rule not in authorized):
            print(f"  ./workflow update {APPROVE}={shlex.quote(rule)}")
        if approved:
            print(f"Verified local command approval for {', '.join(approved)}: {rule}")
    report_approval_prerequisites(home, desired)
    print("Remote access for declared commands is unverified.")


def reconcile_upgrade(root, home, *, approve_command=None):
    """Check project requirements with the deployment installation lock held."""
    project = registered_repository(home)
    if project is not None:
        if migrate_github_app_repositories(project):
            print(f"Removed the repository list from {project / 'github-app.yaml'} and committed the update.")
    else:
        config_path = home / "kanban-workflow/github-app.yaml"
        check_parents(home, config_path)
        if info(config_path) is not None:
            config = read_yaml(private_file(config_path))
            if config is not None and "repositories" in config:
                import yaml

                del config["repositories"]
                write_atomic(config_path, yaml.safe_dump(config, sort_keys=False).encode("utf-8"), 0o600)
                print(f"Removed the repository list from {config_path}.")
    missing = _missing_executables(root, home)
    for name, action in missing.items():
        print(f"Missing project executable `{name}`. {action}")
    _reconcile_command_approvals(root, home, approve_command)
