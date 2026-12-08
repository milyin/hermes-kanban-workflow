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
    "network": {"enabled": False, "mode": "full", "allow_local_binding": False, "domains": {}},
}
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
    if not isinstance(network, dict) or set(network) != {"enabled", "mode", "allow_local_binding", "domains"}:
        raise ValueError("Codex sandbox network requires only enabled, mode, allow_local_binding and domains")
    if type(network["enabled"]) is not bool or type(network["allow_local_binding"]) is not bool:
        raise ValueError("Codex sandbox network enabled and allow_local_binding must be boolean")
    # Existing installations keep their domain rules when retiring the read-only proxy mode.
    mode = "full" if network["mode"] == "limited" else network["mode"]
    if mode not in ("full", "direct"):
        raise ValueError("Codex sandbox network mode must be full or direct")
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
    if network["enabled"] and mode == "full" and "allow" not in domains.values():
        raise ValueError("Enabling the Codex sandbox network requires at least one allowed domain")
    return {**data, "network": {**network, "mode": mode, "domains": dict(sorted(domains.items()))}}


def toml_table(fields):
    # All keys and string values use TOML basic strings, whose escaping is shared by JSON.
    return "{" + ", ".join(json.dumps(key, ensure_ascii=False) + " = " + (
        toml_table(value) if isinstance(value, dict) else json.dumps(value, ensure_ascii=False)
    ) for key, value in fields.items()) + "}"


def launch_configuration(policy, home, workspace, *, inspect_only=False, previous_profile=None, evidence_paths=()):
    policy = validate_policy(policy)
    filesystem = "read-only" if inspect_only else policy["filesystem"]
    network = {**policy["network"], "allow_upstream_proxy": False}
    direct = network["mode"] == "direct"
    if direct:
        network = {"enabled": network["enabled"]}
    if inspect_only or (evidence_paths and not direct):
        network["enabled"] = False
    private = ("kanban-workflow", "config.yaml", ".env", "auth.json", "credentials", "state.db",
               "profiles", "scripts", "cron", "project-state", "codex/auth.json", "codex/config.toml")
    permissions = {
        "extends": ":" + filesystem,
        "filesystem": {**{str(Path(path).resolve()): "read" for path in evidence_paths},
                       **{str((home / path).resolve()): "deny" for path in private}},
        "network": network,
    }
    encoded = toml_table(permissions)
    profile = "hermes_kanban_" + sha256(encoded.encode()).hexdigest()[:20]
    overrides = (
        f'default_permissions="{profile}"',
        f"permissions.{profile}={encoded}",
        f"projects={toml_table({str(workspace.resolve()): {'trust_level': 'untrusted'}})}",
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
