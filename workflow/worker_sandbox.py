"""Translate project sandbox settings to a native Codex permission profile."""
# Copyright (c) 2026

from hashlib import sha256
import json
from pathlib import Path
import re


POLICY_PATH = "codex-sandbox.yaml"
DEFAULT_POLICY = {
    "version": 1,
    "filesystem": "workspace",
    "network": {"enabled": False, "direct": False, "allow_local_binding": True, "domains": {}},
}
PRIVATE_PATHS = ("kanban-workflow", "config.yaml", ".env", "auth.json", "credentials", "state.db",
                 "profiles", "scripts", "cron", "project-state", "codex/auth.json", "codex/config.toml")
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
DOMAIN = re.compile(rf"(?:\*\.)?{LABEL}(?:\.{LABEL})*", re.ASCII)


def validate_policy(data):
    if not isinstance(data, dict) or set(data) != {"version", "filesystem", "network"}:
        raise ValueError("Codex sandbox policy requires only version, filesystem and network")
    if type(data["version"]) is not int or data["version"] != 1:
        raise ValueError("Codex sandbox policy version must be 1")
    if data["filesystem"] not in ("workspace", "read-only"):
        raise ValueError("Codex sandbox filesystem must be workspace or read-only")
    network = data["network"]
    required = {"enabled", "domains"}
    if not isinstance(network, dict) or not required <= network.keys() <= required | {"direct", "allow_local_binding"}:
        raise ValueError("Codex sandbox network requires enabled and domains, with optional direct and allow_local_binding")
    allow_local_binding = network.get("allow_local_binding", DEFAULT_POLICY["network"]["allow_local_binding"])
    if type(network["enabled"]) is not bool or type(allow_local_binding) is not bool:
        raise ValueError("Codex sandbox network enabled and allow_local_binding must be boolean")
    direct = network.get("direct", False)
    if type(direct) is not bool:
        raise ValueError("Codex sandbox network direct must be boolean")
    if not isinstance(network["domains"], dict):
        raise ValueError("Codex sandbox domains must map host patterns to allow or deny")
    domains = {}
    for domain, action in network["domains"].items():
        if not isinstance(domain, str) or not DOMAIN.fullmatch(domain.lower()) or action not in ("allow", "deny"):
            raise ValueError("Codex sandbox domains must use DNS host patterns and allow or deny")
        canonical = domain.lower()
        if canonical in domains:
            raise ValueError("Codex sandbox domains must be unique ignoring case")
        domains[canonical] = action
    if network["enabled"] and not direct and "allow" not in domains.values():
        raise ValueError("Enabling the Codex sandbox network requires at least one allowed domain")
    return {**data, "network": {"enabled": network["enabled"], "direct": direct,
                                "allow_local_binding": allow_local_binding,
                                "domains": dict(sorted(domains.items()))}}


def toml_table(fields):
    # All keys and string values use TOML basic strings, whose escaping is shared by JSON.
    return "{" + ", ".join(json.dumps(key, ensure_ascii=False) + " = " + (
        toml_table(value) if isinstance(value, dict) else json.dumps(value, ensure_ascii=False)
    ) for key, value in fields.items()) + "}"


def launch_configuration(policy, home, workspace, *, inspect_only=False, previous_profile=None, evidence_paths=(),
                         private_paths=()):
    policy = validate_policy(policy)
    filesystem = "read-only" if inspect_only else policy["filesystem"]
    workspace = workspace.resolve()
    workspace_rules = {}
    if filesystem == "workspace":
        # A writable .git path keeps Codex from mounting an empty placeholder in the scratch workspace.
        workspace_rules[str(workspace / ".git")] = "write"
    network = policy["network"]
    direct = network.pop("direct")
    if direct:
        network = {"enabled": network["enabled"]}
    else:
        network.update(mode="full", allow_upstream_proxy=False)
    if inspect_only or (evidence_paths and not direct):
        network["enabled"] = False
    if network["enabled"] and not direct:
        # Network-enabled workers need local IPC even with filtered HTTP(S) egress.
        network["dangerously_allow_all_unix_sockets"] = True
    permissions = {
        "extends": ":" + filesystem,
        "filesystem": {**workspace_rules,
                       **{str(Path(path).resolve()): "read" for path in evidence_paths},
                       **{str(Path(path).resolve()): "deny" for path in private_paths},
                       **{str((home / path).resolve()): "deny" for path in PRIVATE_PATHS}},
        "network": network,
    }
    encoded = toml_table(permissions)
    profile = "hermes_kanban_" + sha256(encoded.encode()).hexdigest()[:20]
    overrides = (
        f'default_permissions="{profile}"',
        f"permissions.{profile}={encoded}",
        f"projects={toml_table({str(workspace): {'trust_level': 'untrusted'}})}",
        "project_root_markers=[]",
        'approval_policy="never"',
        "features.network_proxy=" + ("true" if network["enabled"] and not direct else "false"),
    )
    if evidence_paths:
        overrides += ("features.apps=false", "features.plugins=false")
    # The standalone TUI can restore the recorded ID without selecting named permissions.
    if previous_profile and previous_profile != profile and re.fullmatch(r"hermes_kanban_[0-9a-f]{20}", previous_profile):
        overrides += (f"permissions.{previous_profile}={encoded}",)
    return profile, overrides
