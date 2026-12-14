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


def _validate_keys(data, field, required, optional=()):
    if not isinstance(data, dict):
        raise ValueError(f"{field} must be a mapping")
    for key, expected in required.items():
        if key not in data:
            path = f"{field}.{key}" if field == "network" else key
            raise ValueError(f"{path} is required and must be {expected}")
    for position, key in enumerate(data, 1):
        if key not in required and key not in optional:
            # Arbitrary keys can contain sensitive text. Identify their position without echoing them.
            if field == "network" and key == "mode":
                raise ValueError("network.mode is unsupported")
            raise ValueError(f"{field} has an unexpected key at mapping entry {position}")


def validate_policy(data):
    _validate_keys(data, "Policy", {"version": "the integer 1", "filesystem": "a string", "network": "a mapping"})
    if type(data["version"]) is not int or data["version"] != 1:
        raise ValueError("version must be the integer 1")
    if data["filesystem"] not in ("workspace", "read-only"):
        raise ValueError("filesystem must be the string workspace or read-only")
    network = data["network"]
    _validate_keys(network, "network", {"enabled": "a boolean", "domains": "a mapping"},
                   ("direct", "allow_local_binding"))
    direct = network.get("direct", DEFAULT_POLICY["network"]["direct"])
    allow_local_binding = network.get("allow_local_binding", DEFAULT_POLICY["network"]["allow_local_binding"])
    for key, value in (("enabled", network["enabled"]), ("direct", direct), ("allow_local_binding", allow_local_binding)):
        if type(value) is not bool:
            raise ValueError(f"network.{key} must be a boolean")
    if not isinstance(network["domains"], dict):
        raise ValueError("network.domains must be a mapping of DNS host patterns to allow or deny")
    domains = {}
    for position, (domain, action) in enumerate(network["domains"].items(), 1):
        if not isinstance(domain, str) or not DOMAIN.fullmatch(domain.lower()):
            raise ValueError(f"network.domains entry {position} must use a DNS host pattern as its key")
        if action not in ("allow", "deny"):
            raise ValueError(f"network.domains entry {position} must use the string allow or deny as its value")
        canonical = domain.lower()
        if canonical in domains:
            raise ValueError(f"network.domains entry {position} duplicates a host pattern ignoring case")
        domains[canonical] = action
    if network["enabled"] and not direct and "allow" not in domains.values():
        raise ValueError("network.domains must contain an allow rule when network.enabled is true "
                         "and network.direct is false")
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
