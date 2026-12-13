"""Verify delivery evidence and perform guarded Kanban release actions."""
# Copyright (c) 2026

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from urllib.parse import quote

from codex_session import WorkflowError
from field_service_settings import PROFILE as FIELD_SERVICE_PROFILE
from kanban import (board_comment, board_event, board_write, card_dir, emit, hermes_home, load, lock,
                    read_intake, references_db, save, workprompt_repository)
from references import add_references
from repository import PR_PATTERN, command, git, github_repo
from roles import MARKER, card_id, implementation_handoff, kanban, last_event, policy, show, workflow_code
from worker_contract import card_links


STACK_REVIEW_ACCEPTED = "Stack accepted for final-base retargeting"
SHA = re.compile(r"[0-9a-f]{40}")
AUTOMATION_SIGNATURE = re.compile(
    r"(?:[—–-]\s*|(?:signed(?: off)?|reviewed) by:\s*)"
    r"(?:Codex|Hermes(?: Agent)?|Automation|Automated Reviewer)(?:\s*\([^\r\n]+\))?",
    re.IGNORECASE,
)
PR_FIELDS = ("author,baseRefName,headRefOid,isDraft,mergeable,mergeStateStatus,"
             "mergeCommit,mergedAt,state,statusCheckRollup,url")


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


def merge_pr(repository, number, method, head):
    from github_app import command_env, installation_token, load_config, run
    from profile_github import command_path, gh_environment

    home = hermes_home()
    config = load_config(home / "kanban-workflow/github-app.yaml")
    token = installation_token(config, repository)
    with gh_environment(command_path(command_env(), home, enabled=False), token) as env:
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


def verify_recovered_prs(candidates, inputs):
    if {key: head for key, (head, _) in candidates.items()} != {key: head for key, (_, head) in inputs.items()}:
        raise WorkflowError("The recovered delivery handoff differs from the exact reviewer-approved PR set or head")
    for key, (url, head) in inputs.items():
        _, _, pr = pull_request(url)
        if (pr["state"] not in {"OPEN", "MERGED"} or pr["headRefOid"] != head
                or pr["baseRefName"] != candidates[key][1]):
            raise WorkflowError(f"{url} differs from the recovered delivery handoff's head or base")


def all_reviewed_prs(card, *, allow_stacked=False, require_done=True):
    inputs = latest_review(card, require_done=require_done)
    routing = implementation_handoff(card)
    handoff = delivery_handoff(card, routing)
    if not handoff:
        raise WorkflowError("The developer handoff for this review is unavailable")
    metadata = handoff.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise WorkflowError("The developer handoff has invalid metadata")
    recovered = recovered_prs(metadata) if handoff is not routing else None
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
    if recovered is not None:
        verify_recovered_prs(recovered, inputs)
    return inputs


def automation_approval(review):
    lines = (review.get("body") or "").strip().splitlines()
    return bool(lines and AUTOMATION_SIGNATURE.fullmatch(lines[-1].strip().strip("*_`").strip()))


def require_approved_base(manifest, repository, pr):
    entry = repo_policy(manifest, repository)
    if pr["baseRefName"] not in {entry.get("base_branch"), entry.get("final_branch")}:
        raise WorkflowError("The live pull request targets an unapproved project base")


def exact_approval(reviews, operator, head):
    decisive = [review for review in reviews
                if (review.get("user") or {}).get("type") == "User"
                and (review["user"].get("login") or "").casefold() == operator.casefold()
                and review.get("state") in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}
                and not (review["state"] == "APPROVED" and automation_approval(review))
                and review.get("submitted_at")]
    latest = max(decisive, key=lambda review: (review["submitted_at"], review["id"]), default={})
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


def inspect_release(manifest, target, head, *, merged):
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
    if not exact_approval(reviews, operator, head):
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
        targets = all_reviewed_prs(card, require_done=card["task"]["status"] != "archived")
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
        targets = all_reviewed_prs(show(args.card))
        target = targets.get(args.url.rstrip("/").lower())
        if target is None:
            raise WorkflowError("The latest reviewer completion did not accept this PR")
        url, head = target
        repository, number, _ = inspect_release(manifest, url, head, merged=False)
        if all_reviewed_prs(show(args.card)) != targets:
            raise WorkflowError("The latest review changed during merge verification")
        merge_pr(repository, number, args.method, head)
        _, _, pr = inspect_release(manifest, url, head, merged=True)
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
            repository, number, pr = inspect_release(manifest, url, head, merged=True)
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


def conflict_handoff(args):
    manifest = policy()
    card = show(args.card)
    if card["task"].get("workspace_kind") not in (None, "scratch"):
        raise WorkflowError("Continue this historical card's PR in a new scratch card")
    targets = all_reviewed_prs(card)
    target = targets.get(args.url.rstrip("/").lower())
    if target is None:
        raise WorkflowError("The conflicted PR must be part of the current Done review")
    url, head = target
    repository, number, pr = pull_request(url)
    require_approved_base(manifest, repository, pr)
    if pr["state"] != "OPEN" or pr["headRefOid"] != head or pr["mergeable"] != "CONFLICTING":
        raise WorkflowError("GitHub must confirm conflicts on the exact accepted, open PR")
    return {
        "status": "merge_conflict",
        "card": args.card,
        "review_run_id": completion_event(card)["run_id"],
        "implementer": implementation_handoff(card)["profile"],
        "database": str(references_db(SimpleNamespace(board=manifest["board"], card=args.card))),
        "reason": (f"Resolve the merge conflict in {repository}#{number} at {head} against {pr['baseRefName']}. "
                   "Merge the current base into the card branch, retest the affected components, and request fresh review."),
    }


def field_service_run_receipts(run):
    metadata = run.metadata or {}
    candidate = metadata.get("candidate_sha")
    receipts = metadata.get("artifact_receipts")
    error = "The handoff and independent verdict must pin the reviewed candidate and complete attachment receipts"
    if not isinstance(candidate, str) or not SHA.fullmatch(candidate) or not isinstance(receipts, list) or not receipts:
        raise WorkflowError(error)
    pinned = {}
    for receipt in receipts:
        if not isinstance(receipt, dict):
            raise WorkflowError(error)
        attachment, digest, size = (receipt.get(key) for key in ("attachment_id", "sha256", "size"))
        if (type(attachment) is not int or attachment < 1 or attachment in pinned
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or type(size) is not int or size < 0):
            raise WorkflowError(error)
        pinned[attachment] = {"sha256": digest, "size": size}
    ids = metadata.get("artifact_attachment_ids", list(pinned))
    if (not isinstance(ids, list) or any(type(item) is not int for item in ids)
            or sorted(ids) != sorted(pinned)):
        raise WorkflowError(error)
    return candidate, pinned


def field_service_prior_evidence(attachments, events, request, handoff, review, home, evidence):
    candidate, receipts = field_service_run_receipts(handoff)
    if (candidate, receipts) != field_service_run_receipts(review):
        raise WorkflowError("The handoff and independent verdict pin different candidates or attachment receipts")
    expected = {attachment: receipt["sha256"] for attachment, receipt in receipts.items()}
    supplied = {int(selector): digest for selector, digest in evidence}
    if supplied != expected or len(supplied) != len(evidence):
        raise WorkflowError("Supplied evidence must exactly match all reviewed attachment pins")

    items = {item.id: item for item in attachments}
    for attachment, receipt in receipts.items():
        item = items.get(attachment)
        if item is None or item.size != receipt["size"] or not attachment_matches(vars(item), receipt, home):
            raise WorkflowError("A reviewed attachment is missing or changed")
        # Native attachment events have no attachment ID. Require unique
        # metadata on both sides and an event before the request by event ID,
        # which also orders events recorded in the same second.
        payload = {"filename": item.filename, "size": item.size, "by": item.uploaded_by}
        matches = [event for event in events if event.kind == "attached" and event.payload == payload
                   and event.created_at == item.created_at]
        if (len(matches) != 1 or matches[0].id >= request.id
                or sum((other.filename, other.size, other.uploaded_by, other.created_at)
                       == (item.filename, item.size, item.uploaded_by, item.created_at)
                       for other in attachments) != 1):
            raise WorkflowError("A reviewed attachment has no unique pre-review board receipt")
    paths = sorted(items[attachment].stored_path for attachment in receipts)
    for run in (handoff, review):
        if "artifacts" in run.metadata and run.metadata["artifacts"] != []:
            declared = run.metadata["artifacts"]
            if (not isinstance(declared, list) or any(not isinstance(path, str) for path in declared)
                    or sorted(declared) != paths):
                raise WorkflowError("The reviewed attachment receipts do not account for all declared artifacts")
    return candidate, expected


def archived_field_service_handoff(database, home, args):
    from hermes_cli import kanban_db as board

    # Native read helpers on a single snapshot, without the writable connection
    # bootstrap. This remains a diagnostic until Hermes owns the transition.
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        task = board.get_task(db, args.card)
        if (task is None or task.status != "archived" or not task.completed_at
                or task.claim_lock or task.claim_expires or task.worker_pid or task.current_run_id):
            raise WorkflowError("Expected a settled Archived card")
        key = re.fullmatch(r"field-service-merge:([0-9a-f]{40}):([0-9a-f]{40})", task.idempotency_key or "")
        links = card_links(task.body)
        if (task.created_by != FIELD_SERVICE_PROFILE or not key or links["issues"] != [args.issue]
                or task.workspace_kind != "scratch"):
            raise WorkflowError("Card does not identify the original Field Service incident")
        if task.title.startswith(MARKER) or task.scheduled_until or task.block_kind:
            raise WorkflowError("The archived card carries a hold")
        if task.completion_contract != "local-only" or links["pull_requests"]:
            raise WorkflowError("PR release work is outside archived local-only preflight")
        local, previous = key.groups()
        if (args.local != local or not SHA.fullmatch(args.upstream) or args.upstream in {local, previous}):
            raise WorkflowError("Expected the original installed revision and a changed upstream revision")

        runs = board.list_runs(db, task.id)
        events = board.list_events(db, task.id)
        if not runs or any(run.ended_at is None for run in runs):
            raise WorkflowError("The card has no settled run history")
        if any(run.metadata is not None and not isinstance(run.metadata, dict) for run in runs):
            raise WorkflowError("The card has invalid run metadata")
        if any((run.metadata or {}).get(name) for run in runs
               for name in ("pr_url", "pull_requests", "approved_prs", "evidence_draft")):
            raise WorkflowError("PR release work is outside archived local-only preflight")
        review = max(runs, key=lambda run: run.id)
        disposition = [event for event in events if event.kind in {
            "review_requested", "changes_requested", "completed", "archived", "review_reopened",
        }]
        if (len(disposition) < 3 or [event.kind for event in disposition[-3:]]
                != ["review_requested", "completed", "archived"]
                or review.id != args.review_run or review.outcome != "completed"
                or disposition[-2].run_id != review.id):
            raise WorkflowError("The pinned independent verdict is stale or ambiguous")
        request, completion, _ = disposition[-3:]
        route = request.payload or {}
        handoff = next((run for run in runs if run.id == request.run_id), None)
        claims = [event for event in events if event.kind == "claimed" and event.run_id == review.id]
        if (handoff is None or handoff.id >= review.id or handoff.outcome not in {"review", "review_requested"}
                or not handoff.profile or not review.profile or handoff.profile == review.profile
                or (route.get("implementer"), route.get("reviewer")) != (handoff.profile, review.profile)
                or task.assignee != review.profile or len(claims) != 1
                or not request.id < claims[0].id < completion.id
                or (claims[0].payload or {}).get("source_status") != "review"):
            raise WorkflowError("The original implementer or independent reviewer is ambiguous")

        candidate, verified = field_service_prior_evidence(
            board.list_attachments(db, task.id), events, request, handoff, review, home, args.evidence,
        )
    return {"card": task.id, "issue": args.issue, "local": local, "previous_upstream": previous,
            "upstream": args.upstream, "implementer": handoff.profile, "reviewer": review.profile,
            "review_run": review.id, "candidate_sha": candidate, "evidence": verified}


def field_service_preflight(args):
    manifest = policy()
    scope = SimpleNamespace(card=args.card, board=manifest["board"], run_id=None)
    receipt = archived_field_service_handoff(references_db(scope), hermes_home(), args)
    if git(args.replay, "merge-base", receipt["previous_upstream"], args.upstream) != receipt["previous_upstream"]:
        raise WorkflowError("Upstream is not a descendant of the original incident revision")
    # merge-tree writes trees/blobs even for conflicts. Route its writes outside
    # the replay repository as well as outside the installation.
    objects = git(args.replay, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    with TemporaryDirectory() as output:
        env = {**os.environ, "GIT_OBJECT_DIRECTORY": output, "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects,
               "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
        for upstream in (receipt["previous_upstream"], args.upstream):
            result = subprocess.run(
                ["git", "-C", str(args.replay), "merge-tree", "--write-tree", "--name-only", args.local, upstream],
                env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90,
            )
            if result.returncode == 0:
                raise WorkflowError(f"No reproduced Field Service conflict against {upstream}")
            if result.returncode != 1 or not SHA.fullmatch(result.stdout.split("\n", 1)[0]):
                raise WorkflowError(f"git merge-tree against {upstream}: {result.stderr.strip() or result.stdout.strip()}")
    return {"status": "blocked",
            "reason": "Hermes needs a guarded native Archived-to-implementation continuation",
            "preflight": receipt}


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
    for item in stacks:
        verified_stack_base(scope, item["stack_parent"], item["target"], merged=True)
    database = references_db(scope)
    reason = "The predecessor merged. Integrate and test the final base, then publish the same draft for fresh review."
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
    for name, handler in (("merge", merge), ("archive", archive), ("rework-conflict", conflict_handoff),
                          ("notify-merges", notify_merges), ("resume-stack", resume_stack),
                          ("evidence-only", queue_evidence), ("field-service-preflight", field_service_preflight)):
        action = actions.add_parser(name, allow_abbrev=False)
        action.add_argument("card", type=card_id)
        if name in {"merge", "rework-conflict", "evidence-only"}:
            action.add_argument("url")
        if name == "merge":
            action.add_argument("--method", choices=("merge", "squash", "rebase"), required=True)
        if name == "evidence-only":
            action.add_argument("head")
        if name == "field-service-preflight":
            action.add_argument("issue")
            action.add_argument("review_run", type=int)
            action.add_argument("local")
            action.add_argument("upstream")
            action.add_argument("replay", type=Path)
            action.add_argument("--evidence", nargs=2, metavar=("ATTACHMENT_ID", "SHA256"),
                                action="append", required=True)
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
    except (WorkflowError, ValueError, OSError, KeyError, RuntimeError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        emit({"status": "blocked", "reason": str(error)})
        return 1
    return int(result.get("status") == "blocked")


if __name__ == "__main__":
    sys.exit(main())
