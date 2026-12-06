"""Scoped Hermes board operations and release gates."""
# Copyright (c) 2026

import argparse
import base64
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
from urllib.parse import quote

from websockets.exceptions import WebSocketException

from board_settings import board_settings
from codex_session import WorkflowError
from kanban import (CARD_PATTERN, SESSION_RESTART, card_dir, emit, hermes_home, load, lock,
                    pending_session_restart, read_intake, references_db, save, saved_thread, workprompt_context,
                    workprompt_repository, workprompt_snapshot)
from profile_names import installed_profile_names, profile_name
from references import add_references
from repository import PR_PATTERN, command, git, github_repo
from role_evidence import archive_done, preserve_artifacts, referenced_attachments


MEMORY_TOOLSET = "hermes_kanban_memory"
WORKFLOW_TOOLSETS = {
    # Existing schedule overrides can resolve to the native board tools.
    "hermes_kanban_role": "kanban",
    "hermes_kanban_plan": "kanban",
    "hermes_restart_codex_session": "hermes_kanban_delivery",
    "hermes_merge_reviewed_pr": "hermes_kanban_delivery",
    "hermes_return_merge_conflict": "hermes_kanban_delivery",
    "hermes_archive_delivered_card": "hermes_kanban_delivery",
    "hermes_project_memory": MEMORY_TOOLSET,
}
ROLE_TOOLSETS = f"kanban,terminal,file,skills,{MEMORY_TOOLSET}"
PROJECT_DOCUMENT_ACTIONS = {"workprompt-read", "memory-read", "memory-commit"}
BOARD_ACTIONS = {"project", "document", "list", "show", "github", "attachments",
                 "comment", "create", "assign", "edit", "link", "specify", "promote", "schedule", "unblock",
                 "reopen-review", "escalate", "clear-escalation", "dispatch", "evidence-only", "restart-session",
                 "resume-stack", "merge", "rework-conflict", "archive", "repair-publication",
                 "publish", "ready", "draft", "retarget"}
STACK_REVIEW_ACCEPTED = "Stack accepted for final-base retargeting"
SHA = re.compile(r"[0-9a-f]{40}")
MARKER = "NEEDS YOU: "
AUTOMATION_SIGNATURE = re.compile(
    r"(?:[—–-]\s*|(?:signed(?: off)?|reviewed) by:\s*)"
    r"(?:Codex|Hermes(?: Agent)?|Automation|Automated Reviewer)(?:\s*\([^\r\n]+\))?",
    re.IGNORECASE,
)
PR_FIELDS = ("author,baseRefName,headRefOid,isDraft,mergeable,mergeStateStatus,"
             "mergeCommit,mergedAt,state,statusCheckRollup,url")


def workspace():
    from project import workspace_from_home

    return workspace_from_home(hermes_home())


def policy_and_revision():
    from project import approved_manifest, github_repo as github_identity, plain_workspace, run_git

    root = workspace()
    metadata = plain_workspace(root)
    if metadata is None:
        manifest, revision = approved_manifest(root)
    else:
        revision = git(root, "rev-parse", "--verify", "HEAD^{commit}")
        branch = run_git(root, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()
        origin = run_git(root, "config", "--local", "--get", "remote.origin.url").stdout.strip()
        repository = {}
        if origin:
            try:
                repository["url"] = github_identity(origin)
            except ValueError:
                pass  # Local repositories and non-GitHub remotes also support card worktrees.
        if branch:
            repository["base_branch"] = branch
        guidance = git(root, "ls-tree", revision, "--", "AGENTS.md")
        manifest = {**metadata, "mode": "repository", "workspace": repository,
                    "authoritative_docs": ["AGENTS.md"] if guidance.startswith(("100644 blob ", "100755 blob ")) else []}
    return manifest, revision


def policy():
    return policy_and_revision()[0]


def kanban(*arguments, profile="default"):
    from project import environment

    return command(["hermes", "-p", profile, "kanban", "--board", policy()["board"], *arguments],
                   env=environment(workspace()))


def show(card):
    return json.loads(kanban("show", "--json", "--", card))


def card_id(value):
    if not CARD_PATTERN.fullmatch(value):
        raise argparse.ArgumentTypeError("Provide a Kanban card ID")
    return value


def installed_command(*args):
    return [sys.executable, str(Path(__file__).with_name("kanban.py")), *args]


def app_gh(repository, *args):
    from github_app import host_only

    host_only()
    env = dict(os.environ)
    env.pop("HERMES_KANBAN_TASK", None)
    return command([sys.executable, str(Path(__file__).with_name("github_app.py")), "--config",
                    str(hermes_home() / "kanban-workflow" / "github-app.yaml"), "gh", repository, *args], env=env)


def gh_api(endpoint, *, paginate=False, key=None):
    args = ["gh", "api", "--hostname", "github.com"]
    if paginate:
        args.extend(("--paginate", "--slurp"))
    data = json.loads(command([*args, endpoint]))
    if key:
        return [item for page in data for item in page[key]] if paginate else data[key]
    return [item for page in data for item in page] if paginate else data


def repo_policy(manifest, repository, *, read_only=False):
    for entry in [manifest["workspace"], *manifest.get("repositories", [])]:
        if not entry.get("url"):
            continue
        if github_repo(entry["url"]) == repository.lower() or (
            read_only and github_repo(entry.get("source_url", entry["url"])) == repository.lower()
        ):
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


def dispatcher():
    from evidence_only import REQUEST_FILE
    from project import environment

    with lock(hermes_home() / "kanban-workflow" / "dispatch.lock"):
        if command(["hermes", "-p", "default", "config", "get", "kanban.dispatch_in_gateway", "--json"],
                   env={**os.environ, "HERMES_HOME": str(hermes_home())}) != "false":
            raise WorkflowError("Disable gateway Kanban dispatch and restart the gateway before dispatch")
        native_python = os.environ.get("HERMES_KANBAN_NATIVE_PYTHON")
        cards = hermes_home() / "kanban-workflow" / "cards"
        if native_python and any(cards.glob(f"*/*/{REQUEST_FILE}")):
            script = Path(__file__).with_name("evidence_only.py")
            output = command([native_python, "-B", str(script), policy()["board"]],
                             env=environment(workspace()))
        else:
            output = kanban("dispatch", "--json")
        return {"status": "dispatched", "dispatch": json.loads(output)}


def completion_event(card):
    return next((event for event in reversed(card["events"]) if event["kind"] == "completed"), None)


def last_event(card, kind):
    return next((event for event in reversed(card.get("events", [])) if event["kind"] == kind), {})


def implementation_handoff(card):
    request = last_event(card, "review_requested")
    runs = [run for run in card["runs"] if run.get("outcome") in {"review", "review_requested"}]
    if request.get("run_id") is not None:
        implementer = (request.get("payload") or {}).get("implementer")
        return next((run for run in runs if run["id"] == request["run_id"]
                     and (not implementer or run.get("profile") == implementer)), {})
    return max(runs, key=lambda run: run["id"], default={})


def configured_review_target():
    target = board_settings(workprompt_repository()).get("review_profile")
    if target is None:
        raise WorkflowError("Configure a review_profile in the project workflow's board.yaml")
    return target


def review_target(card, implementer):
    payload = last_event(card, "review_requested").get("payload") or {}
    target = profile_name(payload["reviewer"]) if payload.get("reviewer") else configured_review_target()
    if target == implementer:
        raise WorkflowError("Select a different profile for independent review")
    return target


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
    if add_references(references, normalized) != references:
        raise WorkflowError("The card References section does not link all reviewed pull requests")
    return normalized


def handoff_pr_url(item):
    return item.get("pr_url") or item.get("url")


def all_reviewed_prs(card, *, allow_stacked=False, require_done=True):
    inputs = latest_review(card, require_done=require_done)
    handoff = implementation_handoff(card)
    if not handoff:
        raise WorkflowError("The developer handoff for this review is unavailable")
    metadata = handoff.get("metadata") or {}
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
        merge_sha = (pr.get("mergeCommit") or {}).get("oid")
        if not pr["mergedAt"] or not merge_sha or not SHA.fullmatch(merge_sha):
            raise WorkflowError(f"{target} has no verified merge commit")
        comparison = gh_api(f"repos/{repository}/compare/{merge_sha}...{quote(branch, safe='')}")
        if comparison.get("status") not in {"ahead", "identical"}:
            raise WorkflowError(f"The merge commit for {target} is absent from {branch}")
    else:
        if pr["mergeable"] != "MERGEABLE" or pr["mergeStateStatus"] != "CLEAN":
            raise WorkflowError(f"{target} is not a clean, mergeable pull request")
        require_head_checks(repository, pr, entry)
    return repository, number, pr


def release(args):
    manifest = policy()
    with lock(hermes_home() / "kanban-workflow" / "release.lock"):
        card = show(args.card)
        if args.action == "archive" and card["task"]["status"] == "archived":
            return card["task"]
        targets = all_reviewed_prs(card)
        if args.action == "archive":
            for url, head in targets.values():
                inspect_release(manifest, url, head, merged=True)
            latest = show(args.card)
            if all_reviewed_prs(latest) != targets or completion_event(latest) != completion_event(card):
                raise WorkflowError("The latest review changed while checking the archive")
            metadata = implementation_handoff(latest).get("metadata") or {}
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
        target = targets.get(args.url.rstrip("/").lower())
        if target is None:
            raise WorkflowError("The latest reviewer completion did not accept this PR")
        url, head = target
        if args.action == "ready":
            for accepted_url, accepted_head in targets.values():
                accepted_repo, _, accepted_pr = pull_request(accepted_url)
                require_approved_base(manifest, accepted_repo, accepted_pr)
                if accepted_pr["headRefOid"] != accepted_head or accepted_pr["state"] not in {"OPEN", "MERGED"}:
                    raise WorkflowError("A pull request no longer matches the complete accepted handoff")
            repository, number, pr = pull_request(url)
            repo_policy(manifest, repository)
            if pr["headRefOid"] != head or pr["state"] not in {"OPEN", "MERGED"}:
                raise WorkflowError("The live open PR does not match the reviewed head")
            if pr["state"] == "MERGED":
                return {"status": "merged", "url": url, "head": head, "changed": False}
            changed = pr["isDraft"]
            if changed:
                if all_reviewed_prs(show(args.card)) != targets:
                    raise WorkflowError("The latest review changed during readiness verification")
                app_gh(repository, "pr", "ready", number)
            _, _, pr = pull_request(url)
            if pr["isDraft"] or pr["headRefOid"] != head or pr["state"] != "OPEN":
                raise WorkflowError("The intended revision is not confirmed ready on GitHub")
            return {"status": "ready", "url": url, "head": head, "changed": changed}
        repository, number, _ = inspect_release(manifest, url, head, merged=False)
        if all_reviewed_prs(show(args.card)) != targets:
            raise WorkflowError("The latest review changed during merge verification")
        app_gh(repository, "pr", "merge", number, f"--{args.method}", "--match-head-commit", head)
        _, _, pr = inspect_release(manifest, url, head, merged=True)
        return {"status": "merged", "url": url, "merge_sha": pr["mergeCommit"]["oid"]}


def conflict_handoff(args):
    manifest = policy()
    card = show(args.card)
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


def return_to_draft(args):
    import github_app

    home = hermes_home()
    with lock(home / "kanban-workflow" / "release.lock"):
        card = show(args.card)
        if card["task"]["status"] in {"done", "archived"}:
            raise WorkflowError("Reopen the completed card before converting its pull request to draft")
        targets = latest_review(card, require_done=False)
        found = targets.get(args.url.rstrip("/").lower())
        if found is None:
            raise WorkflowError("This pull request does not match the card's previously approved work")
        url, head = found
        repository, number, pr = pull_request(url)
        repo_policy(policy(), repository)
        if pr["state"] != "OPEN" or pr["headRefOid"] != head:
            raise WorkflowError("The open PR head no longer matches the card's previously accepted head")
        if pr["isDraft"]:
            return {"status": "draft", "url": url, "head": head, "changed": False}
        config = github_app.load_config()
        token = github_app.installation_token(config, repository, required_permissions=("pull_requests",))
        info = github_app.api(f"/repos/{repository}/pulls/{number}", token)
        if ((info.get("user") or {}).get("login") != f"{config['slug']}[bot]"
                or info["head"]["sha"] != head or info.get("state") != "open" or not info.get("node_id")):
            raise WorkflowError("The live open PR does not match the App-authored, previously reviewed head")
        mutation = ("mutation($id: ID!) { convertPullRequestToDraft(input:{pullRequestId:$id}) "
                    "{ pullRequest { isDraft headRefOid } } }")
        data = github_app.api("/graphql", token, {"query": mutation, "variables": {"id": info["node_id"]}})
        _, _, pr = pull_request(url)
        if data.get("errors") or not pr["isDraft"] or pr["headRefOid"] != head:
            raise WorkflowError("GitHub did not confirm the intended PR as draft at the observed head")
        return {"status": "draft", "url": url, "head": head, "changed": True}


def retarget_draft(args, *, developer_run=None):
    import github_app
    from kanban import verified_stack_base
    from publication import branch_sha

    manifest = policy()
    root = hermes_home() / "kanban-workflow"
    with lock(root / "dispatch.lock"), lock(root / "release.lock"):
        card = show(args.card)
        task = card["task"]
        if developer_run is None:
            if task["status"] not in {"review", "blocked"}:
                raise WorkflowError("Operator retargeting requires a settled stack in Review or Blocked")
        handoff = implementation_handoff(card)
        implementer = handoff.get("profile")
        if developer_run is not None and (task["status"] != "running" or not implementer
                or task["assignee"] != implementer or task.get("current_run_id") != developer_run):
            raise WorkflowError("Retargeting requires the current implementation run")
        latest_implementation = max((run["id"] for run in card["runs"] if run.get("profile") == implementer
                                     and run["id"] != developer_run), default=None)
        if not handoff or handoff.get("id") != latest_implementation:
            raise WorkflowError("The published stack does not match the latest implementation handoff")
        metadata = handoff.get("metadata") or {}
        components = metadata.get("pull_requests", [])
        url = args.url.rstrip("/").lower()
        component = next((item for item in components if (item.get("pr_url") or "").rstrip("/").lower() == url), {})
        parent = component.get("stack_parent")
        original = component.get("stack_base") or {}
        if not parent or component.get("stack_retargeted"):
            raise WorkflowError("The current handoff has no stacked draft for this pull request")
        match = PR_PATTERN.fullmatch(url)
        if not match:
            raise WorkflowError("Provide the full stacked pull request URL")
        repository, number = match.groups()
        entry = repo_policy(manifest, repository)
        final = entry.get("final_branch") or entry.get("base_branch")
        if not final:
            raise WorkflowError("The approved project has no intended final branch for this stack")
        proof = verified_stack_base(SimpleNamespace(card=args.card, board=manifest["board"]), parent,
                                    repository, merged=True)
        if any(original.get(key) != proof[key] for key in ("card", "pr_url", "head_sha", "branch")):
            raise WorkflowError("The merged predecessor differs from the original tested stack")
        config = github_app.load_config()
        token = github_app.installation_token(config, repository, required_permissions=("contents", "pull_requests"))
        tip = branch_sha(repository, final, token)
        compare = github_app.api(f"/repos/{repository}/compare/{proof['merge_sha']}...{tip}", token)
        if compare.get("status") not in {"ahead", "identical"}:
            raise WorkflowError("The predecessor merge is absent from the intended final branch")
        endpoint = f"/repos/{repository}/pulls/{number}"
        branch = f"kanban/{args.card}"

        def live_draft():
            pr = github_app.api(endpoint, token)
            source, target, author = (pr.get(key) or {} for key in ("head", "base", "user"))
            if (pr.get("state") != "open" or pr.get("draft") is not True
                    or (pr.get("html_url") or "").rstrip("/").lower() != url
                    or not SHA.fullmatch(source.get("sha") or "") or source.get("ref") != branch
                    or str(author.get("login") or "").lower() != f"{config['slug']}[bot]"
                    or str(author.get("type") or "").lower() != "bot"
                    or any(str((ref.get("repo") or {}).get("full_name") or "").lower() != repository
                           for ref in (source, target))):
                raise WorkflowError("The live open draft does not match the App and child branch")
            return target.get("ref"), source["sha"]

        base, head = live_draft()
        if base not in {original["branch"], final}:
            raise WorkflowError("The child draft already targets a different branch")
        changed = base != final
        if changed:
            latest = show(args.card)
            if ((latest["task"]["status"], latest["task"].get("current_run_id"))
                    != (task["status"], task.get("current_run_id")) or implementation_handoff(latest) != handoff):
                raise WorkflowError("The card or saved handoff changed during retarget verification")
            if live_draft() != (base, head):
                raise WorkflowError("The child draft changed during retarget verification")
            github_app.api(endpoint, token, {"base": final}, method="PATCH")
        if live_draft() != (final, head):
            raise WorkflowError("GitHub did not confirm the same child draft at its intended final base")
        return {"status": "retargeted", "url": url, "head": head, "base": final, "changed": changed,
                "card": show(args.card)["task"]}


def resume_stack(args):
    from kanban import verified_stack_base

    manifest = policy()
    with lock(hermes_home() / "kanban-workflow" / "dispatch.lock"):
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
            verified_stack_base(SimpleNamespace(card=args.card, board=manifest["board"]),
                                item["stack_parent"], item["target"], merged=True)
        if task["status"] == "blocked":
            kanban("unblock", "--", args.card)
        return board_action(SimpleNamespace(action="reopen-review", card=args.card,
            reason="The predecessor merged. Integrate and test the final base, then publish the same draft for fresh review."))


def finish_review(args):
    from github_app import app_callback

    if (os.environ.get("HERMES_KANBAN_TASK") != args.card
            or os.environ.get("HERMES_KANBAN_RUN_ID") != str(args.run_id)):
        raise WorkflowError("Use the current Review worker's completion")
    if policy().get("mode") == "repository":
        return {"status": "skipped"}
    card = show(args.card)
    if card["task"]["status"] != "done" or (completion_event(card) or {}).get("run_id") != args.run_id:
        raise WorkflowError("The Review completion changed before PR readiness")
    run = next((run for run in card["runs"] if run["id"] == args.run_id), {})
    if args.profile is not None and run.get("profile") != args.profile:
        raise WorkflowError("The completion belongs to a different profile")
    handoff = implementation_handoff(card)
    claim = next((event for event in card.get("events", []) if event["kind"] == "claimed"
                  and event.get("run_id") == args.run_id), None)
    if (not handoff or handoff.get("profile") == run.get("profile")
            or (claim and (claim.get("payload") or {}).get("source_status") != "review")):
        return {"status": "skipped"}
    metadata = handoff.get("metadata") or {}
    if not (metadata.get("pull_requests") or metadata.get("pr_url")):
        return {"status": "skipped"}
    with app_callback():
        return {"status": "ready", "pull_requests": [
            release(SimpleNamespace(action="ready", card=args.card, url=url))
            for url, _ in all_reviewed_prs(card).values()
        ]}


def escalate(args):
    card = show(args.card)
    title = card["task"]["title"]
    if args.action == "clear-escalation":
        if title.startswith(MARKER):
            kanban("edit", args.card, "--title=" + title.removeprefix(MARKER))
        return show(args.card)["task"]
    if card["task"]["status"] not in {"triage", "todo", "ready", "scheduled", "blocked", "review"}:
        raise WorkflowError("Escalation requires a settled, unfinished card")
    message = (f"{MARKER}{args.question}\n\nRecommendation: {args.recommendation}"
               f"\n\nAfter your reply: {args.after_reply}")
    if card["task"]["status"] == "ready":
        kanban("block", "--kind", "needs_input", "--", args.card)
    if not title.startswith(MARKER):
        kanban("edit", args.card, "--title=" + MARKER + title)
    latest = show(args.card)
    last_escalation = next((comment for comment in reversed(latest["comments"])
                            if comment["body"].startswith(MARKER)), {})
    if last_escalation.get("body") != message or not title.startswith(MARKER):
        kanban("comment", "--author", args.profile or "operator", "--", args.card, message)
    updated = show(args.card)
    if not updated["task"]["title"].startswith(MARKER):
        raise WorkflowError("The escalation title was not confirmed by the board")
    result = {"task": updated["task"], "blocked": updated["task"]["status"] == "blocked"}
    if not result["blocked"]:
        result["lane_detail"] = "Hermes cannot move this lane directly to Blocked. The operator question is recorded."
    return result


def create(args):
    from project import project_profile, verify_registration, verify_workspace_registration

    settings = policy()
    project_id = (verify_workspace_registration(workspace()) if settings.get("mode") == "repository"
                  else verify_registration(workspace(), settings))
    if not args.title.strip() or not args.body.strip() or not args.key.strip():
        raise WorkflowError("Specify a title, an actionable body and a stable idempotency key")
    owner = project_profile(workspace(), settings["board"])
    flags = ["--project", project_id, "--triage", "--completion-contract", "local-only",
             "--created-by", args.profile or owner,
             "--idempotency-key", args.key, "--priority", str(args.priority), "--body=" + args.body]
    for parent in args.parent:
        show(parent)
        flags.extend(("--parent", parent))
    new_card = json.loads(kanban("create", "--json", *flags, "--", args.title, profile=owner))
    details = show(new_card["id"])
    if details["task"].get("project_id") != project_id:
        raise WorkflowError("The card is not linked to the active board project")
    if details["task"]["status"] == "triage" and details["task"]["assignee"] is not None:
        raise WorkflowError("The new Triage card unexpectedly has an assignee")
    if not set(args.parent).issubset(details["parents"]):
        raise WorkflowError("The card does not have the requested dependencies")
    return details["task"]


def project_document(args):
    manifest, revision = policy_and_revision()
    if args.path not in manifest.get("authoritative_docs", []):
        raise WorkflowError("The path is outside the approved authoritative document list")
    from project import approved_file

    return {"revision": revision, "path": args.path, "text": approved_file(workspace(), revision, args.path)}


def github(args):
    repository = github_repo(args.repository)
    entry = repo_policy(policy(), repository, read_only=True)
    endpoint = f"repos/{repository}"
    if args.kind == "revision":
        branch = args.ref or entry.get("base_branch") or gh_api(endpoint)["default_branch"]
        data = gh_api(endpoint + "/commits/" + quote(branch, safe=""))
        return {"sha": data["sha"], "url": data["html_url"]}
    if args.kind in {"tree", "file"}:
        if not args.ref or not SHA.fullmatch(args.ref):
            raise WorkflowError("Resolve the repository revision and pass its full SHA with --ref")
        suffix = args.path or ""
        if suffix:
            from project import relative_path

            relative_path(suffix)
        data = gh_api(endpoint + "/contents/" + quote(suffix) + "?ref=" + args.ref)
        if args.kind == "tree" and isinstance(data, list):
            return {"revision": args.ref, "path": suffix,
                    "entries": [{key: item[key] for key in ("name", "path", "type", "sha")} for item in data]}
        if args.kind != "file" or not suffix or not isinstance(data, dict) or data.get("type") != "file":
            raise WorkflowError("The path does not match the requested GitHub directory or file")
        if data.get("encoding") != "base64" or data["size"] > 96_000:
            raise WorkflowError("The GitHub file is too large for role inspection")
        return {"revision": args.ref, "path": suffix, "sha": data["sha"],
                "text": base64.b64decode(data["content"]).decode("utf-8")}
    if args.number is None:
        if args.kind == "repository":
            data = gh_api(endpoint)
            return {key: data.get(key) for key in ("full_name", "html_url", "default_branch", "description")}
        fields = ("number", "html_url", "title", "state", "draft", "updated_at")
        endpoint += "/pulls" if args.kind == "pull" else "/issues"
        return [{key: item.get(key) for key in fields} for item in gh_api(endpoint + f"?state=all&per_page=30&page={args.page}")]
    if args.kind == "repository" or args.number < 1:
        raise WorkflowError("A positive issue or pull request number is required")
    if args.kind == "pull":
        url = f"https://github.com/{repository}/pull/{args.number}"
        data = json.loads(command(["gh", "pr", "view", url, "-R", repository, "--json",
                                   PR_FIELDS + ",title,body,comments,reviews"]))
        data["inline_comments"] = gh_api(endpoint + f"/pulls/{args.number}/comments?per_page=30&page={args.page}")
        return data
    return json.loads(command(["gh", "issue", "view", str(args.number), "-R", repository,
                               "--json", "url,title,body,state,comments,closedAt,stateReason"]))


def board_action(args):
    action = args.action
    if action == "list":
        options = ["--archived"] if args.archived else []
        if args.status:
            options.extend(("--status", args.status))
        return json.loads(kanban("list", "--json", *options))
    if action == "show":
        card = show(args.card)
        latest = max(card["runs"], key=lambda run: run["id"], default={})
        if latest:
            directory = hermes_home() / "kanban-workflow" / "cards" / policy()["board"] / args.card
            try:
                result = load(directory / "runs" / str(latest["id"]) / "result.json", {})
            except (OSError, ValueError):
                result = {"status": "blocked", "reason": "The saved launcher result is unreadable."}
            if result.get("status") == "blocked":
                card["launcher_failure"] = {"run_id": latest["id"], "reason": str(result.get("reason", ""))[:2000]}
                if recovery := result.get("session_recovery"):
                    card["launcher_failure"]["session_recovery"] = recovery
            if pending := pending_session_restart(directory, saved_thread(directory)):
                card["session_restart"] = pending
        return card
    if action == "attachments":
        return json.loads(kanban("attachments", "--json", "--", args.card))
    if action == "comment":
        kanban("comment", "--author", args.profile or "operator", "--", args.card, args.text)
        return show(args.card)["comments"][-1]
    if action == "link":
        kanban("link", "--", args.parent, args.card)
        return show(args.card)["parents"]
    if action == "assign":
        if show(args.card)["task"]["status"] == "running":
            raise WorkflowError("Wait for the current worker to settle before reassigning")
        kanban("assign", "--", args.card, args.assignee)
    elif action == "edit":
        fields = [f"--{name}={getattr(args, name)}" for name in ("title", "body", "priority")
                  if getattr(args, name) is not None]
        if not fields:
            raise WorkflowError("Supply the card fields to edit")
        kanban("edit", *fields, "--", args.card)
    elif action == "unblock":
        kanban("unblock", "--reason=" + args.reason, "--", args.card)
        if show(args.card)["task"]["title"].startswith(MARKER):
            args.action = "clear-escalation"
            escalate(args)
    elif action == "specify":
        kanban("specify", "--", args.card)
    elif action == "reopen-review":
        card = show(args.card)
        if card["task"]["status"] != "review":
            raise WorkflowError("Reopen requires a settled Review card")
        implementer = implementation_handoff(card).get("profile")
        if not implementer:
            raise WorkflowError("The card has no recorded implementer to resume")
        kanban("reopen-review", "--reason=" + args.reason, "--", args.card)
        task = show(args.card)["task"]
        if task["status"] not in {"ready", "todo"} or task["assignee"] != implementer:
            raise WorkflowError("Hermes did not restore the card to its implementer; verify routing before dispatch")
        return task
    else:
        kanban(action, "--", args.card, args.reason)
    return show(args.card)["task"]


def queue_evidence(args):
    from evidence_only import REQUEST_FILE, load_request, pin_request

    manifest = policy()
    if manifest.get("mode") == "repository":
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
            raise WorkflowError("Evidence-only dispatch requires a settled implementation card and saved worktree")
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


def restart_session(args):
    reason = PR_PATTERN.sub(r"\1#\2", " ".join(args.reason.split()))
    if not reason:
        raise WorkflowError("Give the diagnosed session problem and why a fresh session will help")
    scope = SimpleNamespace(card=args.card, board=policy()["board"])
    directory = card_dir(scope)
    with lock(directory / "run.lock", blocking=False) as lease:
        if lease is None:
            raise WorkflowError("Wait for the current card launcher to finish before restarting the session")
        card = show(args.card)
        task = card["task"]
        latest = max(card["runs"], key=lambda run: run["id"], default={})
        outcome = latest.get("outcome")
        if (not task.get("assignee") or task["assignee"] != latest.get("profile")
                or task.get("current_run_id") or task.get("claim_lock")
                or task["status"] not in {"blocked", "triage", "ready", "todo"}
                or outcome not in {"blocked", "crashed", "timed_out", "failed", "gave_up"}
                or not latest.get("ended_at")):
            raise WorkflowError("Session recovery requires a settled implementation card and its latest unsuccessful run")
        thread = saved_thread(directory)
        work = load(directory / "work.json", {})
        if not thread or not work or thread.get("cwd") != work.get("cwd"):
            raise WorkflowError("There is no saved session and matching checkout for this card")
        run = latest["id"]
        intake_run = work.get("run_id") or thread.get("run_id")
        if type(intake_run) is not int or not (directory / "runs" / str(intake_run) / "intake.json").is_file():
            raise WorkflowError("The saved intake needed to restart this session is unavailable")
        database = references_db(scope)
        pending = pending_session_restart(directory, thread)
        first_request = not pending or pending["run_id"] != run
        if first_request:
            save(directory / "runs" / str(run) / "previous-thread.json", thread)
            save(directory / SESSION_RESTART, {"thread_id": thread["thread_id"], "run_id": run,
                                               "intake_run_id": intake_run, "reason": reason})
        return {"status": "restart_pending", "card": args.card, "run_id": run, "profile": latest["profile"],
                "thread_id": thread["thread_id"], "database": str(database), "outcome": outcome,
                "reason": reason if first_request else pending["reason"], "first_request": first_request}


def publish_locked(args):
    from publication import publish_candidates

    manifest = policy()
    card = show(args.card)
    task = card["task"]
    if task["status"] not in {"blocked", "ready", "review"}:
        raise WorkflowError("Wait for the developer to park the candidate for publication")
    run = (implementation_handoff(card) if task["status"] == "review"
           else max(card["runs"], key=lambda item: item["id"], default={}))
    if (run.get("id") != args.run_id or not run.get("ended_at") or not run.get("profile")
            or (task["status"] != "review" and task["assignee"] != run["profile"])):
        raise WorkflowError("The requested publication is not from the latest settled developer run")
    directory = hermes_home() / "kanban-workflow" / "cards" / manifest["board"] / args.card
    result = load(directory / "runs" / str(args.run_id) / "result.json")
    if not result or result.get("status") not in {"awaiting_publication", "ready"}:
        raise WorkflowError("The launcher has no verified publication candidate for this run")
    metadata = result["metadata"]
    if card["task"]["status"] == "review":
        if (result["status"] != "ready" or not task.get("assignee") or task["assignee"] == run["profile"]
                or run.get("outcome") != "review_requested"
                or (run.get("metadata") or {}).get("pull_requests") != metadata.get("pull_requests")):
            raise WorkflowError("The existing Review handoff does not match the saved publication")
        return {"published": metadata["pull_requests"], "card": card["task"], "changed": False}
    reviewer = review_target(card, run["profile"])
    card_workspace = card["task"].get("workspace_path")
    if not card_workspace or Path(metadata["workspace"]).resolve() != Path(card_workspace).resolve():
        raise WorkflowError("The launcher result does not belong to this card workspace")
    root = Path(card_workspace).resolve()
    components = [component for component in metadata.get("components", []) if component.get("mode") == "pr"]
    for component in components:
        checkout = Path(component["checkout"])
        if not checkout.is_absolute() or not checkout.resolve().is_relative_to(root):
            raise WorkflowError(f"Component {component['name']} is outside the card workspace")
        repo_policy(manifest, component["target"])
        if (component.get("local_changes") or not SHA.fullmatch(component["head_sha"])
                or not SHA.fullmatch(component["base_sha"])):
            raise WorkflowError(f"Component {component['name']} has no complete clean candidate")
    if not components:
        raise WorkflowError("The handoff has no PR-bound components")
    pending = [component for component in components if not component.get("already_merged")]
    receipts = preserve_artifacts(
        kanban, hermes_home(), args.card, root, result.get("artifacts", []), evidence_directory(manifest, args.card))
    if result["status"] == "awaiting_publication":
        options = {}
        if any(component.get("stack_parent") for component in pending):
            from kanban import verified_stack_base

            def stack_verifier(component):
                received = verified_stack_base(
                    SimpleNamespace(card=args.card, board=manifest["board"]),
                    component["stack_parent"], component["target"],
                    merged=bool(component.get("stack_retargeted")),
                )
                if received != component.get("stack_base"):
                    raise WorkflowError("The live predecessor does not match the saved stack evidence")

            options["stack_verifier"] = stack_verifier
        published = publish_candidates(manifest, pending, args.card, metadata["title"], body=result.get("summary"),
                                       verification=result.get("verification"), **options) if pending else []
    else:
        published = metadata["pull_requests"]
    verified = json.loads(command(installed_command("handoff", args.card, args.run_id, "--board", manifest["board"])))
    if verified.get("status") != "ready":
        raise WorkflowError(verified.get("publication_problem")
                            or "Draft publication could not be verified against the launcher handoff")
    writeback = verified.get("references_writeback") or {}
    if writeback.get("status") != "verified":
        raise WorkflowError("Draft published; References writeback requires reconciliation: "
                            + str(writeback.get("reason") or "no verification receipt"))
    current = show(args.card)["task"]
    if current["status"] == "blocked":
        kanban("unblock", "--reason=Exact tested candidate verified on GitHub in draft", "--", args.card)
        current = show(args.card)["task"]
    if current["status"] == "ready" and current["assignee"] == run["profile"]:
        metadata = {**verified["metadata"], "artifact_receipts": receipts, "references_writeback": writeback}
        summary = verified.get("summary") or "Published and verified the exact tested candidate as draft."
        kanban("request-review", "--reviewer", reviewer, "--summary=" + summary,
               "--metadata=" + json.dumps(metadata), "--", args.card)
        current = show(args.card)["task"]
    if current["status"] != "review" or current["assignee"] != reviewer:
        raise WorkflowError("Draft verified but the board did not enter Review under the reviewer profile")
    return {"published": published, "card": current, "references_writeback": writeback,
            "changed": card["task"]["status"] != "review"}


def publish(args):
    with lock(hermes_home() / "kanban-workflow" / "dispatch.lock"):
        return publish_locked(args)


def repair_publication(args):
    from components import check_component_stack, check_components, save_verified_components
    from github_app import app_callback
    from kanban import (PUBLICATION_EVIDENCE, collect_verified_prs, publication_work, verified_stack_base,
                        writeback_references)
    from publication import publish_candidates

    manifest = policy()
    scope = SimpleNamespace(card=args.card, board=manifest["board"], run_id=args.run_id)
    directory = card_dir(scope)
    with lock(hermes_home() / "kanban-workflow" / "dispatch.lock"), lock(directory / "run.lock", blocking=False) as lease:
        if lease is None:
            raise WorkflowError("Wait for the current card launcher to finish")
        card = show(args.card)
        task = card["task"]
        latest = max(card["runs"], key=lambda run: run["id"], default={})
        if (task["status"] == "review"
                and (implementation_handoff(card).get("metadata") or {}).get("publication_repair_run") == args.run_id):
            return {"status": "review", "card": task, "changed": False}
        if (task["status"] not in {"triage", "blocked", "todo", "ready"} or not task.get("assignee")
                or task.get("current_run_id") or task.get("claim_lock") or latest.get("profile") != task["assignee"]
                or latest.get("id") != args.run_id or not latest.get("ended_at")):
            raise WorkflowError("Repair requires the latest settled implementation run on this card")

        reviewer = review_target(card, latest["profile"])
        run_dir = directory / "runs" / str(args.run_id)
        result_path = run_dir / "result.json"
        final = load(result_path, {})
        receipt = load(run_dir / PUBLICATION_EVIDENCE)
        if receipt is None and final.get("status") in {"ready", "awaiting_publication"}:
            receipt = final
        if not receipt or not (receipt.get("verification") or "").strip():
            raise WorkflowError("No saved exact-head test receipt. Collect test evidence for the published head from the implementation run")
        work = publication_work(scope, directory, receipt)
        if not task.get("workspace_path") or Path(task["workspace_path"]).resolve() != Path(work["cwd"]):
            raise WorkflowError("The saved candidate no longer matches the card workspace")
        checked = check_components(work, {}, expected=receipt["metadata"]["components"])
        pending = [component for component in checked if component["mode"] == "pr" and not component.get("already_merged")]
        if not pending or any(not component.get("pr_url") for component in pending):
            raise WorkflowError("Repair requires the exact tested heads to already be published to their saved drafts")

        def verify_stack(component):
            check_component_stack(component, lambda *pos, **kw: verified_stack_base(scope, *pos, **kw))

        with app_callback():
            publish_candidates(manifest, pending, args.card, receipt["metadata"]["title"],
                               body=receipt.get("summary"), verification=receipt["verification"],
                               stack_verifier=verify_stack, update_only=True)
        checked = check_components(work, {}, expected=checked)
        metadata = {**receipt["metadata"], "components": checked, "publication_repair_run": args.run_id}
        collect_verified_prs(metadata)
        paths = list(dict.fromkeys([*receipt.get("artifacts", []), *final.get("artifacts", [])]))
        metadata["artifact_receipts"] = preserve_artifacts(
            kanban, hermes_home(), args.card, Path(work["cwd"]), paths, evidence_directory(manifest, args.card))
        recovered = {**final, **receipt, "status": "ready", "metadata": metadata, "artifacts": paths}
        recovered.pop("reason", None)
        recovered = writeback_references(scope, recovered, initial=False)
        save(result_path, recovered)
        if recovered.get("references_writeback", {}).get("status") != "verified":
            raise WorkflowError("Draft evidence verified but Kanban References still require reconciliation")
        save(directory / "work.json", save_verified_components(work, checked))
        return {"status": "repair_review_pending", "card": args.card, "run_id": args.run_id,
                "profile": latest["profile"], "reviewer": reviewer,
                "database": str(references_db(scope)), "metadata": metadata,
                "summary": receipt.get("summary") or "Recovered the exact-head publication evidence."}


def private_role_directory(home, root):
    temporary_root = (home / "cache" / "scratch").resolve()
    if (not temporary_root.is_relative_to(home) or temporary_root.is_relative_to(root)
            or any((path / ".git").exists() for path in (temporary_root, *temporary_root.parents))):
        raise WorkflowError("The scheduled role requires an isolated working directory outside Git checkouts")
    temporary_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(prefix="hermes-role-context-", dir=temporary_root)


def fresh_role_chat(role, context, instructions, env, *, toolsets, timeout=900):
    argv = ["hermes", "-p", role, "chat", "--in", str(context)]
    if toolsets is not None:
        argv.extend(["--toolsets", toolsets])
    argv.extend(["--oneshot", "--format", "stream-json", "-q", instructions])
    try:
        output = command(argv, cwd=context, env={**env, "TERMINAL_CWD": str(context)}, timeout=timeout)
    except WorkflowError as error:
        if str(error).partition("\n")[0] == "hermes: Error: invalid_params":
            raise WorkflowError(
                f"Hermes rejected the {role} session parameters for managed toolsets {toolsets}. "
                "Check the deployment gateway log for the rejected field. If it reports an unknown "
                "workflow toolset after an update, restart the deployment gateway after active turns settle, "
                "then retry the job. The runner did not retry with a different toolset."
            ) from error
        raise
    final = None
    for line in output.splitlines():
        if line.startswith("{"):
            event = json.loads(line)
            if event.get("type") == "result":
                final = event
    if not final or final.get("exit_code") != 0 or not str(final.get("text") or "").strip():
        raise WorkflowError(f"The {role} session returned no completed result")
    return final["text"].strip() + "\n"


def workflow_code():
    directory = Path(__file__).resolve().parent
    return directory if (directory / "cron.yaml").is_file() else directory / "code"


def default_cron_prompt(filename):
    return (workflow_code() / "cron-prompts" / filename).read_text(encoding="utf-8")


def refresh_memory():
    from project import environment

    home = hermes_home()
    root = workspace()
    if workprompt_repository() is None:
        raise WorkflowError("No project workflow repository is registered for memory review")
    env = {**environment(root, home=home), "HERMES_ENABLE_PROJECT_PLUGINS": "0"}
    for name in ("HERMES_PROFILE", "HERMES_PROFILE_NAME"):
        env.pop(name, None)
    instructions = default_cron_prompt("memory.md")
    results = {}
    with lock(home / "kanban-workflow" / "memory-refresh.lock", blocking=False) as lease:
        if lease is None:
            raise WorkflowError("A project memory review is already active")
        for role in installed_profile_names(home):
            try:
                with private_role_directory(home, root) as directory:
                    summary = fresh_role_chat(role, Path(directory), instructions, env,
                                              toolsets=f"skills,{MEMORY_TOOLSET}", timeout=300)
                results[role] = {"status": "completed", "summary": summary.strip()}
            except (WorkflowError, OSError, ValueError) as error:
                results[role] = {"status": "blocked", "summary": str(error)}
    return results


def scheduled_run(role, prompt, *, toolsets=ROLE_TOOLSETS):
    role = profile_name(role)
    home = hermes_home()
    root = workspace()
    from project import approved_ref, environment

    locks = home / "kanban-workflow" / "schedule-locks"
    locks.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock(locks / f"{role}.lock", blocking=False) as lease:
        if lease is None:
            raise WorkflowError(f"A {role} run is already active")
        manifest, revision = policy_and_revision()
        if manifest.get("mode") != "repository":
            if github_repo(git(root, "remote", "get-url", "origin")) != github_repo(
                manifest["workspace"].get("source_url", manifest["workspace"]["url"])
            ):
                raise WorkflowError("The workspace origin does not match the approved GitHub repository")
            ref = approved_ref(root)
            branch = ref.removeprefix("refs/remotes/origin/")
            with lock(home / "kanban-workflow" / "project-fetch.lock"):
                git(root, "fetch", "--no-tags", "--no-recurse-submodules", "origin",
                    f"refs/heads/{branch}:{ref}")
                manifest, revision = policy_and_revision()
        env = {**environment(root, home=home), "HERMES_ENABLE_PROJECT_PLUGINS": "0"}
        for name in ("HERMES_PROFILE", "HERMES_PROFILE_NAME"):
            env.pop(name, None)
        task = f"Kanban board: {manifest['board']}\nProject checkout: {root}\nProject revision: {revision}\n\n{prompt}"
        with private_role_directory(home, root) as directory:
            content = fresh_role_chat(role, Path(directory), task, env, toolsets=toolsets)
        return {"status": "reconciled", "summary": content}


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("Provide a positive number")
    return number


def role_document(args):
    if args.profile is None:
        raise WorkflowError("Select a Hermes profile for the project document operation")
    memory = args.action.startswith("memory-")
    if args.action.endswith("-read"):
        snapshot = workprompt_snapshot(args.profile, include_logs=memory)
        if not memory:
            guidance = f"Default review target for new work: {configured_review_target()}."
            snapshot["context"] = "\n\n".join(filter(None, (workprompt_context(snapshot), guidance)))
        if snapshot["status"] == "ready":
            stored_memory = snapshot.pop("memory")
            if memory:
                snapshot.pop("text")
                snapshot.update(stored_memory)
        return snapshot
    data = json.load(sys.stdin)
    if not isinstance(data, dict) or set(data) != {"facts", "escalations", "expected_revision"}:
        raise WorkflowError("Supply the document changes and the revision returned by read")
    revision = data["expected_revision"]
    if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", revision):
        raise WorkflowError("Supply the full revision returned by read")
    repository = workprompt_repository()
    if repository is None:
        raise WorkflowError("No project workflow prompts repository is registered")
    from workprompts import edit_memory

    commit = edit_memory(repository, args.profile, expected_commit=revision,
                         facts=data["facts"], escalations=data["escalations"])
    return {"status": "committed", "profile": args.profile, "revision": commit}


def parser():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--profile", "--role", type=profile_name, help="Hermes profile invoking this operation")
    sub = cli.add_subparsers(dest="action", required=True)
    for action in sorted(BOARD_ACTIONS | PROJECT_DOCUMENT_ACTIONS
                         | {"run", "refresh-memory", "finish-review"}):
        p = sub.add_parser(action, allow_abbrev=False)
        if action in {"show", "attachments", "comment", "assign", "edit", "link", "specify", "promote",
                      "schedule", "unblock", "reopen-review", "escalate", "clear-escalation", "publish", "ready",
                      "draft", "retarget", "merge", "rework-conflict", "archive", "restart-session", "resume-stack",
                      "finish-review", "evidence-only", "repair-publication"}:
            p.add_argument("card", type=card_id)
        if action == "list":
            p.add_argument("--archived", action="store_true")
            p.add_argument("--status", choices=("triage", "todo", "ready", "running", "blocked", "scheduled",
                                                "review", "done", "archived"))
        elif action == "document":
            p.add_argument("path")
        elif action == "github":
            p.add_argument("repository")
            p.add_argument("kind", choices=("repository", "issue", "pull", "revision", "tree", "file"))
            p.add_argument("number", nargs="?", type=positive)
            p.add_argument("--page", type=positive, default=1)
            p.add_argument("--ref")
            p.add_argument("--path")
        elif action == "comment":
            p.add_argument("text")
        elif action == "assign":
            p.add_argument("assignee", type=profile_name)
        elif action == "edit":
            p.add_argument("--title")
            p.add_argument("--body")
            p.add_argument("--priority", type=int)
        elif action == "link":
            p.add_argument("parent", type=card_id)
        elif action in {"promote", "schedule", "unblock", "reopen-review", "restart-session"}:
            p.add_argument("reason")
        elif action == "escalate":
            p.add_argument("question")
            p.add_argument("recommendation")
            p.add_argument("after_reply")
        elif action in {"publish", "finish-review", "repair-publication"}:
            p.add_argument("run_id", type=positive)
        elif action == "evidence-only":
            p.add_argument("url")
            p.add_argument("head")
        elif action in {"ready", "draft", "retarget", "merge", "rework-conflict"}:
            p.add_argument("url")
            if action == "merge":
                p.add_argument("--method", choices=("merge", "squash", "rebase"), required=True)
        elif action == "create":
            p.add_argument("title")
            p.add_argument("--body", required=True)
            p.add_argument("--key", required=True)
            p.add_argument("--priority", type=int, default=0)
            p.add_argument("--parent", action="append", default=[], type=card_id)
        elif action == "run":
            p.add_argument("target_profile", type=profile_name)
            p.add_argument("--prompt", help="Run this prompt instead of the first configured board prompt")
    return cli


def perform(args):
    action = args.action
    if action in PROJECT_DOCUMENT_ACTIONS:
        return role_document(args)
    if action == "finish-review":
        return finish_review(args)
    if action == "project":
        manifest, revision = policy_and_revision()
        return {"revision": revision, "manifest": manifest}
    if action == "document":
        return project_document(args)
    if action == "github":
        return github(args)
    if action == "create":
        return create(args)
    if action in {"escalate", "clear-escalation"}:
        return escalate(args)
    if action == "dispatch":
        return dispatcher()
    if action == "evidence-only":
        return queue_evidence(args)
    if action == "publish":
        return publish(args)
    if action == "repair-publication":
        return repair_publication(args)
    if action == "restart-session":
        return restart_session(args)
    if action == "resume-stack":
        return resume_stack(args)
    if action == "rework-conflict":
        return conflict_handoff(args)
    if action in {"ready", "merge", "archive"}:
        return release(args)
    if action == "draft":
        return return_to_draft(args)
    if action == "retarget":
        return retarget_draft(args)
    if action == "run":
        if args.prompt is not None:
            return scheduled_run(args.target_profile, args.prompt)
        from proxy_cron import effective_jobs

        jobs = effective_jobs(workflow_code(), workprompt_repository())
        for job in jobs.values():
            if job["enabled"]:
                for element in job["elements"].values():
                    if (element["enabled"] and element["profile"] == args.target_profile
                            and (element["toolsets"] is None or "kanban" in element["toolsets"].split(","))):
                        return scheduled_run(args.target_profile, element["prompt"], toolsets=element["toolsets"])
        raise WorkflowError("Supply --prompt or configure a scheduled board prompt for this profile")
    if action == "refresh-memory":
        return refresh_memory()
    return board_action(args)


def main():
    args = parser().parse_args()
    home = hermes_home()
    os.environ.update(HERMES_HOME=str(home), HERMES_KANBAN_HOME=str(home))
    try:
        result = perform(args)
        if args.action == "run":
            print(result["summary"].rstrip())
        elif args.action == "refresh-memory":
            for role, review in result.items():
                print(f"{role} ({review['status']}) | {review['summary']}")
            return int(any(review["status"] == "blocked" for review in result.values()))
        else:
            emit(result)
    except (WorkflowError, ValueError, OSError, KeyError, RuntimeError, WebSocketException, sqlite3.Error) as exc:
        emit({"status": "blocked", "reason": str(exc)})
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
