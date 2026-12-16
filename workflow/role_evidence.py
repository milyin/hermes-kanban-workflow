"""Verify PR delivery and perform guarded Kanban release actions."""
# Copyright (c) 2026

import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
from urllib.parse import quote

from codex_session import WorkflowError
from github_signature import signature_line
from handoff_evidence import (INTEGRATION_HOLD, INTEGRATION_RESOLVED, STACK_REVIEW_ACCEPTED, integration_context,
                              verify_integration_report)
from kanban import (board_comment, board_event, board_write, card_dir, emit, hermes_home, load, lock,
                    read_intake, references_db, save, workprompt_repository)
from references import add_references
from repository import PR_PATTERN, branch_tip, command, github_repo
from roles import MARKER, card_id, implementation_handoff, kanban, last_event, policy, show, workflow_code
from worker_contract import APPROVE_TO_HUMAN_REVIEW, APPROVE_TO_MERGE, REVIEW_APPROVALS, card_links


SHA = re.compile(r"[0-9a-f]{40}")
AUTOMATION_SIGNATURE = re.compile(
    r"(?:[—–-]\s*|(?:signed(?: off)?|reviewed) by:\s*)"
    r"(?:Codex|Hermes(?: Agent)?|Automation|Automated Reviewer)(?:\s*\([^\r\n]+\))?",
    re.IGNORECASE,
)
PR_FIELDS = ("author,autoMergeRequest,baseRefName,headRefName,headRefOid,isDraft,mergeable,mergeStateStatus,"
             "mergeCommit,mergedAt,reviewDecision,state,statusCheckRollup,url")
REWORK_PENDING = "pr_rework_pending"


def fingerprint(path):
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def attachment_matches(item, receipt, home):
    path = Path(item["stored_path"])
    return (not path.is_symlink() and path.resolve().is_relative_to(home)
            and path.is_file() and fingerprint(path) == (receipt["sha256"], receipt["size"]))


def referenced_attachments(kanban, home, card, selectors):
    attachments = json.loads(kanban("attachments", "--json", "--", card))
    receipts = []
    for selector in selectors:
        match = next((item for item in attachments
                      if selector == item["id"] or selector == item["stored_path"]), None)
        if not match:
            raise WorkflowError("A declared review artifact has no matching durable card attachment")
        path = Path(match["stored_path"])
        if path.is_symlink() or not path.resolve().is_relative_to(home) or not path.is_file():
            raise WorkflowError("A declared review attachment is unavailable")
        digest, size = fingerprint(path)
        if size != match["size"]:
            raise WorkflowError("A declared review attachment changed size")
        receipts.append({"filename": match["filename"], "sha256": digest, "size": size,
                         "attachment_id": match["id"]})
    return receipts


def archive_done(db_path, home, card, reviewed_body, reviewer_run, receipts, evidence_dir):
    """Fence the archive against the live Done state, review and evidence in a write transaction."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT status, body, claim_lock, worker_pid, current_run_id FROM tasks WHERE id = ?", (card,)
        ).fetchone()
        completion = db.execute(
            "SELECT run_id FROM task_events WHERE task_id = ? AND kind = 'completed' ORDER BY id DESC LIMIT 1", (card,)
        ).fetchone()
        run = db.execute("SELECT metadata FROM task_runs WHERE id = ? AND task_id = ? AND profile = ?",
                         (reviewer_run["id"], card, reviewer_run["profile"])).fetchone()
        if (row != ("done", reviewed_body, None, None, None) or completion != (reviewer_run["id"],)
                or not run or json.loads(run[0] or "{}") != reviewer_run.get("metadata")):
            raise WorkflowError("The card or reviewer completion changed before archive")
        for receipt in receipts:
            if "attachment_id" in receipt:
                stored = db.execute(
                    "SELECT stored_path FROM task_attachments WHERE task_id = ? AND id = ?",
                    (card, receipt["attachment_id"]),
                ).fetchone()
                if not stored or not attachment_matches({"stored_path": stored[0]}, receipt, home):
                    raise WorkflowError(f"The verified attachment for {receipt['filename']} is no longer recoverable")
            else:
                path = Path(receipt["path"])
                if (path.parent != evidence_dir or path.name != receipt["sha256"] or path.is_symlink()
                        or not path.is_file() or fingerprint(path) != (receipt["sha256"], receipt["size"])):
                    raise WorkflowError(f"The preserved evidence for {receipt['filename']} is no longer recoverable")
        # Done already released the claim and workspace and satisfied dependent cards.
        db.execute("UPDATE tasks SET status = 'archived', claim_expires = NULL, worker_started_at = NULL WHERE id = ?", (card,))
        db.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES (?, ?, ?)",
                   (card, "archived", int(time.time())))


@contextmanager
def app_github(repository, **token_options):
    from github_app import command_env, installation_token, load_config
    from profile_github import command_path, gh_environment

    home = hermes_home()
    config = load_config(home / "kanban-workflow/github-app.yaml")
    token = installation_token(config, repository, **token_options)
    with gh_environment(command_path(command_env(), home, enabled=False), token) as env:
        yield env


def merge_pr(repository, number, method, head, *, direct=False):
    from github_app import run

    with app_github(repository) as env:
        if direct:
            # gh pr merge can queue work for a future base. Request a synchronous
            # merge so GitHub either accepts this head now or rejects the request.
            response = run(["gh", "api", "--hostname", "github.com", "--method", "PUT",
                            f"repos/{repository}/pulls/{number}/merge", "-f", f"sha={head}",
                            "-f", f"merge_method={method}"], cwd=env["GH_CONFIG_DIR"], env=env, capture=True)
            if json.loads(response).get("merged") is not True:
                raise WorkflowError("GitHub did not merge the verified release integration")
        else:
            run(["gh", "pr", "merge", number, f"--{method}", "--match-head-commit", head,
                 "--repo", repository], cwd=env["GH_CONFIG_DIR"], env=env)


def gh_api(endpoint, *, paginate=False, key=None):
    args = ["gh", "api", "--hostname", "github.com"]
    if paginate:
        args.extend(("--paginate", "--slurp"))
    data = json.loads(command([*args, endpoint]))
    if key:
        return [item for page in data for item in page[key]] if paginate else data[key]
    return [item for page in data for item in page] if paginate else data


def repo_policy(manifest, repository):
    for entry in manifest["repositories"]:
        if entry.get("url") and github_repo(entry["url"]) == repository.lower():
            return entry
    raise WorkflowError(f"{repository} is outside the approved project manifest")


def pull_request(url):
    match = PR_PATTERN.fullmatch(url)
    if not match:
        raise WorkflowError("Provide the full GitHub pull request URL")
    repo, number = match.groups()
    repository = repo.lower()
    data = json.loads(command(["gh", "pr", "view", number, "-R", repository, "--json", PR_FIELDS]))
    if data["url"].rstrip("/").lower() != url.rstrip("/").lower():
        raise WorkflowError("GitHub returned a different pull request")
    return repository, number, data


def completion_event(card):
    return next((event for event in reversed(card["events"]) if event["kind"] == "completed"), None)


def evidence_directory(manifest, card):
    return hermes_home() / "kanban-workflow" / "cards" / manifest["board"] / card / "evidence"


def latest_review(card, *, require_done=True):
    if require_done and card["task"]["status"] != "done":
        raise WorkflowError("The card must be Done after independent review")
    completion = completion_event(card)
    if not completion or completion.get("run_id") is None:
        raise WorkflowError("The card has no recorded reviewer completion")
    reopened = last_event(card, "review_reopened").get("payload") or {}
    if reopened.get("review_run_id") == completion["run_id"]:
        raise WorkflowError("The PR was returned for rework and needs a fresh independent reviewer completion")
    run = next((run for run in card["runs"] if run["id"] == completion["run_id"]), {})
    handoff = implementation_handoff(card)
    claim = next((event for event in card.get("events", []) if event["kind"] == "claimed"
                  and event.get("run_id") == run.get("id")), None)
    requested = (last_event(card, "review_requested").get("payload") or {}).get("reviewer")
    if (run.get("outcome") != "completed" or not run.get("profile") or not handoff.get("profile")
            or run["id"] <= handoff["id"] or run["profile"] == handoff["profile"]
            or (claim and (claim.get("payload") or {}).get("source_status") != "review")
            or (not claim and requested and run["profile"] != requested)):
        raise WorkflowError("The latest completion did not come from an independent reviewer")
    metadata = run.get("metadata") or {}
    approved = metadata.get("approved_prs")
    if not approved or not isinstance(approved, dict):
        raise WorkflowError("Reviewer completion metadata must contain approved_prs with full head SHAs")
    normalized = {}
    for url, sha in approved.items():
        if not PR_PATTERN.fullmatch(url) or not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise WorkflowError("The reviewer recorded an invalid PR identity or head SHA")
        key = url.rstrip("/").lower()
        if key in normalized:
            raise WorkflowError("Reviewer completion recorded duplicate PR identities")
        normalized[key] = (url, sha)
    references = card["task"].get("body") or ""
    if re.search(r"^\s*#{1,6}\s+Worker links\s*$", references, re.I | re.M):
        linked = set(card_links(references)["pull_requests"])
    else:
        linked = {url for url in normalized if add_references(references, [url]) == references}
    if set(normalized) - linked:
        raise WorkflowError("The card References section does not link all reviewed pull requests")
    return normalized


def handoff_pr_url(item):
    return item.get("pr_url") or item.get("url")


def delivery_handoff(card, routing):
    """Resolve legacy routing-only review requests without changing board history."""
    route = last_event(card, "review_requested")
    if route and route.get("run_id") is None:
        raise WorkflowError("The latest review request has no run ID to establish delivery provenance")
    if not routing or routing.get("metadata") not in (None, {}):
        return routing
    task = card["task"]
    if (task["status"] not in {"done", "archived"} or task.get("claim_lock")
            or task.get("current_run_id") is not None or task.get("worker_pid") is not None):
        raise WorkflowError("Recovering a routing-only handoff requires a settled Done or Archived card")

    events = card["events"]
    claims = {}
    for event in events:
        if event["kind"] == "claimed":
            claims.setdefault(event["run_id"], []).append(event)
    requests = [event for event in events if event["kind"] == "review_requested"]
    profiles = route.get("payload") or {}
    implementer, reviewer = profiles.get("implementer"), profiles.get("reviewer")
    if not implementer or not reviewer or implementer == reviewer or route.get("run_id") != routing["id"]:
        raise WorkflowError("The routing-only request has no independent review provenance")

    def recorded_request(run):
        matches = [event for event in requests if event.get("run_id") == run["id"]]
        if len(matches) != 1 or run.get("profile") != implementer or run.get("ended_at") is None:
            raise WorkflowError("The review handoff has ambiguous or incomplete run provenance")
        payload = matches[0].get("payload") or {}
        if (payload.get("implementer"), payload.get("reviewer")) != (implementer, reviewer):
            raise WorkflowError("The review handoff changed its recorded implementer or reviewer")
        return matches[0]

    runs = sorted(card["runs"], key=lambda run: run["id"], reverse=True)
    if runs[0]["id"] != completion_event(card)["run_id"] or runs[0].get("profile") != reviewer:
        raise WorkflowError("The recorded reviewer completion is no longer the latest run")
    retries = []
    for run in runs[1:]:
        run_claims = claims.get(run["id"], [])
        if run.get("outcome") not in {"review", "review_requested"}:
            if (run.get("profile") != reviewer or len(run_claims) != 1
                    or (run_claims[0].get("payload") or {}).get("source_status") != "review"):
                raise WorkflowError("A later run may have superseded the delivery handoff")
            continue
        if run["id"] > routing["id"]:
            raise WorkflowError("A later run may have superseded the delivery handoff")
        request = recorded_request(run)
        if run.get("metadata") not in (None, {}):
            request_index = events.index(request)
            # Native implementation claims omit source_status. Review claims explicitly record it.
            if (len(run_claims) != 1 or run_claims[0] not in events[:request_index]
                    or (run_claims[0].get("payload") or {}).get("source_status") not in {None, "ready"}):
                raise WorkflowError("The recovered delivery handoff has no unique implementation claim")
            later = events[request_index + 1:]
            later_requests = [event for event in later if event["kind"] == "review_requested"]
            if later_requests != retries[::-1] or any(event["kind"] == "changes_requested" for event in later):
                raise WorkflowError("A later review transition may have superseded the delivery handoff")
            return run
        if run_claims or run.get("started_at") != run["ended_at"]:
            raise WorkflowError("The metadata-less request is not a routing-only run")
        retries.append(request)
    raise WorkflowError("No verified delivery handoff precedes the routing-only request")


def recovered_prs(metadata):
    pulls = metadata.get("pull_requests", [])
    if not isinstance(pulls, list):
        raise WorkflowError("The recovered handoff has invalid PR metadata")
    candidates = {}
    for item in pulls or [metadata]:
        if not isinstance(item, dict):
            raise WorkflowError("The recovered handoff has invalid PR metadata")
        url = handoff_pr_url(item)
        head, base = item.get("head_sha"), item.get("base_branch")
        if (not isinstance(url, str) or not PR_PATTERN.fullmatch(url)
                or not isinstance(head, str) or not SHA.fullmatch(head)
                or not isinstance(base, str) or not base.strip()):
            raise WorkflowError("The recovered handoff lacks a complete PR identity, head or base")
        key = url.rstrip("/").lower()
        if key in candidates:
            raise WorkflowError("The recovered handoff has duplicate PR identities")
        candidates[key] = (head, base)
    url = metadata.get("pr_url")
    if url and (not isinstance(url, str) or candidates.get(url.rstrip("/").lower()) != (
        metadata.get("head_sha"), metadata.get("base_branch")
    )):
        raise WorkflowError("The recovered handoff has conflicting PR metadata")
    return candidates


def verify_live_handoff_prs(candidates, inputs, description, *, open_base_commits):
    if {key: head for key, (head, _) in candidates.items()} != {key: head for key, (_, head) in inputs.items()}:
        raise WorkflowError(f"The {description} differs from the exact reviewer-approved PR set or head")
    for key, (url, head) in inputs.items():
        repository, _, pr = pull_request(url)
        if (pr["state"] not in {"OPEN", "MERGED"} or pr["headRefOid"] != head
                or pr["baseRefName"] != candidates[key][1]):
            raise WorkflowError(f"{url} differs from the {description}'s head or base")
        if pr["state"] == "OPEN" and key in open_base_commits:
            reviewed_base = open_base_commits[key]
            live_base = branch_tip(repository, pr["baseRefName"])
            if live_base != reviewed_base:
                raise WorkflowError(f"{url} targets {pr['baseRefName']} at {live_base}, "
                                    f"but the review verified {reviewed_base}. Request fresh independent review.")


def all_reviewed_prs(card, *, allow_stacked=False, require_done=True, check_open_base=True, require_merge_verdict=False):
    inputs = latest_review(card, require_done=require_done)
    routing = implementation_handoff(card)
    handoff = delivery_handoff(card, routing)
    if not handoff:
        raise WorkflowError("The developer handoff for this review is unavailable")
    metadata = handoff.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise WorkflowError("The developer handoff has invalid metadata")
    managed = "handoff_evidence" in metadata
    delivery_pins = recovered_prs(metadata) if managed or handoff is not routing else None
    reviewed_bases = {}
    if require_merge_verdict and not managed:
        raise WorkflowError("Managed merge requires a verified Reviewer approve_to_merge verdict")
    if managed:
        review_run = completion_event(card)["run_id"]
        run = next(run for run in card["runs"] if run["id"] == review_run)
        evidence = (run.get("metadata") or {}).get("review_evidence") or {}
        verdict = evidence.get("verdict")
        if require_merge_verdict and verdict != APPROVE_TO_MERGE:
            if verdict == APPROVE_TO_HUMAN_REVIEW:
                raise WorkflowError("The Reviewer approved for human review. Managed merge requires approve_to_merge")
            raise WorkflowError("Managed merge requires a verified Reviewer approve_to_merge verdict")
        pins = {item["source"]: item["candidate"] for item in evidence.get("references", [])
                if item.get("candidate") and item.get("sha256") and item.get("url")}
        if (verdict not in (*REVIEW_APPROVALS, "approved") or set(pins) != set(inputs)
                or {url: (pin.get("head"), pin.get("base")) for url, pin in pins.items()} != delivery_pins):
            raise WorkflowError("The managed approval lacks a verified review report for the delivered head and base")
        reviewed_bases = {url: pin.get("base_sha") for url, pin in pins.items()}
        if any(not isinstance(sha, str) or not SHA.fullmatch(sha) for sha in reviewed_bases.values()):
            raise WorkflowError("The managed approval lacks a verified base commit")
    stack_evidence = [metadata, *metadata.get("components", []), *metadata.get("pull_requests", [])]
    if not allow_stacked and any(
        item.get("stack_parent") and not item.get("stack_retargeted") for item in stack_evidence
    ):
        raise WorkflowError("The dependent PR requires a new developer handoff and review against its final branch")
    expected = {url.rstrip("/").lower() for item in metadata.get("pull_requests", []) if (url := handoff_pr_url(item))}
    if metadata.get("pr_url"):
        expected.add(metadata["pr_url"].rstrip("/").lower())
    if expected != set(inputs):
        raise WorkflowError("The reviewer did not record every pull request in the developer handoff")
    for item in [metadata, *metadata.get("pull_requests", [])]:
        url = handoff_pr_url(item)
        reviewed = inputs.get(url.rstrip("/").lower()) if url else None
        if reviewed and item.get("head_sha") and reviewed[1] != item["head_sha"]:
            raise WorkflowError("The developer handoff and independent reviewer recorded different PR heads")
    if delivery_pins is not None:
        verify_live_handoff_prs(
            delivery_pins, inputs, "verified review report" if managed else "recovered delivery handoff",
            open_base_commits=reviewed_bases if check_open_base else {},
        )
    return inputs


def automation_approval(review):
    lines = (review.get("body") or "").strip().splitlines()
    return bool(lines and AUTOMATION_SIGNATURE.fullmatch(lines[-1].strip().strip("*_`").strip()))


def require_approved_base(manifest, repository, pr):
    entry = repo_policy(manifest, repository)
    if pr["baseRefName"] not in {entry.get("base_branch"), entry.get("final_branch")}:
        raise WorkflowError("The live pull request targets an unapproved project base")


def latest_operator_review(reviews, operator):
    if not operator:
        return {}
    decisive = [review for review in reviews
                if (review.get("user") or {}).get("type") == "User"
                and (review["user"].get("login") or "").casefold() == operator.casefold()
                and review.get("state") in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}
                and not (review["state"] == "APPROVED" and automation_approval(review))
                and review.get("submitted_at")]
    return max(decisive, key=lambda review: (review["submitted_at"], review["id"]), default={})


def exact_approval(reviews, operator, head):
    latest = latest_operator_review(reviews, operator)
    return latest.get("state") == "APPROVED" and latest.get("commit_id") == head


def require_head_checks(repository, pr, entry):
    checks = pr["statusCheckRollup"]
    if not checks:
        if entry.get("required_checks") == []:
            return
        raise WorkflowError(f"{pr['url']} has no verified live head check results")
    if any((check.get("conclusion") or check.get("state")) not in {"SUCCESS", "NEUTRAL", "SKIPPED"}
           for check in checks):
        raise WorkflowError(f"{pr['url']} has incomplete or unsuccessful head checks")
    required = set(entry.get("required_checks", []))
    if not required:
        return
    endpoint = f"repos/{repository}/commits/{pr['headRefOid']}"
    runs = gh_api(endpoint + "/check-runs?filter=latest&per_page=100", paginate=True, key="check_runs")
    combined = gh_api(endpoint + "/status")
    statuses = combined["statuses"] if combined.get("sha") == pr["headRefOid"] else []
    successful = {check["name"] for check in runs
                  if check["head_sha"] == pr["headRefOid"] and check["conclusion"] == "success"}
    successful.update(check["context"] for check in statuses if check["state"] == "success")
    outstanding = required - successful
    if outstanding:
        raise WorkflowError("Required checks absent or unsuccessful on the exact PR head: "
                            + ", ".join(sorted(outstanding)))


def confirmed_merge_revision(repository, pr):
    merge_sha = (pr.get("mergeCommit") or {}).get("oid")
    if pr["state"] != "MERGED" or not pr.get("mergedAt") or not merge_sha or not SHA.fullmatch(merge_sha):
        raise WorkflowError(f"{pr['url']} has no verified merge commit")
    branch = pr["baseRefName"]
    comparison = gh_api(f"repos/{repository}/compare/{merge_sha}...{quote(branch, safe='')}")
    if comparison.get("status") not in {"ahead", "identical"}:
        raise WorkflowError(f"The merge commit for {pr['url']} is absent from {branch}")
    return merge_sha


def read_integration_report(evidence, integration):
    ref = evidence["reference"]
    url = integration["url"]
    if ref["source"] != url or evidence["prior"] != integration["prior"]:
        raise WorkflowError("The Reviewer report belongs to a different release integration")
    current = verify_integration_report(evidence["report"], evidence["verdict"], integration, ref["candidate"], None,
                                        review_verdict=evidence.get("review_verdict"))
    if current != evidence:
        raise WorkflowError("The published release integration report changed. Request fresh review.")
    return ref


def release_integration(card, url):
    integration = integration_context(card)
    if not integration or integration["url"] != url:
        return None
    review_id = completion_event(card)["run_id"]
    metadata = next(run for run in card["runs"] if run["id"] == review_id)["metadata"]
    review = metadata.get("review_evidence") or {}
    candidate = next((ref.get("candidate") for ref in review.get("references", []) if ref["source"] == url), None)
    if not candidate:
        raise WorkflowError("Release integration needs exact-candidate independent acceptance")
    fresh_after = integration.get("fresh_after")
    resolved = last_event(card, INTEGRATION_RESOLVED)
    if (resolved and resolved["payload"]["integration"] == integration and review_id > resolved["run_id"]):
        reported_at = resolved["payload"]["reported_at"]
        return {"candidate": candidate, "branch": integration["branch"], "approval": None,
                "fresh_after": max(fresh_after, reported_at) if fresh_after else reported_at}
    evidence = metadata.get("integration_evidence") or {}
    if (evidence.get("verdict") != "integration_mechanical" or not integration["prior"].get("base_sha")
            or evidence.get("review_verdict", "approved") != review.get("verdict")
            or evidence.get("reference", {}).get("candidate") != candidate):
        raise WorkflowError("Release integration needs a mechanical comparison or a resolved hold and fresh review")
    read_integration_report(evidence, integration)
    return {"candidate": candidate, "branch": integration["branch"], "approval": integration["approval"],
            "fresh_after": fresh_after}


def after_approval_cutoff(decision, fresh_after):
    return not fresh_after or decision.get("submitted_at", "") > fresh_after


def require_integration_base(repository, candidate):
    base, head = candidate["base_sha"], candidate["head"]
    if branch_tip(repository, candidate["base"]) != base:
        raise WorkflowError("The release integration base changed. Request fresh independent review.")
    comparison = gh_api(f"repos/{repository}/compare/{base}...{head}?per_page=1")
    if comparison.get("status") not in {"ahead", "identical"}:
        raise WorkflowError("The candidate must integrate the reviewed release base before landing")


def require_protected_integration_base(repository, branch):
    # The merge API pins the head only. Strict status checks stop GitHub from
    # merging it against new base changes that are outside that head's history.
    owner, name = repository.split("/")
    query = """query($owner: String!, $name: String!, $ref: String!) {
      repository(owner: $owner, name: $name) {
        ref(qualifiedName: $ref) { branchProtectionRule {
          isAdminEnforced allowsForcePushes allowsDeletions
          requiresStatusChecks requiresStrictStatusChecks requiredStatusCheckContexts
        } }
      }
    }"""
    data = json.loads(command(["gh", "api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}",
                               "-f", f"name={name}", "-f", f"ref=refs/heads/{branch}"]))
    rule = ((data.get("data") or {}).get("repository") or {}).get("ref") or {}
    rule = rule.get("branchProtectionRule") or {}
    if (rule.get("isAdminEnforced") and not rule.get("allowsForcePushes") and not rule.get("allowsDeletions")
            and rule.get("requiresStatusChecks") and rule.get("requiresStrictStatusChecks")
            and rule.get("requiredStatusCheckContexts")):
        return
    rules = gh_api(f"repos/{repository}/rules/branches/{quote(branch, safe='')}", paginate=True)
    by_ruleset = {}
    for item in rules:
        by_ruleset.setdefault(item["ruleset_id"], {})[item["type"]] = item.get("parameters") or {}
    for ruleset, types in by_ruleset.items():
        checks = types.get("required_status_checks", {})
        if (checks.get("strict_required_status_checks_policy") and checks.get("required_status_checks")
                and {"non_fast_forward", "deletion"} <= types.keys()):
            details = gh_api(f"repos/{repository}/rulesets/{ruleset}?includes_parents=true")
            if details.get("enforcement") == "active" and details.get("bypass_actors") == []:
                return
    raise WorkflowError("GitHub must enforce up-to-date required checks and a non-rewritable release branch "
                        "for managed integration landing")


def inspect_release(manifest, target, head, *, merged, integration=None):
    repository, number, pr = pull_request(target)
    entry = repo_policy(manifest, repository)
    branch = entry.get("final_branch")
    operator = manifest.get("operator")
    approvers = {user.casefold() for user in entry.get("approvers", [])}
    if not operator or (not merged and (not branch or operator.casefold() not in approvers)):
        raise WorkflowError(f"No final-branch merge authority for the project operator is configured for {repository}")
    if not branch:
        branch = entry.get("base_branch") or gh_api(f"repos/{repository}")["default_branch"]
    if pr["baseRefName"] != branch or pr["headRefOid"] != head:
        raise WorkflowError(f"{target} does not match the reviewed head and intended final branch")
    if pr["isDraft"] or pr["state"] != ("MERGED" if merged else "OPEN"):
        raise WorkflowError(f"{target} is not {'merged' if merged else 'open and ready for review'}")
    if (pr.get("author") or {}).get("login", "").casefold() == operator.casefold():
        raise WorkflowError("The operator cannot independently approve their own pull request")
    reviews = gh_api(f"repos/{repository}/pulls/{number}/reviews", paginate=True)
    if integration:
        if pr["headRefName"] != integration["branch"]:
            raise WorkflowError("The PR source branch differs from the verified release integration")
        if not merged and pr.get("autoMergeRequest"):
            raise WorkflowError("GitHub auto-merge is active on the release integration")
        decision = latest_operator_review(reviews, operator)
        original = integration["approval"]
        exact = decision.get("state") == "APPROVED" and decision.get("commit_id") == head
        carry = (original and decision.get("id") == original["id"]
                 and pinned_review_state(reviews, original) == "APPROVED")
        if not (after_approval_cutoff(decision, integration["fresh_after"]) and (exact or carry)):
            if original and pinned_review_state(reviews, original) == "DISMISSED":
                raise WorkflowError("GitHub shows the original release approval as dismissed. "
                                    "A fresh operator approval is required.")
            raise WorkflowError("A fresh formal operator approval of the integrated candidate is required.")
        if not merged and pr["reviewDecision"] in {"REVIEW_REQUIRED", "CHANGES_REQUESTED"}:
            raise WorkflowError("GitHub requires review before the integrated candidate can land")
    elif not exact_approval(reviews, operator, head):
        raise WorkflowError(f"{target} lacks a current formal approval from {operator} for {head}")
    if merged:
        confirmed_merge_revision(repository, pr)
    else:
        if pr["mergeable"] != "MERGEABLE" or pr["mergeStateStatus"] != "CLEAN":
            raise WorkflowError(f"{target} is not a clean, mergeable pull request")
        require_head_checks(repository, pr, entry)
    return repository, number, pr


def notify_planning_profile(merges):
    if not merges:
        return []
    from proxy_cron import effective_jobs
    from workprompts import edit_memory, prompt_commit, read_memory

    project = workprompt_repository()
    if project is None:
        raise WorkflowError("No project workflow repository is registered for the planning merge handoff")
    jobs = effective_jobs(workflow_code(), project)
    plan = jobs.get("strategic", {}).get("elements", {}).get("plan")
    if plan is None:
        raise WorkflowError("Configure jobs.strategic.elements.plan.profile in cron.yaml to receive merge handoffs")
    recipient = plan["profile"]
    revision = prompt_commit(project)
    existing = read_memory(project, recipient, revision)["facts"]
    facts, notified = {}, []
    for repository, number, url, sha in merges:
        identity = hashlib.sha256(f"{repository}#{number}@{sha}".encode()).hexdigest()
        name = f"merged-pr-{identity}"
        if name not in existing and name not in facts:
            facts[name] = f"Pending integration of {repository}#{number} at merged revision `{sha}`.\n\nSource: {url}\n"
            notified.append(url)
    # An empty edit also retries synchronization after a previous local commit.
    edit_memory(project, recipient, expected_commit=revision, facts=facts, escalations={})
    return notified


def notify_merges(args):
    manifest = policy()
    notified, failures = [], []
    with lock(hermes_home() / "kanban-workflow" / "release.lock"):
        card = show(args.card)
        targets = all_reviewed_prs(card, require_done=card["task"]["status"] != "archived", check_open_base=False)
        for url, head in targets.values():
            try:
                repository, number, pr = pull_request(url)
                if pr["state"] != "MERGED":
                    continue
                entry = repo_policy(manifest, repository)
                branch = entry.get("final_branch") or entry.get("base_branch") or gh_api(
                    f"repos/{repository}")["default_branch"]
                if pr["baseRefName"] != branch or pr["headRefOid"] != head:
                    raise WorkflowError(f"{url} does not match the reviewed head and intended final branch")
                sha = confirmed_merge_revision(repository, pr)
                notified.extend(notify_planning_profile([(repository, number, pr["url"], sha)]))
            except (WorkflowError, ValueError, OSError, KeyError) as error:
                failures.append(f"{url}: {error}")
    if failures:
        return {"status": "blocked", "notified": notified, "reason": "\n".join(failures)}
    return {"status": "checked", "notified": notified}


def merge(args):
    manifest = policy()
    with lock(hermes_home() / "kanban-workflow" / "release.lock"):
        card = show(args.card)
        if pending_rework(card):
            raise WorkflowError("Retry the pending PR rework before release")
        targets = all_reviewed_prs(card, require_merge_verdict=True)
        target = targets.get(args.url.rstrip("/").lower())
        if target is None:
            raise WorkflowError("The latest reviewer completion did not accept this PR")
        url, head = target
        integration = release_integration(card, url)
        extra = {"integration": integration} if integration else {}
        repository, number, pr = inspect_release(manifest, url, head, merged=False, **extra)
        if integration:
            require_protected_integration_base(repository, pr["baseRefName"])
            require_integration_base(repository, integration["candidate"])
        latest = show(args.card)
        if (pending_rework(latest) or completion_event(latest) != completion_event(card)
                or all_reviewed_prs(latest, require_merge_verdict=True) != targets):
            raise WorkflowError("The latest review changed during merge verification")
        if integration:
            inspect_release(manifest, url, head, merged=False, **extra)
            if branch_tip(repository, pr["baseRefName"]) != integration["candidate"]["base_sha"]:
                raise WorkflowError("The release integration base changed before merge")
            merge_pr(repository, number, args.method, head, direct=True)
        else:
            merge_pr(repository, number, args.method, head)
        _, _, pr = inspect_release(manifest, url, head, merged=True, **extra)
        return {"status": "merged", "url": url, "merge_sha": pr["mergeCommit"]["oid"]}


def archive(args):
    manifest = policy()
    with lock(hermes_home() / "kanban-workflow" / "release.lock"):
        card = show(args.card)
        if card["task"]["status"] == "archived":
            return card["task"]
        targets = all_reviewed_prs(card)
        merges = []
        for url, head in targets.values():
            integration = release_integration(card, url)
            extra = {"integration": integration} if integration else {}
            repository, number, pr = inspect_release(manifest, url, head, merged=True, **extra)
            merges.append((repository, number, pr["url"], pr["mergeCommit"]["oid"]))
        latest = show(args.card)
        if all_reviewed_prs(latest) != targets or completion_event(latest) != completion_event(card):
            raise WorkflowError("The latest review changed while checking the archive")
        notify_planning_profile(merges)
        metadata = delivery_handoff(latest, implementation_handoff(latest)).get("metadata") or {}
        receipts = metadata.get("artifact_receipts", [])
        developer_artifacts = [*metadata.get("artifacts", []), *metadata.get("artifact_attachment_ids", [])]
        if developer_artifacts:
            receipts = [*receipts, *referenced_attachments(kanban, hermes_home(), args.card,
                                                           developer_artifacts)]
        review_id = completion_event(latest)["run_id"]
        review_run = next(run for run in latest["runs"] if run["id"] == review_id)
        reviewer_metadata = review_run.get("metadata") or {}
        reviewers_artifacts = [*reviewer_metadata.get("artifacts", []),
                               *reviewer_metadata.get("artifact_attachment_ids", [])]
        if reviewers_artifacts:
            receipts = [*receipts, *referenced_attachments(kanban, hermes_home(), args.card, reviewers_artifacts)]
        db_path = references_db(SimpleNamespace(board=manifest["board"], card=args.card))
        archive_done(db_path, hermes_home(), args.card, latest["task"]["body"], review_run,
                     receipts, evidence_directory(manifest, args.card))
        archived = show(args.card)["task"]
        if archived["status"] != "archived":
            raise WorkflowError("Archive was not confirmed by the board")
        return archived


def pending_rework(card):
    pending = last_event(card, REWORK_PENDING).get("payload") or {}
    reopened = last_event(card, "review_reopened").get("payload") or {}
    review_run = (completion_event(card) or {}).get("run_id")
    if pending.get("review_run_id") == review_run and reopened.get("review_run_id") != review_run:
        return pending
    return {}


def rework_approval(card, url, head, reviews, operator):
    # Prefer the release decision for the accepted head. GitHub may still show an
    # earlier decision after a new head was accepted. Require independent acceptance
    # in this card's history before treating an older approval as a release decision.
    if not operator:
        return None
    decision = latest_operator_review([review for review in reviews if review.get("commit_id") == head], operator)
    if not decision:
        earlier_heads = set()
        completion = completion_event(card)
        for index, event in enumerate(card["events"]):
            if event["kind"] != "completed" or event is completion:
                continue
            try:
                accepted = latest_review({**card, "events": card["events"][:index + 1]})
            except WorkflowError:
                continue
            if url in accepted:
                earlier_heads.add(accepted[url][1])
        decision = latest_operator_review([review for review in reviews if review.get("commit_id") in earlier_heads],
                                          operator)
    if decision.get("state") in {"APPROVED", "DISMISSED"}:
        return {"id": decision["id"], "head": decision["commit_id"], "operator": operator}
    return None


def pinned_review_state(reviews, approval):
    if approval is None:
        return None
    review = next((review for review in reviews if review["id"] == approval["id"]), {})
    decision = latest_operator_review([review], approval["operator"])
    if decision.get("state") not in {"APPROVED", "DISMISSED"} or decision["commit_id"] != approval["head"]:
        raise WorkflowError(f"GitHub did not confirm the identity or state of review {approval['id']}")
    return decision["state"]


def record_rework(database, card_id, card, kind, payload, *, actor, message=None):
    with board_write(database) as db:
        task = db.execute("SELECT status, body, title, claim_lock, current_run_id, worker_pid FROM tasks WHERE id = ?",
                          (card_id,)).fetchone()
        completion = db.execute(
            "SELECT run_id FROM task_events WHERE task_id = ? AND kind = 'completed' ORDER BY id DESC LIMIT 1",
            (card_id,),
        ).fetchone()
        if (not task or tuple(task) != ("done", card["task"]["body"], card["task"]["title"], None, None, None)
                or not completion or completion["run_id"] != completion_event(card)["run_id"]):
            raise WorkflowError("The card or its independent review changed during PR rework")
        if last_event(card, kind).get("payload") != payload:
            board_event(db, card_id, kind, payload)
            if message:
                board_comment(db, card_id, actor, message)


def reviewed_candidate(card, url, head):
    run_id = completion_event(card)["run_id"]
    metadata = next(run for run in card["runs"] if run["id"] == run_id).get("metadata") or {}
    return next((ref for ref in (metadata.get("review_evidence") or {}).get("references", [])
                 if ref["source"] == url and (ref.get("candidate") or {}).get("head") == head), {})


def prepare_rework(args, *, require_conflict=False, integrate=False):
    manifest = policy()
    card = show(args.card)
    task = card["task"]
    if task.get("workspace_kind") not in (None, "scratch"):
        raise WorkflowError("The historical card needs a scratch workspace before it can return to managed rework")
    if (task["title"].startswith(MARKER) or task.get("claim_lock") or task.get("current_run_id")
            or task.get("worker_pid")):
        raise WorkflowError("Resolve the card hold or wait for its current claim before returning it to rework")
    targets = all_reviewed_prs(card, check_open_base=False)
    key = args.url.rstrip("/").lower()
    target = targets.get(key)
    if target is None:
        raise WorkflowError("The rework PR must be part of the current Done review")
    url, head = target
    if args.head is not None and args.head != head:
        raise WorkflowError(f"The requested head {args.head} differs from the current independent acceptance at {head}")
    match = PR_PATTERN.fullmatch(url)
    repository, number = match[1].lower(), match[2]
    label = f"{repository}#{number}"
    endpoint = f"repos/{repository}/pulls/{number}/reviews"
    database = references_db(SimpleNamespace(board=manifest["board"], card=args.card))
    review_run = completion_event(card)["run_id"]
    pin = pending_rework(card)
    if pin and (pin["pr"], pin["head"]) != (label, head):
        raise WorkflowError(f"Retry the pending rework for {pin['pr']} at {pin['head']} on this card first")

    def read_live():
        _, _, pr = pull_request(url)
        require_approved_base(manifest, repository, pr)
        if pr["state"] != "OPEN" or pr["headRefOid"] != head:
            raise WorkflowError(f"GitHub shows {label} as {pr['state']} at {pr['headRefOid']}. "
                                f"Rework requires an open PR at the independently accepted head {head}")
        if pin and (pr["baseRefName"], pr["headRefName"]) != (pin["base"], pin["branch"]):
            raise WorkflowError(f"The base or source branch of {label} changed during rework")
        return pr

    step = "verify the accepted PR"
    try:
        pr = read_live()
        if require_conflict and not pin and pr["mergeable"] != "CONFLICTING":
            raise WorkflowError("GitHub must confirm a merge conflict on the accepted PR")
        integration_mode = integrate or (require_conflict and
                                          pr["baseRefName"] == repo_policy(manifest, repository).get("final_branch"))
        if integration_mode and pr["baseRefName"] != repo_policy(manifest, repository).get("final_branch"):
            raise WorkflowError("Release integration requires the approved final branch")
        if pin and bool(pin.get("integration")) != integration_mode:
            raise WorkflowError("Retry the original managed rework or release integration action")
        if not pin:
            pin = {"pr": label, "head": head, "base": pr["baseRefName"], "branch": pr["headRefName"],
                   "review_run_id": review_run}
            if integration_mode:
                ref = reviewed_candidate(card, key, head)
                prior = {"head": head, "base_sha": ref.get("candidate", {}).get("base_sha"),
                         "report": ref.get("url")}
                if pr["mergeable"] != "CONFLICTING" and branch_tip(repository, pin["base"]) == prior["base_sha"]:
                    raise WorkflowError("The verified release base has not advanced and GitHub reports no conflict")
                operator = manifest.get("operator")
                reviews = gh_api(endpoint, paginate=True)
                decision = latest_operator_review(reviews, operator)
                existing = release_integration(card, key) or {}
                fresh_after = existing.get("fresh_after")
                previous_approval = existing.get("approval")
                approval = None
                if decision.get("state") in {"APPROVED", "DISMISSED"} and after_approval_cutoff(decision, fresh_after):
                    if decision["commit_id"] == head:
                        approval = {"id": decision["id"], "head": head, "operator": operator}
                    elif previous_approval and decision["id"] == previous_approval["id"]:
                        approval = previous_approval
                pin["integration"] = {"url": key, "base": pin["base"], "branch": pin["branch"],
                                      "prior": prior, "approval": approval, "fresh_after": fresh_after,
                                      "review_run_id": review_run}
            record_rework(database, args.card, card, REWORK_PENDING, pin, actor=args.actor)
        if integration_mode:
            step = "convert the integration PR to draft"
            if pr["isDraft"] is not True:
                with app_github(repository, required_permissions=("pull_requests",)) as env:
                    if read_live()["isDraft"] is not True:
                        command(["gh", "pr", "ready", number, "--repo", repository, "--undo"],
                                cwd=env["GH_CONFIG_DIR"], env=env)
            pr = read_live()
            if pr["isDraft"] is not True or pr.get("autoMergeRequest"):
                raise WorkflowError("GitHub has not confirmed the integration draft with auto-merge inactive")
            return rework_receipt(args, card, database, pin, pr, f"Integrate the final branch into {label} at {head}.")
        step = "read the operator's release review"
        operator = manifest.get("operator")
        reviews = gh_api(endpoint, paginate=True)
        if "approval" not in pin:
            pin["approval"] = rework_approval(card, key, head, reviews, operator)
            record_rework(database, args.card, card, REWORK_PENDING, pin, actor=args.actor)
        approval = pin["approval"]
        state = pinned_review_state(reviews, approval)
        if state == "APPROVED" or pr["isDraft"] is not True:
            step = "authorize the GitHub App to prepare the PR"
            with app_github(repository, required_permissions=("pull_requests",)) as env:
                if state == "APPROVED":
                    step = f"dismiss release review {approval['id']}"
                    pr = read_live()
                    message = (f"Release approval for {approval['head']} superseded by rework of {label} "
                               f"at {head} on Kanban card {args.card} (independent review run {review_run}).")
                    command(["gh", "api", "--hostname", "github.com", "--method", "PUT",
                             f"{endpoint}/{approval['id']}/dismissals", "-f", "event=DISMISS",
                             "-f", f"message={message}"], cwd=env["GH_CONFIG_DIR"], env=env)
                if pr["isDraft"] is not True:
                    step = "convert the PR to draft"
                    if read_live()["isDraft"] is not True:
                        command(["gh", "pr", "ready", number, "--repo", repository, "--undo"],
                                cwd=env["GH_CONFIG_DIR"], env=env)
        step = "verify the dismissal and draft state"
        reviews = gh_api(endpoint, paginate=True)
        if pinned_review_state(reviews, approval) == "APPROVED":
            raise WorkflowError(f"GitHub still shows release review {approval['id']} as approved")
        if exact_approval(reviews, operator, head):
            raise WorkflowError("GitHub shows a new operator approval on the accepted head. Resolve it before retrying")
        pr = read_live()
        if pr["isDraft"] is not True:
            raise WorkflowError("GitHub has not confirmed the draft state")
        if pr["reviewDecision"] == "APPROVED" and not any(review["state"] == "APPROVED" for review in reviews):
            raise WorkflowError("GitHub still reports an Approved review decision without a remaining approval")
    except (WorkflowError, ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
        diagnostic = f"Rework for {label} is waiting. Could not {step}. {error}. Retry the managed rework action."
        record_rework(database, args.card, card, "pr_rework_blocked",
                      {"pr": label, "review_run_id": review_run, "status": "retry_needed"},
                      actor=args.actor, message="PR rework is pending. Inspect the managed rework result before retrying.")
        raise WorkflowError(diagnostic) from error

    return rework_receipt(args, card, database, pin, pr,
                          f"Return {label} at {head} to its recorded implementer for fresh review.")


def rework_receipt(args, card, database, pin, pr, reason):
    return {"status": "rework_prepared", "card": args.card, "review_run_id": pin["review_run_id"],
            "implementer": implementation_handoff(card)["profile"], "database": str(database),
            "body": card["task"]["body"], "pin": pin, "reason": reason, "review_decision": pr["reviewDecision"]}


def resolve_integration(args):
    with lock(hermes_home() / "kanban-workflow" / "release.lock"):
        manifest = policy()
        card = show(args.card)
        task = card["task"]
        integration = integration_context(card)
        report = last_event(card, "review_evidence_verified")
        reviewer = max(card["runs"], key=lambda run: run["id"], default={})
        claimed_review = any(event["kind"] == "claimed" and event.get("run_id") == reviewer.get("id")
                             and (event.get("payload") or {}).get("source_status") == "review"
                             for event in card["events"])
        if (not claimed_review or not integration or integration["url"] != args.url.rstrip("/").lower()
                or task["title"].startswith(MARKER) or task["status"] != "blocked" or task.get("current_run_id")
                or task.get("claim_lock") or task.get("worker_pid") or reviewer.get("outcome") != "blocked"
                or reviewer.get("id") != report.get("run_id") or reviewer.get("profile") != task.get("assignee")
                or reviewer.get("profile") == implementation_handoff(card).get("profile")):
            raise WorkflowError("A settled independent Reviewer integration hold is required")
        evidence = report["payload"]
        verdict = evidence.get("verdict")
        if verdict not in INTEGRATION_HOLD:
            raise WorkflowError("The Reviewer did not record a material or inconclusive integration")
        ref = read_integration_report(evidence, integration)
        candidate = ref["candidate"]
        url = integration["url"]
        repository, number, _ = pull_request(url)
        endpoint = f"repos/{repository}/pulls/{number}/reviews"

        def verify_live():
            current = show(args.card)
            if (current["task"] != task or last_event(current, "review_evidence_verified") != report
                    or max(current["runs"], key=lambda run: run["id"], default={}) != reviewer):
                raise WorkflowError("The card or independent Reviewer hold changed during approval disposition")
            _, _, pr = pull_request(url)
            if (pr["state"] != "OPEN" or pr["isDraft"] is not True
                    or pr["headRefOid"] != candidate["head"] or pr["headRefName"] != integration["branch"]
                    or pr["baseRefName"] != candidate["base"] or candidate["base"] != integration["base"]
                    or candidate["base"] != repo_policy(manifest, repository).get("final_branch")
                    or branch_tip(repository, candidate["base"]) != candidate["base_sha"]):
                raise WorkflowError("The integrated draft head, branch or base changed. Request fresh comparison.")

        verify_live()
        prior = last_event(card, INTEGRATION_RESOLVED)
        if prior.get("run_id") == report["run_id"]:
            return {"status": "resolved", "disposition": prior["payload"]["disposition"]}
        disposition = "retained_pending_fresh_review"
        approval = integration["approval"]
        if verdict == "integration_material" and approval:
            message = (f"Material release integration at {candidate['head']} against {candidate['base_sha']} "
                       f"invalidates this approval for {approval['head']}. Reviewer findings: {ref['url']}")
            state = pinned_review_state(gh_api(endpoint, paginate=True), approval)
            if state == "APPROVED":
                with app_github(repository, required_permissions=("pull_requests",)) as env:
                    verify_live()
                    command(["gh", "api", "--hostname", "github.com", "--method", "PUT",
                             f"{endpoint}/{approval['id']}/dismissals", "-f", "event=DISMISS",
                             "-f", f"message={message}\n\n{signature_line(args.actor, None)}"],
                            cwd=env["GH_CONFIG_DIR"], env=env)
                if pinned_review_state(gh_api(endpoint, paginate=True), approval) != "DISMISSED":
                    raise WorkflowError("GitHub has not confirmed the targeted release approval dismissal")
                disposition = "workflow_dismissed"
            else:
                timeline = gh_api(f"repos/{repository}/issues/{number}/timeline", paginate=True)
                done = any(event["event"] == "review_dismissed"
                           and str((event.get("dismissed_review") or {}).get("review_id")) == str(approval["id"])
                           and (event["dismissed_review"].get("dismissal_message") or "").splitlines()[:1] == [message]
                           for event in timeline)
                disposition = "workflow_dismissed" if done else "already_dismissed_on_github"
        elif verdict == "integration_material":
            disposition = "no_pinned_approval"
        verify_live()
        database = references_db(SimpleNamespace(board=manifest["board"], card=args.card))
        with board_write(database) as db:
            row = db.execute("SELECT status, body, title, assignee, claim_lock, current_run_id, worker_pid "
                             "FROM tasks WHERE id = ?", (args.card,)).fetchone()
            latest = db.execute("SELECT id FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                                (args.card,)).fetchone()
            if (not row or tuple(row) != ("blocked", task["body"], task["title"], reviewer["profile"], None, None, None)
                    or not latest or latest[0] != reviewer["id"]):
                raise WorkflowError("The card or integration review changed during approval disposition")
            db.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, ?, ?, ?, ?)",
                       (args.card, reviewer["id"], INTEGRATION_RESOLVED,
                        json.dumps({"integration": integration, "reported_at": ref["published_at"],
                                    "disposition": disposition}), int(time.time())))
        return {"status": "resolved", "disposition": disposition,
                "reason": "Return the card to independent review. Fresh operator approval is required for release."}


def resume_stack(args):
    from kanban import verified_stack_base

    manifest = policy()
    scope = SimpleNamespace(card=args.card, board=manifest["board"])
    card = show(args.card)
    task = card["task"]
    handoff = implementation_handoff(card)
    reviewer = max(card["runs"], key=lambda run: run["id"], default={})
    if (task["status"] not in {"blocked", "review"} or not handoff or not task.get("assignee")
            or task["assignee"] == handoff.get("profile") or task["assignee"] != reviewer.get("profile")
            or reviewer["id"] <= handoff["id"] or reviewer.get("outcome") != "blocked"
            or not (reviewer.get("summary") or "").startswith(STACK_REVIEW_ACCEPTED)):
        raise WorkflowError("The interim stacked draft needs review acceptance before final-base rework")
    metadata = handoff.get("metadata") or {}
    stacks = [item for item in metadata.get("pull_requests", [])
              if item.get("stack_parent") and not item.get("stack_retargeted")]
    if not stacks:
        raise WorkflowError("The implementation handoff has no stacked drafts to resume")
    if "handoff_evidence" in metadata:
        receipt = next((event.get("payload") or {} for event in reversed(card["events"])
                        if event["kind"] == "review_evidence_verified" and event.get("run_id") == reviewer["id"]), {})
        pins = {item["source"]: item.get("candidate") or {} for item in receipt.get("references", [])}
        if (receipt.get("verdict") != "stack_accepted"
                or any((pins.get(item["pr_url"], {}).get("head"), pins.get(item["pr_url"], {}).get("base"))
                       != (item["head_sha"], item["base_branch"]) for item in stacks)):
            raise WorkflowError("The interim stack needs a verified linked review report")
    for item in stacks:
        verified_stack_base(scope, item["stack_parent"], item["target"], merged=True)
    database = references_db(scope)
    reason = "Predecessor landed. Returned to implementation."
    implementer = handoff["profile"]
    # Release the workflow lock before committing the newly claimable card.
    with board_write(database) as db, lock(card_dir(scope) / "run.lock", blocking=False) as lease:
        if lease is None:
            raise WorkflowError("Wait for the current card launcher or operator session to finish")
        current = db.execute(
            "SELECT status, title, assignee, claim_lock, current_run_id FROM tasks WHERE id = ?", (args.card,),
        ).fetchone()
        latest = db.execute("SELECT id, outcome FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                            (args.card,)).fetchone()
        if (current is None or current["status"] != task["status"] or current["assignee"] != task["assignee"]
                or current["title"].startswith(MARKER) or current["claim_lock"]
                or current["current_run_id"] is not None or not latest
                or (latest["id"], latest["outcome"]) != (reviewer["id"], "blocked")):
            raise WorkflowError("The stacked card changed, has an active claim, or is explicitly held")
        if current["status"] == "blocked":
            block = db.execute(
                "SELECT run_id FROM task_events WHERE task_id = ? AND kind = 'blocked' ORDER BY id DESC LIMIT 1",
                (args.card,),
            ).fetchone()
            if not block or block["run_id"] != reviewer["id"]:
                raise WorkflowError("The card has a hold separate from its interim review")
        waits = db.execute(
            "SELECT 1 FROM task_links JOIN tasks ON tasks.id = task_links.parent_id "
            "WHERE task_links.child_id = ? AND tasks.status NOT IN ('done', 'archived') LIMIT 1",
            (args.card,),
        ).fetchone()
        status = "todo" if waits else "ready"
        blocked = current["status"] == "blocked"
        db.execute(
            "UPDATE tasks SET status = ?, assignee = ?, scheduled_until = NULL, "
            "consecutive_failures = CASE WHEN ? THEN 0 ELSE consecutive_failures END, "
            "last_failure_error = CASE WHEN ? THEN NULL ELSE last_failure_error END WHERE id = ?",
            (status, implementer, blocked, blocked, args.card),
        )
        if blocked:
            board_event(db, args.card, "unblocked", {"status": status, "resume_status": "ready"})
        board_comment(db, args.card, "coordinator", reason)
        board_event(db, args.card, "review_reopened", {"status": status, "implementer": implementer})
        return dict(db.execute("SELECT * FROM tasks WHERE id = ?", (args.card,)).fetchone())


def queue_evidence(args):
    from evidence_only import REQUEST_FILE, load_request, pin_request

    manifest = policy()
    if not manifest["repositories"]:
        raise WorkflowError("Evidence-only dispatch requires an approved project component plan")
    scope = SimpleNamespace(card=args.card, board=manifest["board"])
    directory = card_dir(scope)
    with lock(directory / "run.lock", blocking=False) as lease:
        if lease is None:
            raise WorkflowError("Wait for the current card launcher to finish")
        card = show(args.card)
        task = card["task"]
        latest = max(card["runs"], key=lambda run: run["id"], default={})
        if (not task.get("assignee") or task["assignee"] != latest.get("profile")
                or task.get("current_run_id") or task.get("claim_lock")
                or task["status"] not in {"blocked", "triage", "ready", "todo"} or not task.get("workspace_path")
                or not latest.get("ended_at")):
            raise WorkflowError("Evidence-only dispatch requires a settled implementation card and saved scratch directory")
        run = latest["id"]
        previous = load_request(directory)
        intake_id = run
        path = directory / "runs" / str(run) / "intake.json"
        if previous and "deliverable" not in load(path, {}):
            intake_id = previous["intake_run"]
            path = directory / "runs" / str(intake_id) / "intake.json"
        intake = read_intake(path)
        work = load(directory / "work.json", {})
        if "reported_prs" in work:
            from components import intake_components

            pulls = [pull_request(item["pr_url"]) for item in work["reported_prs"]]
            intake["components"] = intake_components([
                {"repository": repository, "pr": pr["url"]} for repository, _, pr in pulls
            ])
            work = {"components": [
                {"name": repository, "verified_pr": pr["url"], "verified_head_sha": pr["headRefOid"]}
                for repository, _, pr in pulls
            ]}
        elif "components" not in intake:
            from kanban import component_specs

            intake["components"] = component_specs(intake, manifest)
        request = pin_request(card, args.url, args.head, manifest, intake, work)
        request.update(board=scope.board, card=args.card, after_run=run, workspace=task["workspace_path"], intake_run=intake_id)
        database = references_db(scope)
        changed = previous != request
        if changed:
            save(directory / REQUEST_FILE, request)
        match = PR_PATTERN.fullmatch(args.url)
        return {"status": "evidence_pending", "card": args.card, "run_id": run, "outcome": latest["outcome"],
                "profile": latest["profile"],
                "database": str(database), "first_request": changed,
                "reason": f"Test-only continuation for {match[1]}#{match[2]} at {args.head}."}


def parser():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = cli.add_subparsers(dest="action", required=True)
    for name, handler in (("merge", merge), ("archive", archive),
                          ("rework", prepare_rework),
                          ("rework-conflict", lambda args: prepare_rework(args, require_conflict=True)),
                          ("integrate", lambda args: prepare_rework(args, integrate=True)),
                          ("resolve-integration", resolve_integration),
                          ("notify-merges", notify_merges), ("resume-stack", resume_stack),
                          ("evidence-only", queue_evidence)):
        action = actions.add_parser(name, allow_abbrev=False)
        action.add_argument("card", type=card_id)
        if name in {"merge", "rework", "rework-conflict", "integrate", "resolve-integration", "evidence-only"}:
            action.add_argument("url")
        if name in {"rework", "rework-conflict", "integrate", "resolve-integration"}:
            action.add_argument("--actor", default="workflow")
        if name in {"rework", "rework-conflict", "integrate"}:
            action.add_argument("--head", required=name == "rework")
        if name == "merge":
            action.add_argument("--method", choices=("merge", "squash", "rebase"), required=True)
        if name == "evidence-only":
            action.add_argument("head")
        action.set_defaults(handler=handler)
    return cli


def main():
    from profile_github import command_path

    args = parser().parse_args()
    home = hermes_home()
    os.environ.update(HERMES_HOME=str(home), HERMES_KANBAN_HOME=str(home),
                      PATH=command_path(os.environ, home)["PATH"])
    try:
        result = args.handler(args)
        emit(result)
    except (WorkflowError, ValueError, OSError, KeyError, RuntimeError, sqlite3.Error) as error:
        emit({"status": "blocked", "reason": str(error)})
        return 1
    return int(result.get("status") == "blocked")


if __name__ == "__main__":
    sys.exit(main())
