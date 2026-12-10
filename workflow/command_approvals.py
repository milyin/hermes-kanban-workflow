"""Read project command requirements and reconcile their profile allowlists."""
# Copyright (c) 2026

import json
import re
import shlex
import subprocess

from deployment import deployment_home, environment, hermes
from github_app import load_config as load_app_config, private_file, validate_private_key
from profile_github import is_preapproved_push, repository_for_url, scratch_transport
from profile_names import PROFILE_NAME, installed_profile_names, profile_directory
from project import write_runtime_text
from project_policy import read_project_setting, read_yaml
from runtime_packages import check_parents


SETTINGS = "command-approvals.yaml"
OWNERSHIP = "kanban-workflow/command-approvals.json"


# Userinfo can contain a token even when there is no colon or password.
URL_USERINFO = re.compile(r"[a-z][a-z0-9+.-]*://[^/\s?#]*@", re.IGNORECASE)

# Read the installed Hermes detector's keys so aliases from its version are
# rejected too. Native non-terminal grants have reserved names and namespaces.
NATIVE_CLASSIFY = """
from agent.redact import redact_sensitive_text
from approval.detection import patterns, remote_vcs
from approval.floors import _has_allowlist_shell_operator
from tools.file_tools_write_guards import _APPROVAL_WRITE_CLASSES

categories = set(patterns._PATTERN_KEY_ALIASES)
categories.update(_APPROVAL_WRITE_CLASSES)
categories.update(("execute_code", "mcp_elicitation", "protected_instruction_file",
                   "shell command via -c/-lc flag"))
for module in (patterns, remote_vcs):
    categories.update(value for name, value in vars(module).items()
                      if name.endswith("_DESCRIPTION") and isinstance(value, str))
reserved = ("arbitrary program execution via ", "mcp:", "plugin_rule:")

def classify(command):
    if command in categories or command.startswith(reserved):
        return "category"
    if redact_sensitive_text(command, force=True, redact_url_credentials=True,
                             keep_phone_numbers=True) != command:
        return "credential"
    if _has_allowlist_shell_operator(command):
        return "literal"
    return "ok"

print("workflow-approval-results:" + json.dumps([classify(command) for command in payload]))
"""


def _validate_declarations(settings):
    for profile, commands in settings.items():
        if not isinstance(profile, str) or not PROFILE_NAME.fullmatch(profile):
            raise ValueError(f"{SETTINGS} contains an invalid profile name")
        if not isinstance(commands, (list, tuple)) or any(
            not isinstance(command, str) or not command or command != command.strip()
            or not command.isprintable()
            for command in commands
        ):
            raise ValueError(f"{SETTINGS} requires a list of literal, single-line commands for {profile}")
        if any(URL_USERINFO.search(command) for command in commands):
            raise ValueError(f"{SETTINGS} must not contain credentials or URL userinfo for {profile}")
        if any(any(char in command for char in "*?[") for command in commands):
            raise ValueError(f"{SETTINGS} requires commands without glob characters for {profile}")


def desired_approvals(home):
    """Read project declarations before validating them against Hermes at reconciliation."""
    settings = read_project_setting(home, SETTINGS) or {}
    if any(not isinstance(commands, list) for commands in settings.values()):
        raise ValueError(f"{SETTINGS} must map profiles to lists of commands")
    _validate_declarations(settings)
    return {profile: tuple(dict.fromkeys(commands)) for profile, commands in settings.items() if commands}


def native_approval_probe(root, source, payload, *, env=None):
    """Run a read-only Python probe with the CLI's dependency interpreter."""
    # The standard code module reads one input line. The payload is data and
    # stays off the process command line, including on rejected declarations.
    script = "import json\npayload = json.loads(" + repr(json.dumps(payload)) + ")\n" + source
    result = subprocess.run(
        ["hermes", "--run-module", "code"], cwd=root, env=env or environment(root), input=f"exec({script!r})\n",
        capture_output=True, text=True, timeout=30, check=True,
    )
    marker = "workflow-approval-results:"
    return json.loads(result.stdout.rsplit(marker, 1)[1].splitlines()[0])


def check_native_rules(root, desired):
    commands = [(profile, command) for profile, rules in desired.items() for command in rules]
    if not commands:
        return
    try:
        results = native_approval_probe(root, NATIVE_CLASSIFY, [command for _, command in commands])
        if (not isinstance(results, list) or len(results) != len(commands)
                or any(result not in ("ok", "category", "credential", "literal") for result in results)):
            raise ValueError("Invalid native approval validation result")
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        raise ValueError("Could not validate project command approvals with the installed Hermes launcher") from None
    for (profile, _), result in zip(commands, results):
        if result == "category":
            raise ValueError(f"{SETTINGS} can only grant literal commands, not Hermes approval categories ({profile})")
        if result == "credential":
            raise ValueError(f"{SETTINGS} must not contain credentials for {profile}")
        if result == "literal":
            raise ValueError(f"{SETTINGS} requires a command Hermes can match literally for {profile}")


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


def read_allowlist(home, profile):
    path = profile_directory(home, profile) / "config.yaml"
    check_parents(home, path)
    return _allowlist(read_yaml(path) or {}, profile)


def save_allowlist(root, home, profile, entries):
    try:
        hermes(root, "config", "set", "command_allowlist", json.dumps(entries), profile=profile, capture=True)
    except subprocess.CalledProcessError:
        raise ValueError(f"Hermes could not set command_allowlist for {profile}") from None
    if read_allowlist(home, profile) != entries:
        raise ValueError(f"Hermes did not save command_allowlist for {profile}")


def read_owned_approvals(home):
    """Read the exact approvals previously managed by setup."""
    state_path = home / OWNERSHIP
    check_parents(home, state_path)
    previous = read_yaml(state_path) or {}
    for profile, entries in previous.items():
        if (not isinstance(profile, str) or not PROFILE_NAME.fullmatch(profile)
                or not isinstance(entries, list) or any(not isinstance(entry, str) for entry in entries)):
            raise ValueError("Invalid workflow command approval ownership")
    return previous


def reconcile_approvals(root, desired):
    """Apply a trusted profile-to-command mapping under the deployment installation lock.

    Remove only obsolete entries added by this reconciler. Field Service can call
    this after applying the operator's authorization policy to the desired rules.
    """
    _validate_declarations(desired)
    check_native_rules(root, desired)
    home = deployment_home(root)
    state_path = home / OWNERSHIP
    previous = read_owned_approvals(home)

    installed = set(installed_profile_names(home))
    if missing := desired.keys() - installed:
        raise ValueError(f"Install the profiles before applying workflow approvals ({', '.join(sorted(missing))})")
    owned, pending, changes = {}, dict(previous), {}
    for profile in sorted((previous.keys() | desired.keys()) & installed):
        current = read_allowlist(home, profile)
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
        save_allowlist(root, home, profile, entries)
    if owned != pending:
        write_runtime_text(state_path, json.dumps(owned, indent=2) + "\n")


def report_approval_prerequisites(home, desired):
    pushes = {}
    for profile, rules in desired.items():
        for rule in rules:
            try:
                args = shlex.split(rule)
            except ValueError:
                continue
            if args and args[0] == "git" and is_preapproved_push(args[1:]):
                pushes.setdefault(profile, set()).add(repository_for_url(args[3]))
    if not pushes:
        return

    try:
        scratch = scratch_transport(home)
        if scratch is not None:
            profiles = [profile for profile, repositories in pushes.items()
                        if repositories - {scratch[0]}]
        else:
            config = load_app_config(home / "kanban-workflow/github-app.yaml")
            validate_private_key(private_file(config["private_key"]))
            profiles = []
    except (OSError, ValueError):
        profiles = list(pushes)
    if profiles:
        print("GitHub App publication prerequisite for configured pushes "
              f"({', '.join(profiles)}): configure deployment App settings and a host PEM key, "
              "or supply the managed scratch credential for the test destination.")
