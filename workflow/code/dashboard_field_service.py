"""Preview and apply the distinct maintenance directions from the installed dashboard."""

from hashlib import sha256
from pathlib import Path
import re
import subprocess

from dashboard_settings import Conflict, version
from deployment import UNINSTALLED, source_checkout
from field_service import describe_changes, merge_rules
import field_service_conflicts as conflicts
from field_service_settings import SETTINGS, directions
from project import github_repo
from project_branches import INSTALLATION_ID
from runtime_packages import read_file
from runtime_sources import REVISION, _capture_changes, capture_runtime
from template_update import (INSTALLED_REF, MERGE_IDENTITY, PENDING_REF, PUBLICATION_REPOSITORY, SOURCE_REF,
                             MergeConflict, PublicationRefChanged, ancestor, current_branch, fetch_upstream, git, git_path,
                             publication_tip, publish_pull_request, require_clean, revision, run_update,
                             template_lease, unmerged_paths, upstream_settings)
from workprompts import registered_repository


DIRECTIONS = {"pull": "downstream", "push": "upstream"}


class MaintenanceFailed(ValueError):
    """The maintenance action did not produce its verified receipt."""


def git_names(checkout, *revisions):
    return git(checkout, "diff", "--name-only", "--no-renames", "-z", *revisions, "--").stdout.split("\0")[:-1]


def snapshot(home, checkout):
    head = revision(checkout)
    if not head:
        raise ValueError("The workflow source checkout is unavailable.")
    installed = revision(checkout, INSTALLED_REF)
    baseline = revision(checkout, SOURCE_REF) or installed or head
    pending = revision(checkout, PENDING_REF)
    runtime = _capture_changes(checkout, home, baseline, also_installed=pending or None)
    digests = {name: None if change is None else [change[0], sha256(change[1]).hexdigest()]
               for name, change in sorted(runtime.items())}
    return {
        "head": head, "installed": installed or None, "pending": pending or None, "baseline": baseline,
        "runtime": digests, "local": git_names(checkout, installed or baseline, head),
        "conflicts": unmerged_paths(checkout),
        "dirty": bool(git(checkout, "status", "--porcelain", "--untracked-files=all").stdout),
    }


def file_list(paths):
    return {"paths": sorted(paths)[:50], "count": len(paths)}


def overview(home):
    checkout = source_checkout(home)
    enabled = directions(home)
    state = snapshot(home, checkout)
    incident = conflicts.current(home)
    if incident:
        incident = {**incident, "files": file_list(incident["paths"]),
                    "can_prepare": bool(incident["captured"] and incident["aborted"] and not state["dirty"]
                                        and not state["runtime"] and incident["local"] == state["head"]
                                        and (enabled["downstream"] or enabled["upstream"]))}
    return {
        "source": "Runtime/kanban-workflow/source", "permissions": f"Runtime/{SETTINGS}",
        "allowed": {action: enabled[key] for action, key in DIRECTIONS.items()},
        "head": state["head"], "installed": state["installed"], "pending": state["pending"],
        "runtime": file_list(state["runtime"]), "local": file_list(state["local"]),
        "conflicts": file_list(state["conflicts"]), "dirty": state["dirty"], "incident": incident,
    }


def remote_revision(checkout, remote, ref, *, required):
    result = git(checkout, "ls-remote", "--refs", "--", remote, ref).stdout.strip()
    if not result and not required:
        return None
    oid, _, found = result.partition("\t")
    if found != ref or not REVISION.fullmatch(oid):
        raise ValueError("Field Service could not identify the configured remote revision.")
    return oid


def plan(home, checkout, action):
    enabled = directions(home)
    if action not in DIRECTIONS or not enabled[DIRECTIONS[action]]:
        raise PermissionError("This direction is disabled for this deployment.")
    if (home / UNINSTALLED).exists() or (home / UNINSTALLED).is_symlink():
        raise Conflict
    state = snapshot(home, checkout)
    if git_path(checkout, "MERGE_HEAD").exists():
        raise MergeConflict(checkout, revision(checkout, "MERGE_HEAD"), state["conflicts"])
    require_clean(checkout)
    branch = current_branch(checkout)
    if not branch:
        raise ValueError("Switch the workflow source to its installation branch.")
    identity = read_file(home / INSTALLATION_ID)[0].decode().strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", identity):
        raise ValueError("No valid installation identity.")
    settings = upstream_settings(checkout, branch, identity, save=False)
    remote, source, publish_branch = (settings[key] for key in ("remote", "source", "branch"))
    url = git(checkout, "remote", "get-url", remote).stdout.strip()
    try:
        target = github_repo(url)
    except ValueError:
        if action != "pull" or not Path(url).is_absolute():
            raise ValueError("Use a supported credential-free source URL or a configured local checkout.") from None
        target = "Configured local remote"
    if action == "push" and target != PUBLICATION_REPOSITORY:
        raise ValueError("The workflow source must target the authorized publication repository.")
    upstream = remote_revision(checkout, remote, source, required=True)
    remote_head = (remote_revision(checkout, remote, f"refs/heads/{publish_branch}", required=False)
                   if action == "push" else upstream)
    rules = merge_rules(registered_repository(home))
    incident = conflicts.current(home)
    if not conflicts.match(incident, state["head"], upstream, rules if enabled["downstream"] else ()):
        incident = None
    prepared = incident and incident["candidate"] if not state["runtime"] else None
    value = version(home, checkout, action, settings, state, url, upstream, remote_head, rules, prepared)
    preview = {"version": value, "target": target, "action": action, "source_branch": source.removeprefix("refs/heads/"),
               "branch": publish_branch if action == "push" else branch,
               "remote_head": remote_head, "upstream": upstream, "head": state["head"],
               "runtime": file_list(state["runtime"]), "local": file_list(state["local"]),
               "candidate": prepared["head"] if prepared else None}
    return preview, state, settings, rules, incident


def preview(home, action):
    checkout = source_checkout(home)
    with template_lease(checkout, home, blocking=False) as lease:
        if not lease:
            raise Conflict
        return plan(home, checkout, action)[0]


def prepare_reconciliation(home, data):
    if not isinstance(data, dict) or set(data) != {"incident"} or not isinstance(data["incident"], str):
        raise ValueError("Select the current Field Service conflict.")
    checkout = source_checkout(home)
    with template_lease(checkout, home, blocking=False) as lease:
        if not lease:
            raise Conflict
        enabled = directions(home)
        action = "pull" if enabled["downstream"] else "push"
        _, state, _, _, incident = plan(home, checkout, action)
        if not incident or incident["id"] != data["incident"] or state["runtime"] or state["pending"]:
            raise Conflict
        if incident["candidate"]:
            return {"prepared": True}
        return conflicts.prepare(home, checkout, incident)


def push(home, checkout, state, settings, upstream, captured, rules, expected_head, incident=None):
    remote, source, tracking, branch = (settings[key] for key in ("remote", "source", "tracking", "branch"))
    head = state["head"]
    if fetch_upstream(checkout, remote, source, tracking, head, current_branch(checkout)) != upstream:
        raise Conflict
    if state["pending"] or (incident is None and not ancestor(checkout, upstream, head)):
        raise MaintenanceFailed("Pull the current base and complete any pending install before pushing a draft.")
    if incident is not None:
        head = conflicts.import_candidate(home, checkout, incident, upstream, captured)
    elif captured != state["baseline"]:
        if head == state["baseline"]:
            head = captured
        else:
            merged = git(checkout, "merge-tree", "--write-tree", head, captured, check=False)
            if merged.returncode:
                raise MaintenanceFailed("Runtime changes conflict with committed changes in the source checkout.")
            tree = merged.stdout.strip()
            if not REVISION.fullmatch(tree):
                raise MaintenanceFailed("Could not verify the combined publication tree.")
            head = git(checkout, *MERGE_IDENTITY, "commit-tree", tree, "-p", head,
                       "-m", "Capture installed workflow edits for the upstream draft").stdout.strip()
    candidate = publication_tip(checkout, upstream, head, rules)
    try:
        return publish_pull_request(
            checkout, home, upstream, candidate, remote, source, branch,
            lambda repo, base, tip: describe_changes(home, repo, base, tip), draft_only=True,
            expected_head=expected_head,
        )
    except PublicationRefChanged as error:
        raise Conflict from error
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        raise MaintenanceFailed("Draft publication could not be verified. Check App access and the target draft, then preview again.") from error


def apply(home, action, data):
    if (not isinstance(data, dict) or set(data) != {"version", "confirmed"}
            or data["confirmed"] is not True or not isinstance(data["version"], str)):
        raise ValueError("Confirm the preview before applying the maintenance action.")
    checkout = source_checkout(home)
    with template_lease(checkout, home, blocking=False) as lease:
        if not lease:
            raise Conflict
        preview, state, settings, rules, incident = plan(home, checkout, action)
        if preview["version"] != data["version"]:
            raise Conflict
        captured = capture_runtime(checkout, home, state["baseline"], also_installed=state["pending"])
        if state != snapshot(home, checkout):
            raise Conflict
        if not directions(home)[DIRECTIONS[action]] or (home / UNINSTALLED).exists() or (home / UNINSTALLED).is_symlink():
            raise Conflict
        prepared = incident if preview["candidate"] else None
        if action == "push":
            return push(home, checkout, state, settings, preview["upstream"], captured, rules, preview["remote_head"],
                        incident=prepared)
        tree = git(checkout, "rev-parse", captured + "^{tree}").stdout.strip()
        def reconcile(repo, upstream, source):
            conflicts.adopt(home, repo, prepared, upstream, source)

        try:
            status = run_update(checkout, home.parent, home, downstream=True, keep_local=rules,
                                expected_upstream=preview["upstream"], expected_tree=tree, quiet=True,
                                reconcile=reconcile if prepared else None)
        except MergeConflict as conflict:
            conflicts.record(home, conflict, rules)
            raise
        installed = revision(checkout, INSTALLED_REF)
        if status or not installed or installed != revision(checkout) or revision(checkout, PENDING_REF):
            raise MaintenanceFailed("The pulled revision could not be verified as installed. Check the deployment and retry.")
        conflicts.clear(home)
        return {"installed": installed, "upstream": preview["upstream"]}
