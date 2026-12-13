"""Continue a specifically authorized archived Field Service handoff."""
# Copyright (c) 2026

from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from codex_session import WorkflowError
from deployment import configured_board, source_checkout
from field_service_settings import PROFILE
from kanban import board_event, board_write, card_dir, hermes_home, lock, references_db
from profile_names import installed_profile_names
from project_policy import project_repositories
from references import has_link, markdown_lines
from repository import github_repo
from roles import MARKER, implementation_handoff
from template_update import INSTALLED_REF, PENDING_REF, UPSTREAM_KEY, ancestor, git, revision
from worker_contract import card_links, replace_card_links


PAIR = re.compile(r"field-service-merge:([0-9a-f]{40}):([0-9a-f]{40})")
SHA = re.compile(r"[0-9a-f]{40}")
PR_LINK = re.compile(r"https://github\.com/[^/\s]+/[^/\s]+/pull/\d+", re.I)
EVENT = "field_service_continuation"
REVIEW_RECEIPT = "field_service_local_review"
FOLLOWUP_MARKER = re.compile(r"<!-- hermes-field-service-continuation-issue #([1-9][0-9]*) -->")
HISTORICAL_FOLLOWUP = re.compile(r"\bThe separate archived-continuation defect now has its own scope in #([1-9][0-9]*)\.")


def rows(db, table, card):
    return [dict(row) for row in db.execute(
        f"SELECT * FROM {table} WHERE task_id = ? ORDER BY id", (card,),
    )]


def task(db, card):
    row = db.execute("SELECT * FROM tasks WHERE id = ?", (card,)).fetchone()
    if row is None:
        raise WorkflowError(f"Card {card} is unavailable on the configured board")
    return dict(row)


def active(card):
    return any(card[key] is not None for key in ("claim_lock", "claim_expires", "current_run_id", "worker_pid"))


def payload(row, field):
    value = json.loads(row[field] or "null")
    if value is not None and not isinstance(value, dict):
        raise WorkflowError(f"The board has ambiguous {field} evidence")
    return value or {}


def reviewed_bundle(args, review, completion, events, attachments):
    receipt = review["metadata"].get(REVIEW_RECEIPT)
    if not isinstance(receipt, dict) or type(receipt.get("attachment_id")) is not int or receipt != {
        "attachment_id": args.bundle, "sha256": args.bundle_sha256, "candidate": args.candidate,
    }:
        raise WorkflowError("The independent review receipt must bind this candidate, bundle attachment ID and SHA-256")
    bundle = next((row for row in attachments if row["id"] == args.bundle), None)
    if bundle is None:
        raise WorkflowError("The original card is missing the reviewed bundle attachment")
    attached = [event for event in events if event["kind"] == "attached"
                and event["created_at"] == bundle["created_at"]
                and event["payload"].get("filename") == bundle["filename"]
                and event["payload"].get("size") == bundle["size"]
                and event["payload"].get("by") == bundle["uploaded_by"]]
    if len(attached) != 1 or attached[0]["id"] >= completion["id"]:
        raise WorkflowError("The reviewed bundle must have an unambiguous attachment event before the verdict")
    return bundle


def read_board(db, args):
    original, alert = task(db, args.card), task(db, args.alert)
    match = PAIR.fullmatch(alert["idempotency_key"] or "")
    if (args.card == args.alert or alert["created_by"] != PROFILE or match is None
            or alert["completion_contract"] != "local-only" or active(alert)
            or alert["status"] not in {"triage", "archived"}
            or f"Local commit `{match[1]}` and incoming commit `{match[2]}` conflict." not in (alert["body"] or "")):
        raise WorkflowError("Use a settled Field Service alert with its original conflict identity")
    local, upstream = match.groups()
    events = rows(db, "task_events", args.card)
    for event in events:
        event["payload"] = payload(event, "payload")
    prior = [payload(row, "payload") for row in db.execute(
        "SELECT payload FROM task_events WHERE kind = ?", (EVENT,),
    )]
    if any((item.get("local"), item.get("upstream")) == (local, upstream) for item in prior):
        raise WorkflowError("This conflict pair already has a continuation on the original card")
    if original["status"] != "archived" or active(original):
        raise WorkflowError("The original card must be Archived without an active claim")
    if (original["title"].startswith(MARKER) or original["block_kind"] or original["scheduled_until"] is not None):
        raise WorkflowError("The original card has a hold or schedule")
    body = original["body"] or ""
    links = card_links(body)
    runs = rows(db, "task_runs", args.card)
    for run in runs:
        run["metadata"] = payload(run, "metadata")
    if (original["workspace_kind"] != "scratch" or original["completion_contract"] != "local-only"
            or links["pull_requests"] or PR_LINK.search(body) or any(
                run["metadata"].get(key) for run in runs
                for key in ("pull_requests", "approved_prs", "pr_url", "head_sha", "stack_parent")
            )):
        raise WorkflowError("This continuation is restricted to local-only scratch handoffs without PR delivery")
    last_continuation = next((event["payload"] for event in reversed(events) if event["kind"] == EVENT), {})
    incident = last_continuation.get("incident_issue")
    if incident:
        expected_issues = {incident, last_continuation["decision_issue"]}
    elif len(links["issues"]) == 1:
        incident = links["issues"][0]
        expected_issues = {incident}
    else:
        expected_issues = set()
    if set(links["issues"]) != expected_issues:
        raise WorkflowError("The original card must link one unambiguous incident issue")
    if any(item["ended_at"] is None for item in runs):
        raise WorkflowError("A prior run on the original card is still open")
    route = next((event for event in reversed(events) if event["kind"] == "review_requested"), {})
    completion = next((event for event in reversed(events) if event["kind"] == "completed"), {})
    archive = next((event for event in reversed(events) if event["kind"] == "archived"), {})
    handoff = implementation_handoff({"events": events, "runs": runs})
    review = runs[-1] if runs else {}
    implementer, reviewer = handoff.get("profile"), review.get("profile")
    builds = [event for event in events if event["kind"] == "claimed" and event["run_id"] == handoff.get("id")]
    claims = [event for event in events if event["kind"] == "claimed" and event["run_id"] == args.review_run]
    if (not implementer or not reviewer or implementer == reviewer or original["assignee"] not in {implementer, reviewer}
            or route.get("run_id") != handoff["id"] or len(builds) != 1
            or builds[0]["payload"].get("source_status") not in {None, "ready"}
            or (route["payload"].get("implementer"), route["payload"].get("reviewer")) != (implementer, reviewer)
            or review.get("id") != args.review_run or review.get("outcome") != "completed"
            or completion.get("run_id") != args.review_run or len(claims) != 1
            or claims[0]["payload"].get("source_status") != "review" or not archive
            or not builds[0]["id"] < route["id"] < claims[0]["id"] < completion["id"] < archive["id"]
            or any(event["id"] > completion["id"] and event["kind"] in {
                EVENT, "status", "review_reopened", "blocked", "changes_requested", "promoted_manual",
            } for event in events)):
        raise WorkflowError("The archived handoff lacks a current, independent local verdict with recorded ownership")
    attachments = rows(db, "task_attachments", args.card)
    bundle = reviewed_bundle(args, review, completion, events, attachments)
    if db.execute(
        """WITH RECURSIVE descendants(id) AS (
               SELECT child_id FROM task_links WHERE parent_id = ?
               UNION
               SELECT links.child_id FROM task_links links JOIN descendants ON links.parent_id = descendants.id
           )
           SELECT 1 FROM tasks JOIN descendants USING (id)
           WHERE status IN ('ready', 'running', 'review', 'done') LIMIT 1""", (args.card,),
    ).fetchone():
        raise WorkflowError("Continuing would retract an already released dependent card")
    waits = db.execute(
        "SELECT 1 FROM task_links JOIN tasks ON tasks.id = task_links.parent_id "
        "WHERE task_links.child_id = ? AND tasks.status NOT IN ('done', 'archived') LIMIT 1", (args.card,),
    ).fetchone()
    return {
        "original": original, "alert": alert, "events": events, "runs": runs, "attachments": attachments,
        "bundle": bundle, "incident_issue": incident, "links": links, "implementer": implementer, "reviewer": reviewer,
        "local": local, "upstream": upstream, "status": "todo" if waits else "ready",
    }


def read_snapshot(database, args):
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        return read_board(db, args)


def issue_disposition(url, gh_api):
    endpoint = f"repos/{url.removeprefix('https://github.com/')}"
    issue = gh_api(endpoint)
    if issue.get("pull_request") or (issue.get("html_url") or "").lower() != url:
        raise WorkflowError("GitHub must confirm the exact incident or continuation issue")
    comments = gh_api(f"{endpoint}/comments", paginate=True)
    return issue, comments[-1] if comments else {}


def designated_followups(body):
    numbers = set()
    for _, _, line in markdown_lines(body)[0]:
        if match := FOLLOWUP_MARKER.fullmatch(line):
            numbers.add(match[1])
        elif not line.lstrip().startswith(">"):
            visible = re.sub(r"(`+).*?\1", "", line)
            numbers.update(HISTORICAL_FOLLOWUP.findall(visible))
    return numbers


def check_disposition(args, evidence, gh_api, *, operator):
    incident = evidence["incident_issue"]
    repository_url, incident_number = incident.rsplit("/issues/", 1)
    issue, latest = issue_disposition(incident, gh_api)
    historical = None
    decision_url = incident
    if args.decision_issue and str(args.decision_issue) != incident_number:
        number = str(args.decision_issue)
        if issue.get("state") != "closed" or designated_followups(latest.get("body") or "") != {number}:
            raise WorkflowError("The closed incident's latest disposition must designate this continuation issue")
        historical = (issue.get("updated_at"), latest)
        decision_url = f"{repository_url}/issues/{number}"
        issue, latest = issue_disposition(decision_url, gh_api)
        body = issue.get("body") or ""
        if not (has_link(body, incident) or any(
            not line.lstrip().startswith(">") and re.search(
                rf"(?:^|[\s(])#{incident_number}(?=$|[\s.,;)])", re.sub(r"(`+).*?\1", "", line),
            )
            for _, _, line in markdown_lines(body)[0]
        )):
            raise WorkflowError("The continuation issue must link back to the original incident")
    marker = (f"<!-- hermes-field-service-continue {args.card} {args.alert} {args.review_run} "
              f"{args.bundle} {args.bundle_sha256} {args.candidate} {evidence['local']} {evidence['upstream']} -->")
    if (issue.get("state") != "open"
            or latest.get("id") != args.decision
            or [line for _, _, line in markdown_lines(latest.get("body") or "")[0]].count(marker) != 1):
        raise WorkflowError("The latest incident disposition must explicitly authorize this exact continuation")
    author = latest.get("user") or {}
    if (author.get("type") != "User" or (author.get("login") or "").casefold() != operator.casefold()
            or latest.get("performed_via_github_app")):
        raise WorkflowError("The latest continuation authorization must come from the configured project operator")
    return decision_url, (historical, issue.get("updated_at"), latest)


def continuation_operator(home):
    operator = project_repositories(home).get("operator")
    if not operator:
        raise WorkflowError("Configure the project's GitHub operator in repositories.yaml to authorize continuations")
    return operator


def installed_source(home, local):
    source = source_checkout(home)
    if revision(source, INSTALLED_REF) != local or revision(source) != local or revision(source, PENDING_REF):
        raise WorkflowError("The current installed source no longer matches the conflict alert")
    saved = git(source, "config", "--local", "--get", UPSTREAM_KEY, check=False)
    if saved.returncode:
        raise WorkflowError("The installed source has no recorded upstream settings")
    settings = payload({"settings": saved.stdout}, "settings")
    branch, remote = settings.get("source"), settings.get("remote")
    if (not isinstance(branch, str) or not branch.startswith("refs/heads/")
            or not isinstance(remote, str) or not remote or remote.startswith("-")
            or git(source, "check-ref-format", branch, check=False).returncode):
        raise WorkflowError("The installed source has no valid recorded upstream branch")
    urls = git(source, "config", "--local", "--get-all", f"remote.{remote}.url", check=False).stdout.splitlines()
    if len(urls) != 1:
        raise WorkflowError("The installed source must have one recorded upstream URL")
    repository = github_repo(urls[0])
    return f"https://github.com/{repository}.git", branch


def check_bundle(home, bundle, expected, fingerprint):
    stored = Path(bundle["stored_path"])
    if (stored.is_symlink() or not stored.resolve().is_relative_to(home)
            or not stored.is_file() or fingerprint(stored) != (expected, bundle["size"])):
        raise WorkflowError("The reviewed bundle attachment is unavailable or has changed")
    return stored


def replay(args, evidence, stored, origin, fingerprint):
    with TemporaryDirectory(prefix="field-service-continuation-") as directory:
        checkout = Path(directory)
        bundle = checkout / "reviewed.bundle"
        shutil.copyfile(stored, bundle)
        if fingerprint(bundle) != (args.bundle_sha256, evidence["bundle"]["size"]):
            raise WorkflowError("The reviewed bundle changed during the conflict replay")
        git(checkout, "init", "--bare", "--template=")
        git(checkout, "fetch", "--no-tags", *origin)
        upstream = evidence["upstream"]
        if revision(checkout, "FETCH_HEAD") != upstream:
            raise WorkflowError("The current upstream branch no longer matches the conflict alert")
        heads = git(checkout, "bundle", "list-heads", str(bundle)).stdout.splitlines()
        if not any(line.split()[0] == args.candidate for line in heads):
            raise WorkflowError("The reviewed bundle does not advertise the recorded candidate")
        git(checkout, "fetch", "--no-tags", str(bundle), args.candidate)
        parents = git(checkout, "show", "-s", "--format=%P", args.candidate).stdout.split()
        local = evidence["local"]
        if len(parents) != 2 or parents[0] != local or parents[1] == upstream or not ancestor(checkout, parents[1], upstream):
            raise WorkflowError("The alert does not extend the reviewed handoff's upstream for the same installed source")
        result = git(checkout, "merge-tree", "--write-tree", local, upstream, check=False)
        if result.returncode != 1:
            detail = result.stderr.strip() or f"git merge-tree exited {result.returncode}"
            raise WorkflowError(f"The current installed source and upstream must still conflict ({detail})")
        return parents[1]


def continue_conflict(args, *, fingerprint, gh_api):
    if (min(args.review_run, args.decision, args.bundle) < 1 or (args.decision_issue is not None and args.decision_issue < 1)
            or not SHA.fullmatch(args.candidate)
            or not re.fullmatch(r"[0-9a-f]{64}", args.bundle_sha256)):
        raise WorkflowError("Use positive record IDs and full lowercase commit and bundle hashes")
    if os.environ.get("HERMES_KANBAN_TASK") or os.environ.get("HERMES_DELEGATED_CHILD_CONTEXT"):
        raise WorkflowError("The continuation requires the Coordinator's project host session")
    home = hermes_home().resolve()
    scope = SimpleNamespace(card=args.card, board=configured_board(home))
    database = references_db(scope)
    evidence = read_snapshot(database, args)
    profiles = installed_profile_names(home)
    if {evidence["implementer"], evidence["reviewer"]} - set(profiles):
        raise WorkflowError("The recorded Developer and independent Reviewer must both be installed")
    operator = continuation_operator(home)
    decision_url, disposition = check_disposition(args, evidence, gh_api, operator=operator)
    try:
        origin = installed_source(home, evidence["local"])
        stored = check_bundle(home, evidence["bundle"], args.bundle_sha256, fingerprint)
        previous = replay(args, evidence, stored, origin, fingerprint)
        live = git(source_checkout(home), "ls-remote", "--refs", *origin).stdout.split()
        if live != [evidence["upstream"], origin[1]]:
            raise WorkflowError("The upstream branch changed during verification")
    except subprocess.CalledProcessError as error:
        raise WorkflowError(f"{' '.join(error.cmd)}: {error.stderr.strip()}") from error
    if (continuation_operator(home) != operator
            or check_disposition(args, evidence, gh_api, operator=operator) != (decision_url, disposition)):
        raise WorkflowError("The incident disposition changed during verification")
    receipt = {
        "card": args.card, "alert": args.alert, "decision": args.decision,
        "review_run": args.review_run, "bundle": args.bundle, "bundle_sha256": args.bundle_sha256,
        "candidate": args.candidate, "previous_upstream": previous,
        "incident_issue": evidence["incident_issue"], "decision_issue": decision_url, "decision_operator": operator,
        **{key: evidence[key] for key in ("implementer", "reviewer", "local", "upstream")},
    }
    if not args.apply:
        return {**receipt, "status": "verified", "landing_status": evidence["status"]}

    directory = card_dir(scope)
    # Serialize same-card requests before either worker admission or SQLite.
    # A retry checks the committed receipt even if the new worker now holds run.lock.
    with lock(directory / "field-service-continuation.lock"):
        if read_snapshot(database, args) != evidence:
            raise WorkflowError("The card, incident alert or review evidence changed before continuation")
        with lock(directory / "run.lock", blocking=False) as lease:
            if lease is None:
                raise WorkflowError("The original card launcher is active")
            with board_write(database) as db:
                if read_board(db, args) != evidence:
                    raise WorkflowError("The card, incident alert or review evidence changed before continuation")
                if continuation_operator(home) != operator or installed_source(home, evidence["local"]) != origin:
                    raise WorkflowError("The project operator or installed source changed during verification")
                check_bundle(home, evidence["bundle"], args.bundle_sha256, fingerprint)
                status = evidence["status"]
                links = evidence["links"]
                issues = list(dict.fromkeys([receipt["incident_issue"], receipt["decision_issue"]]))
                body = replace_card_links(evidence["original"]["body"], links, {**links, "issues": issues})
                db.execute(
                    "UPDATE tasks SET status = ?, assignee = ?, completed_at = NULL, body = ? WHERE id = ?",
                    (status, evidence["implementer"], body, args.card),
                )
                board_event(db, args.card, EVENT, receipt)
                board_event(db, args.card, "review_reopened", {
                    "status": status, "implementer": evidence["implementer"],
                })
    return {**receipt, "status": status}
