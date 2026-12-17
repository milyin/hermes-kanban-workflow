#!/usr/bin/env python3
"""Run the named worker for a dispatched Hermes card or open its saved session."""

import argparse
from contextlib import ExitStack, closing, contextmanager
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import sqlite3
import stat
import subprocess
import sys
import time
import unicodedata
from urllib.parse import quote
from uuid import UUID, uuid4

from websockets.exceptions import WebSocketException

from card_settings import read_card_settings
from codex_runner import (attach_live, card_scratch_workspace, codex_env, files_for_run,
                          prepare_reported_workspace, saved_app_work, wait_for_handoff, worker_sandbox_policy)
from codex_session import Cancelled, PUBLICATION_INSTRUCTIONS, RpcTimeout, WorkflowError, app_server
from copilot_runner import (COPILOT_VIEW, LOGIN_TOKEN, copilot_display_text, copilot_token, credential_values,
                            discard_copilot_session, isolated_environment, read_history, resume_copilot, run_copilot)
from deployment import board_database
from github_app import configured
from github_signature import signing_instructions
from handoff_evidence import (EvidencePending, FIXTURE_BUSY, REPORT_PENDING, STACK_REVIEW_ACCEPTED,
                              published_review, report_instructions, verify_reports)
from host_admission import HostResourcePressure, PRESSURE_STATUS, admit_startup, managed_run
from kanban import (COMMIT, SESSION_RESTART, SOURCE, board_event, board_write, card_dir, emit,
                    defer_worker_start, hermes_env, hermes_home, load, lock, pending_session_restart, project_manifest,
                    read_card_data, references_db, reported_pr_links, save, saved_thread, write_file)
from profile_github import codex_environment, repository_for_url, scratch_repository
from profile_history import begin, finish
from profile_names import profile_name
from references import reference_url, remove_legacy_pr_entries
from repository import (PR_PATTERN, branch_tip, command, git, github_repo, head_repository, read_pr, verify_draft,
                        verify_worker_checkout)
from roles import hold_card, implementation_handoff, review_target
from worker_contract import (ResultFormatFailure, WorkerBudget, WorkerDeadline, card_links, correct_result,
                             long_running_threshold, parse_result, replace_card_links, result_schema, worker_limits)
from worker_progress import ProcessActivity, TurnProgress
from worker_sandbox import DEFAULT_POLICY, PRIVATE_PATHS, launch_configuration
from worker_settings import approved_unsafe, launch_options, read_worker, worker_launch
from workprompts import recorded_repository


COPILOT_HISTORY = "copilot-events.jsonl"
COPILOT_RUN = "copilot-run.json"
OPERATOR_HOLD = "Operator joined the worker session. Return the card to Ready after updating the linked scope."
SUCCESSFUL_HANDOFFS = ("ready", "approved", "changes_requested")
HANDOFF_OUTCOMES = {"ready": "review_requested", "approved": "completed",
                    "changes_requested": "changes_requested", "blocked": "blocked"}


class OperatorIntervened(Exception):
    """The operator took control before the named worker could hand off."""


def worker_directory(card, worker):
    return card / "workers" / profile_name(worker)


def require_dispatch(args):
    pinned = (os.environ.get("HERMES_KANBAN_TASK"), os.environ.get("HERMES_KANBAN_BOARD"),
              os.environ.get("HERMES_KANBAN_RUN_ID"))
    if os.environ.get("HERMES_DELEGATED_CHILD_CONTEXT"):
        raise WorkflowError("Run the worker from its dispatched Kanban profile, not a delegated child")
    fields = ("card", "board", "run")
    expected = (args.card, args.board, str(args.run_id))
    mismatches = [f"{name} {'missing' if not actual else 'mismatched'}"
                  for name, actual, wanted in zip(fields, pinned, expected) if actual != wanted]
    if mismatches:
        raise WorkflowError("Run the worker from its dispatched Kanban profile: " + ", ".join(mismatches))


def active_card(args):
    show = read_card_data(args)
    task = show["task"]
    active = [run for run in show["runs"] if run["status"] == "running"]
    if (task["id"] != args.card or task["status"] != "running" or task["assignee"] != args.worker
            or task.get("current_run_id") not in (None, args.run_id) or len(active) != 1
            or active[0]["id"] != args.run_id or active[0]["profile"] != args.worker):
        raise WorkflowError("The card now belongs to a different Kanban run or worker")
    role = claimed_role(show, args.run_id)
    if role is None:
        raise WorkflowError("The active run has no Kanban claim event")
    return show, role


def claimed_role(show, run_id):
    claim = next((event for event in show["events"] if event["kind"] == "claimed"
                  and event["run_id"] == run_id), None)
    if claim is not None:
        return "reviewer" if (claim.get("payload") or {}).get("source_status") == "review" else "developer"


def worker_prompt_paths(role):
    prompts = SOURCE / "worker-prompts"
    if not prompts.is_dir():
        prompts = SOURCE / "code/worker-prompts"
    return prompts / "common.md", prompts / f"{role}.md"


def profile_worker_settings(home, profile):
    return read_worker(recorded_repository(home), profile)


def worker_preset(args, role, overrides=None, settings=None):
    home = hermes_home()
    if settings is None:
        settings = profile_worker_settings(home, args.worker)
    agent, model, extra_prompt, host_mode = worker_launch(home, settings, overrides)
    prompt = "\n".join(path.read_text() for path in worker_prompt_paths(role))
    if extra_prompt:
        prompt += "\n\n" + extra_prompt
    return agent, model, prompt, host_mode


def private_paths(args):
    database = references_db(args).resolve()
    codex = hermes_home() / "codex"
    return (database, Path(str(database) + "-wal"), Path(str(database) + "-shm"),
            codex / "sessions", codex / "archived_sessions")


def review_candidates(links, env):
    candidates = {}
    for url in links["pull_requests"]:
        repository = PR_PATTERN.fullmatch(url)[1]
        pr = read_pr(url, repository, env=env)
        base = pr.get("baseRefName")
        if (reference_url(pr["url"]) != url or pr["state"] not in ("OPEN", "MERGED")
                or not COMMIT.fullmatch(pr.get("headRefOid") or "") or not base):
            raise WorkflowError(f"Cannot verify a review candidate for {url}")
        if pr["state"] == "OPEN":
            try:
                base_sha = branch_tip(repository, base, env=env)
            except WorkflowError as error:
                raise EvidencePending(f"Cannot verify the review base for {url}. {error}") from error
        else:
            base_sha = pr.get("baseRefOid")
            if not COMMIT.fullmatch(base_sha or ""):
                raise WorkflowError(f"Cannot verify a review candidate for {url}")
        candidates[url] = {"head": pr["headRefOid"], "base": base, "base_sha": base_sha}
    return candidates


def review_receipt(show):
    pulls = (implementation_handoff(show).get("metadata") or {}).get("pull_requests", [])
    return {reference_url(pr["pr_url"]): {"head": pr["head_sha"], "base": pr.get("base_branch")}
            for pr in pulls if pr.get("head_sha")}


def report_context(path, links, candidates, implementation_run_id):
    scope = {"links": links, "candidates": candidates, "implementation_run_id": implementation_run_id}
    saved = load(path, {})
    if saved.get("scope") != scope:
        saved = {"scope": scope, "report": uuid4().hex}
        save(path, saved)
    return saved["report"]


def pr_evidence(pulls):
    return {"references": [{"source": pull["pr_url"], "url": pull["pr_url"] + "#verification"}
                           for pull in pulls]}


def codex_permissions(args, workspace, sandbox):
    if sandbox is None:
        return {"sandbox": "danger-full-access"}, ('approval_policy="never"', "features.network_proxy=false")
    profile, overrides = launch_configuration(sandbox, hermes_home(), workspace,
                                              private_paths=private_paths(args))
    return {"permissions": profile}, overrides


def verify_codex_permissions(client, permissions):
    if client.approval_policy != "never":
        raise WorkflowError(f"Expected Codex approval policy 'never', but Codex reported {client.approval_policy!r}")
    profile = permissions.get("permissions")
    if profile is None and client.sandbox == "dangerFullAccess":
        return "Unsafe (dangerFullAccess)"
    if profile is not None and client.permission_profile == profile and client.sandbox != "dangerFullAccess":
        return profile
    expected = profile or "dangerFullAccess"
    raise WorkflowError(f"Expected {expected}, but Codex reported sandbox {client.sandbox!r} "
                        f"and permission profile {client.permission_profile!r}")


def worker_workspace(args, card, role, *, saved_cwd=None):
    workspace = card_scratch_workspace(args, card, allow_missing=saved_cwd is not None)
    if role == "reviewer":
        review_root = workspace / ".review"
        workspace = review_root / args.worker
        if review_root.is_symlink() or workspace.is_symlink():
            raise WorkflowError("The review workspace must be inside the card workspace")
        if any(path.exists() and not path.is_dir() for path in (review_root, workspace)):
            raise WorkflowError("The review workspace must be a directory")
    if saved_cwd is not None and Path(saved_cwd) != workspace:
        raise WorkflowError("The saved working directory does not match the card and worker's scratch directory")
    return workspace


def worker_access(home, unsafe, links, *, require_app=False):
    sandbox = None if unsafe else worker_sandbox_policy() or DEFAULT_POLICY
    use_app = configured(home) or require_app
    scratch = scratch_repository(home) if use_app else None
    repositories = {repository_for_url(url) for url in links["repositories"]}
    if scratch and scratch in repositories and repositories != {scratch}:
        raise WorkflowError("Run scratch credential validation on a card with only the scratch repository target")
    return sandbox, use_app, scratch if scratch in repositories else None


def codex_turn(args, role, directory, run_dir, workspace, lease, model, instruction, env, sandbox, thread,
               use_app, restarting, *, budget=None, effort=None, continuation=None, save_correction=None,
               save_corrected_response=None):
    budget = budget or WorkerBudget(*worker_limits())
    try:
        return managed_codex_turn(args, role, directory, run_dir, workspace, lease, model, instruction, env, sandbox,
                                  thread, use_app, restarting, budget=budget, effort=effort, continuation=continuation,
                                  save_correction=save_correction, save_corrected_response=save_corrected_response)
    except RpcTimeout as error:
        budget.remaining()
        if budget.phase[0] == "startup":
            raise WorkerDeadline("startup", str(error)) from error
        raise
    except WorkerDeadline:
        with lock(directory / "join.lock"):
            if load(directory / "live.json", {}).get("operator_attached"):
                return {"status": "operator_intervened", "reason": OPERATOR_HOLD}, None
        raise


def managed_codex_turn(args, role, directory, run_dir, workspace, lease, model, instruction, env, sandbox, thread,
                       use_app, restarting, *, budget, effort, continuation, save_correction, save_corrected_response):
    permissions, overrides = codex_permissions(args, workspace, sandbox)
    if continuation is not None and (not thread or thread["thread_id"] != continuation["session_id"]):
        raise WorkflowError("The original Codex thread is required to resume its pending result correction")
    budget.starting()
    with admit_startup() as launched, app_server(workspace, env, run_dir / "app-server.log", lease_fd=lease.fileno(),
                    config_overrides=overrides, startup_timeout=budget.remaining) as (client, endpoint):
        if thread:
            thread_id = client.resume_thread(thread["thread_id"], workspace, model, **permissions,
                                             developer_instructions=PUBLICATION_INSTRUCTIONS, timeout=budget.remaining(45))
        else:
            thread_id = client.open_thread(workspace, model, **permissions,
                                           developer_instructions=PUBLICATION_INSTRUCTIONS, timeout=budget.remaining(45))
        effective = verify_codex_permissions(client, permissions)
        (directory / COPILOT_HISTORY).unlink(missing_ok=True)
        (directory / COPILOT_RUN).unlink(missing_ok=True)
        client.output_schema = result_schema(role)
        progress = None

        def start(message, *, signing_profile=None):
            nonlocal progress
            progress = TurnProgress(budget, ProcessActivity(getattr(client, "provider_pid", None), skip_depth=1))
            try:
                turn_id = client.start_turn(workspace, model, message, effort=effort, signing_profile=signing_profile,
                                            timeout=budget.remaining(45))
            except RpcTimeout:
                budget.remaining()
                raise
            budget.started()
            return turn_id

        live = {"thread_id": thread_id, "socket": str(endpoint), "accepting": True,
                "codex_permissions": effective}
        # Preserve the thread even if starting its first turn exhausts the startup budget.
        with lock(directory / "join.lock"):
            save(directory / "live.json", {**live, "accepting": False})
        save(directory / "thread.json", {"thread_id": thread_id, "cwd": str(workspace),
                                          "sandbox_profile": permissions.get("permissions"), "github_app_required": use_app,
                                          "run_id": args.run_id, "role": role})
        if restarting:
            (card_dir(args) / SESSION_RESTART).unlink(missing_ok=True)
        turn = start(instruction, signing_profile=args.worker) if continuation is None else None
        first_correction = continuation is not None
        if not first_correction:
            with lock(directory / "join.lock"):
                save(directory / "live.json", live)
            launched()

        def response(turn_id):
            try:
                if wait_for_handoff(client, turn_id, directory, live, budget=budget, progress=progress):
                    raise OperatorIntervened
            except RpcTimeout:
                budget.remaining()
                raise
            completed = client.completed[turn_id]
            if completed["status"] != "completed":
                raise WorkflowError((completed.get("error") or {}).get("message") or "The Codex worker did not complete")
            return client.messages.get(turn_id)

        def retry(prompt):
            nonlocal first_correction
            if first_correction:
                correction = start(prompt)
                first_correction = False
                launched()
            else:
                budget.starting()
                with admit_startup(wait_until=time.monotonic() + budget.remaining()):
                    correction = start(prompt)
            # The previous handoff closed attachment while its response was validated.
            with lock(directory / "join.lock"):
                save(directory / "live.json", live)
            return response(correction)

        def preserve_correction(pending):
            if save_correction is not None:
                save_correction({"session_id": thread_id, "pending": pending})

        try:
            return correct_result(response(turn) if turn is not None else None, role, retry,
                                  pending=continuation["pending"] if continuation is not None else None,
                                  on_deferred=preserve_correction, on_corrected=save_corrected_response)
        except OperatorIntervened:
            return {"status": "operator_intervened", "reason": OPERATOR_HOLD}, None


def copilot_private_paths(args, home, policy):
    return () if policy is None else (*private_paths(args), *(home / name for name in PRIVATE_PATHS))


def workspace_identity(workspace):
    info = workspace.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise WorkflowError("The Copilot workspace is no longer a directory")
    # A filesystem may immediately reuse the inode of a removed scratch directory.
    birth = getattr(info, "st_birthtime_ns", None)
    if birth is None and sys.platform == "linux":
        try:
            birth = command(["stat", "--format=%w", "--", str(workspace)],
                            env={"PATH": os.defpath, "LC_ALL": "C", "TZ": "UTC"}, timeout=5)
        except (WorkflowError, OSError):
            return None
    if birth in (None, "", "-"):
        return None
    return [str(workspace), info.st_dev, info.st_ino, birth]


def retire_obsolete_review(directory, path, checkpoint, implementation_run_id):
    previous = checkpoint.get("implementation_run_id")
    copilot = {}
    if previous is None:
        # Older checkpoints can use the reviewer dispatch saved by the provider.
        copilot = load(directory / COPILOT_RUN, {})
        previous = (copilot or saved_thread(directory) or {}).get("run_id")
    if type(previous) is not int or previous >= implementation_run_id:
        return False
    retire_review_checkpoint(directory, path, checkpoint, copilot=copilot)
    return True


def retire_review_checkpoint(directory, path, checkpoint, *, copilot=None):
    if copilot is None:
        copilot = load(directory / COPILOT_RUN, {})
    if "pending" in checkpoint and checkpoint.get("agent", "copilot" if copilot else "codex") == "copilot":
        discard_copilot_session(checkpoint["session_id"], checkpoint.get("host_mode", copilot.get("host_mode", False)),
                                directory)
    if thread := saved_thread(directory):
        # Leave the old transcript viewable while admission may defer its replacement.
        save(directory / "thread.json", {**thread, "superseded_for_review": True})
    path.unlink(missing_ok=True)


def reconcile_publication(workspace, links, env, budget):
    """Find published work for checked-out branches before a timed-out turn can write again."""
    targets = {repository_for_url(url) for urls in links.values() for url in urls}
    targets.discard(None)
    found = set(links["pull_requests"])
    queried = set()
    for path, directories, files in os.walk(workspace):
        budget.remaining()
        marker = ".git" in directories or ".git" in files
        directories[:] = [name for name in directories if not name.startswith(".")]
        if not marker:
            continue
        try:
            source = github_repo(git(path, "config", "--local", "--get", "remote.origin.url",
                                     timeout=budget.remaining(5)))
        except WorkerDeadline:
            raise
        except WorkflowError:
            continue  # Local fixtures and checkouts without a GitHub origin cannot have published drafts.
        branch = git(path, "branch", "--show-current", timeout=budget.remaining(5))
        if not branch:
            continue
        for target in sorted(targets):
            key = target, source, branch
            if key in queried:
                continue
            queried.add(key)
            # The REST head filter includes the owner. Check the full repository as well as the branch.
            rows = command(["gh", "api", "--method", "GET", f"repos/{target}/pulls", "--paginate",
                            "-f", "state=all", "-f", f"head={source.split('/')[0]}:{branch}",
                            "--jq", ".[] | select(.head.repo != null) | [.head.repo.full_name, .head.ref, .html_url] | @tsv"],
                           env=env, timeout=budget.remaining(20))
            for row in rows.splitlines():
                repository, ref, url = row.split("\t")
                if (repository.lower(), ref) == (source, branch) and PR_PATTERN.fullmatch(url):
                    found.add(url)
    return sorted(found)


def resumable_checkpoint(checkpoint, context, workspace, restarting):
    if not checkpoint:
        return False
    if ((not restarting and checkpoint["context"] != context) or checkpoint["workspace"] is None
            or checkpoint["workspace"] != workspace_identity(workspace)):
        raise WorkflowError("Worker settings, named links, or the workspace changed since the saved watchdog stop. "
                            "Reconcile the checkout and publication before continuing.")
    if restarting:
        return True
    return (checkpoint["state"] in {"timeout", "running"}
            or checkpoint["state"] == "exhausted" and "expires" in checkpoint and not checkpoint.get("continued"))


@contextmanager
def watchdog_attempt(path, checkpoint, run_id):
    """Keep an interrupted launch receipt, and roll it back on handled failures."""
    try:
        yield
    except Cancelled:
        raise
    except (WorkflowError, OSError, ValueError, KeyError, sqlite3.Error, WebSocketException):
        saved = load(path, {})
        if saved.get("state") == "running" and saved.get("run_id") == run_id:
            if checkpoint is None:
                path.unlink(missing_ok=True)
            else:
                save(path, checkpoint)
        raise


def record_worker_cancellation(directory, role, run_dir, run_id, *, workspace=None, implementation_run_id=None):
    """Retire replayable results while retaining the cancelled evidence for inspection."""
    deadline = directory / f"{role}-deadline.json"
    previous = load(deadline, {})
    if workspace is not None and "workspace" not in previous:
        previous["workspace"] = workspace_identity(workspace)
    save(deadline, {**previous, "state": "cancelled", "run_id": run_id,
                    "implementation_run_id": implementation_run_id})
    save(run_dir / "worker-cancelled.json", {"run_id": run_id})
    correction = directory / f"{role}-correction.json"
    if correction.exists():
        correction.replace(run_dir / "worker-cancelled-correction.json")


@contextmanager
def cancel_worker_on_stop(directory, role, run_dir, run_id, **kwargs):
    try:
        yield
    except Cancelled:
        record_worker_cancellation(directory, role, run_dir, run_id, **kwargs)
        raise


def check_worker_stop(run_dir):
    if (run_dir / "worker-stop.json").exists():
        raise Cancelled("The operator stopped the managed worker")


def progress_recorder(run_dir, run_id, agent):
    warning = long_running_threshold()
    started = load(run_dir / "worker-started.json", {}).get("started", int(time.time()))
    path = run_dir / "worker-progress.json"

    def record(kind):
        save(path, {"run_id": run_id, "agent": agent, "started": started, "warning_seconds": warning,
                    "last_progress": {"kind": kind, "at": int(time.time())} if kind else None})

    if not path.exists():
        record(None)
    return record


def execute(args, role, directory, run_dir, workspace, links, lease, *, restarting=False, expected_review=None,
            implementation_run_id=None, delivery_evidence=None, stacked=False):
    overrides = read_card_settings(args).get(role, {})
    home = hermes_home()
    checkout = recorded_repository(home)
    settings = read_worker(checkout, args.worker)
    agent, model, prompt, host_mode = worker_preset(args, role, overrides, settings)
    report_progress = progress_recorder(run_dir, args.run_id, agent)
    check_stop = partial(check_worker_stop, run_dir)
    try:
        effort, unsafe = launch_options(home, checkout, args.worker, settings, overrides)
    except ValueError as error:
        raise WorkflowError(str(error)) from error
    thread = saved_thread(directory) if agent == "codex" and not restarting else None
    host_mode = host_mode and not unsafe
    sandbox, use_app, repository = worker_access(home, unsafe, links,
                                                require_app=bool(thread and thread.get("github_app_required")))
    environment = dict(os.environ) if unsafe else codex_env(workspace, managed=True, named_worker=True)
    environment.pop(LOGIN_TOKEN, None)
    if unsafe and agent == "codex":
        environment.setdefault("CODEX_HOME", str(home / "codex"))
    if agent == "copilot" and not unsafe:
        environment = isolated_environment(environment, github=False)
    with (cancel_worker_on_stop(directory, role, run_dir, args.run_id, workspace=workspace,
                                implementation_run_id=implementation_run_id),
          codex_environment(environment, home, require_app=use_app, repository=repository) as env,
          ExitStack() as run_context):
        check_stop()
        reviewed = review_candidates(links, env) if role == "reviewer" else {}
        if any(reviewed.get(url, {}).get(field) != value
               for url, pin in (expected_review or {}).items() for field, value in pin.items() if value is not None):
            raise EvidencePending("A PR head or base changed after the Developer handoff. Request a fresh review.")
        issue_delivery = delivery_evidence if role == "reviewer" and not reviewed else None
        issue_reports = []
        if issue_delivery:
            issue_reports = verify_issue_delivery(issue_delivery, links, env)
        correction_path = directory / f"{role}-correction.json"
        report_path = directory / f"{role}-report.json"
        deadline_path = directory / f"{role}-deadline.json"
        continuation = load(correction_path)
        checkpoint = load(deadline_path)
        prior_report = load(report_path, {})
        prior_scope = prior_report.get("scope", {})
        if role == "reviewer":
            review_changed = bool(prior_scope and (
                prior_scope.get("candidates") != reviewed or prior_scope.get("links") != links
                or prior_scope.get("implementation_run_id") != implementation_run_id))
            if review_changed:
                # Prior publication and conversation remain tied to their delivery.
                retire_review_checkpoint(directory, correction_path, continuation or {})
                deadline_path.unlink(missing_ok=True)
                checkpoint = None
                continuation = None
                thread = None
            elif (continuation is not None and type(implementation_run_id) is int
                  and retire_obsolete_review(directory, correction_path, continuation, implementation_run_id)):
                continuation = None
                thread = None
        if role == "reviewer" and thread and thread.get("superseded_for_review"):
            thread = None
        if (checkpoint or {}).get("state") == "cancelled":
            if not restarting:
                raise WorkflowError("The continuation was explicitly cancelled. Inspect its saved checkout and session.")
            continuation = None
            report_path.unlink(missing_ok=True)
            prior_report = {}
        completed = continuation is not None and "response" in continuation
        original_links = links
        if completed:
            raw = continuation["response"]
            result = parse_result(raw, role)
            original_links = continuation["links"]
            if links != original_links and links != result["links"]:
                raise WorkflowError("Task links changed while a corrected result was awaiting handoff")
        report = report_context(report_path, original_links, reviewed, implementation_run_id)
        instruction = (f"{prompt}\n\nCurrent named links:\n{json.dumps(original_links, indent=2)}"
                       f"\n\n{report_instructions(report, role, reviewed, stacked=stacked)}")
        if issue_reports:
            instruction += "\n\nImplementation reports:\n" + "\n".join(ref["url"] for ref in issue_reports)
        context = sha256(json.dumps([agent, model, effort, host_mode, sandbox, str(workspace), instruction, reviewed],
                                    sort_keys=True).encode()).hexdigest()
        if continuation is not None and (continuation["context"] != context or restarting):
            raise WorkflowError("Worker settings or task inputs changed while a result correction was pending")

        def save_correction(state):
            save(correction_path, {**state, "context": context, "implementation_run_id": implementation_run_id,
                                   "agent": agent, "host_mode": host_mode})

        def save_corrected_response(response):
            check_stop()
            save_correction({"response": response.decode("utf-8") if isinstance(response, bytes) else response,
                             "links": original_links})

        recovery_context = [context, use_app, repository]
        if (checkpoint and role == "reviewer" and type(implementation_run_id) is int
                and type(checkpoint.get("implementation_run_id")) is int
                and checkpoint["implementation_run_id"] < implementation_run_id):
            deadline_path.unlink()
            checkpoint = None
        run_context.enter_context(watchdog_attempt(deadline_path, checkpoint, args.run_id))
        check_stop()

        def record_progress(kind):
            report_progress(kind)
            if role == "reviewer" and kind in {"provider_started", "result_received"}:
                saved_report = load(report_path)
                if not saved_report.get("attempted"):
                    save(report_path, {**saved_report, "attempted": True})

        recovered_review = None
        previous_attempt = ((checkpoint or {}).get("state") in {"running", "timeout", "exhausted"}
                            or prior_report.get("attempted"))
        if (not completed and role == "reviewer" and not restarting and prior_report.get("report") == report
                and previous_attempt):
            recovered_review = published_review(report, original_links, reviewed, env, stacked=stacked)
            if recovered_review:
                verdict, _references = recovered_review
                result = {"status": "blocked" if verdict == "stack_accepted" else verdict,
                          "links": None, "reason": STACK_REVIEW_ACCEPTED if verdict == "stack_accepted" else None}
                raw = json.dumps(result)
                save_corrected_response(raw)
                completed = True
        if completed:
            if agent == "copilot":
                previous = load(directory / COPILOT_RUN, {})
                save(directory / COPILOT_RUN, {**previous, "run_id": args.run_id, "host_mode": host_mode})
        else:
            recovering = resumable_checkpoint(checkpoint, recovery_context, workspace, restarting)
            if checkpoint and not restarting and (
                    checkpoint.get("continued") and recovering
                    or checkpoint["state"] == "exhausted" and not recovering):
                raise WorkflowError("The saved worker has used its one continuation. Inspect the saved checkout and "
                                    "session and reconcile publication before intervening.")
            budget = WorkerBudget(*worker_limits(), report=record_progress, check_stop=check_stop)
            continuing = bool(checkpoint and not restarting and (recovering or checkpoint.get("continued")))
            history = directory / COPILOT_HISTORY
            session = checkpoint.get("session_id") if recovering and not restarting else None
            if recovering and not restarting and checkpoint["state"] == "running":
                saved = thread if agent == "codex" else load(directory / COPILOT_RUN, {})
                if saved and saved.get("run_id") == checkpoint.get("run_id"):
                    if agent == "codex":
                        session = saved["thread_id"]
                    elif read_history(history, UUID(saved["session_id"])) is not None:
                        session = saved["session_id"]
            copilot_id = ((continuation or {}).get("session_id") or session) if agent == "copilot" else None
            session_id = UUID(copilot_id) if copilot_id else uuid4()
            if recovering and session and agent == "codex" and (thread or {}).get("thread_id") != session:
                raise WorkflowError("The original Codex thread changed. Inspect the saved checkout before continuing.")

            def record_copilot_run():
                if not recovering:
                    history.unlink(missing_ok=True)
                save(directory / COPILOT_RUN, {
                    "run_id": args.run_id, "role": role, "session_id": str(session_id),
                    "workspace": workspace_identity(workspace), "policy": sandbox, "host_mode": host_mode,
                    "model": model, "effort": effort, "github_app_required": use_app, "repository": repository,
                })

            def save_deadline(state, saved_session=None):
                save(deadline_path, {"state": state, "context": recovery_context, "run_id": args.run_id,
                                     "workspace": workspace_identity(workspace), "continued": continuing,
                                     "implementation_run_id": implementation_run_id, "session_id": saved_session})

            if recovering and continuation is None:
                published = reconcile_publication(workspace, links, env, budget)
                instruction += (
                    "\n\nContinue the timed-out run from the saved checkout and conversation. "
                    "Before any external write, reconcile the linked discussions, the saved work and test evidence, "
                    "and the current remote branches and pull requests. The launcher found these PRs for the saved "
                    f"branches or named links: {json.dumps(published)}. "
                    "Reuse any existing publication. If the handoff is already complete, return its result without "
                    "repeating writes. Block with a specific reason if you cannot establish what was published."
                )
            try:
                finish_admission = run_context.enter_context(managed_run(home))
                save_deadline("running", session)
                if agent == "copilot":
                    if model.lower() == "fusion":
                        tier = f"requested routing tier {effort}" if effort else "the default routing tier"
                        instruction += f"\n\nCopilot Fusion uses {tier}. The routed model determines reasoning effort."
                    instruction += "\n\n" + signing_instructions(
                        args.worker, model, None if model.lower() == "fusion" else effort)
                    result, raw = run_copilot(workspace, instruction, model, run_dir, lease, policy=sandbox,
                                             private_paths=copilot_private_paths(args, home, sandbox),
                                             environment=env, token=copilot_token(home, os.environ),
                                             role=role, host_mode=host_mode, effort=effort,
                                             on_launch=record_copilot_run, continuation=continuation,
                                             save_correction=save_correction, save_corrected_response=save_corrected_response,
                                             session_root=directory, session_id=session_id, history=history,
                                             budget=budget, resume_saved=recovering and bool(session))
                else:
                    result, raw = codex_turn(args, role, directory, run_dir, workspace, lease, model, instruction, env,
                                             sandbox, thread, use_app, restarting, budget=budget, effort=effort,
                                             continuation=continuation, save_correction=save_correction,
                                             save_corrected_response=save_corrected_response)
            except HostResourcePressure:
                if checkpoint and load(correction_path) == continuation:
                    save(deadline_path, checkpoint)
                elif correction_path.exists():
                    save_deadline("deferred")
                else:
                    deadline_path.unlink(missing_ok=True)
                raise
            except WorkerDeadline as error:
                saved = saved_thread(directory) if agent == "codex" else load(directory / COPILOT_RUN, {})
                saved_session = None
                if saved and saved.get("run_id") == args.run_id:
                    if agent == "codex":
                        saved_session = saved["thread_id"]
                    elif read_history(history, session_id) is not None:
                        saved_session = str(session_id)
                if load(correction_path, {}).get("pending") and not saved_session:
                    continuing = True
                can_continue = not continuing
                save_deadline("timeout" if can_continue else "exhausted", saved_session)
                preserved = "Checkout and saved session retained." if saved_session else "Checkout retained."
                resume = (" Requeue the same card with the same worker to continue."
                          if can_continue else " Inspect the preserved work and reconcile publication before intervening.")
                return {"status": "blocked", "reason": f"{error} {preserved}{resume}", "deadline": error.kind,
                        "continuation_available": can_continue}, {}
            if result["status"] == "operator_intervened":
                deadline_path.unlink(missing_ok=True)
                return result, {}
        record_progress("result_received")
        write_file(run_dir / "worker-response.json", raw.decode("utf-8") if isinstance(raw, bytes) else raw)

        current = result["links"] or links
        metadata = {}
        status = result["status"]
        interim_stack = (role == "reviewer" and stacked and status == "blocked" and reviewed
                         and result["reason"].startswith(STACK_REVIEW_ACCEPTED))
        check_stop()
        if not completed and (status in {"approved", "changes_requested"} or interim_stack
                              or status == "ready" and not current["pull_requests"]):
            # Retry a readback or a missed transition without repeating publication or making a new verdict.
            save_corrected_response(raw)
        if result["status"] == "ready":
            card = card_dir(args)
            work = prepare_reported_workspace(args, workspace, project_manifest(args), load(card / "work.json"))
            pulls = reported_pr_links(args, work, current["pull_requests"], None, env=env,
                                      verify_checkout=partial(verify_worker_checkout, workspace))
            metadata["pull_requests"] = pulls
            if pulls:
                metadata["handoff_evidence"] = pr_evidence(pulls)
                save(run_dir / "worker-candidate.json", {
                    "source_run": args.run_id, "worker": args.worker, "original_links": links,
                    "result": result, "pull_requests": pulls,
                })
            else:
                metadata["handoff_evidence"] = {"report": report, "references": verify_reports(
                    report, "ready", current, {}, env)}
            save(run_dir / "worker-work.json", {**work, "reported_prs": pulls})
        elif status in {"approved", "changes_requested"} or interim_stack:
            if current != links:
                raise EvidencePending("Worker links changed during review. Request a fresh review.")
            verdict = "stack_accepted" if interim_stack else status
            references = (recovered_review[1] if recovered_review else
                          verify_reports(report, verdict, links, reviewed, env))
            if review_candidates(links, env) != reviewed:
                raise EvidencePending("The review candidates changed during review. Request a fresh review.")
            if issue_delivery:
                verify_issue_delivery(issue_delivery, links, env)
            metadata["review_evidence"] = {"verdict": verdict, "references": references}
            if issue_delivery:
                metadata["review_evidence"]["delivery"] = issue_delivery
            if status == "approved":
                metadata["approved_prs"] = {url: candidate["head"] for url, candidate in reviewed.items()}
        check_stop()
        deadline_path.unlink(missing_ok=True)
        if not completed and result["status"] in SUCCESSFUL_HANDOFFS:
            finish_admission()
        return result, metadata


def verify_issue_delivery(evidence, links, env):
    if "report" not in evidence:
        raise EvidencePending("The issue-only delivery has no verified report")
    current = verify_reports(evidence["report"], "ready", links, {}, env)
    fields = ("source", "url", "sha256")
    if [tuple(ref[key] for key in fields) for ref in current] != [
        tuple(ref[key] for key in fields) for ref in evidence["references"]
    ]:
        raise EvidencePending("The published implementation evidence changed. Request a fresh handoff.")
    return current


def update_links(args, original, links, *, work=None, verified_pr_urls=()):
    with closing(sqlite3.connect(references_db(args).resolve().as_uri() + "?mode=rw", uri=True, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT body FROM tasks WHERE id = ? AND status = 'running' AND current_run_id = ? AND assignee = ?",
                         (args.card, args.run_id, args.worker)).fetchone()
        if row is None:
            raise WorkflowError("The active card run changed before worker handoff")
        updated = replace_card_links(row[0], original, links)
        updated = remove_legacy_pr_entries(updated, set(links["pull_requests"]).intersection(verified_pr_urls))
        if updated != row[0]:
            db.execute("UPDATE tasks SET body = ? WHERE id = ?", (updated, args.card))
            db.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, ?, 'edited', ?, ?)",
                       (args.card, args.run_id, '{"fields":["body"]}', int(time.time())))
        if work is not None:
            # Claims are serialized by this transaction while the worker holds its card lease.
            save(card_dir(args) / "work.json", work)


def pending_candidate(card, show):
    superseded = {event["payload"]["source_run"] for event in show["events"]
                  if event["kind"] == "worker_handoff_superseded"}
    for run in sorted(show["runs"], key=lambda item: item["id"], reverse=True):
        if run.get("outcome") in {"review", "review_requested"}:
            break
        run_dir = card / "runs" / str(run["id"])
        if run["id"] in superseded or (run_dir / "worker-cancelled.json").exists():
            continue
        if candidate := load(run_dir / "worker-candidate.json"):
            return candidate
    return None


def recovery_instruction(args, candidate):
    return (f"hermes_recover_worker_handoff for board {args.board}, card {args.card}, "
            f"Developer {candidate['worker']}, source run {candidate['source_run']}")


def decide_recovery(args, *, supersede=False):
    reason = " ".join(args.reason.split()) if supersede else None
    if supersede and not reason:
        raise WorkflowError("Give the reason the verified publication cannot be handed off")
    if os.environ.get("HERMES_KANBAN_TASK") or os.environ.get("HERMES_DELEGATED_CHILD_CONTEXT"):
        raise WorkflowError("Manage handoff recovery from the project host")
    card = card_dir(args, create=False)
    with lock(card / "run.lock", blocking=False) as lease:
        if lease is None:
            raise WorkflowError("The managed worker still holds the card lease")
        show = read_card_data(args)
        candidate = pending_candidate(card, show)
        if not candidate or (candidate["source_run"], candidate["worker"]) != (args.run_id, args.worker):
            raise WorkflowError("This worker run has no pending verified publication to recover")
        with board_write(references_db(args)) as db:
            task = db.execute("SELECT body, status, assignee, current_run_id, claim_lock FROM tasks WHERE id = ?",
                              (args.card,)).fetchone()
            if (task is None or task["status"] not in {"blocked", "triage", "ready", "todo"}
                    or task["current_run_id"] is not None or task["claim_lock"] or task["assignee"] != args.worker):
                raise WorkflowError("Recovery requires a settled card assigned to the original Developer")
            if not supersede:
                links = card_links(task["body"])
                if links not in (candidate["original_links"], candidate["result"]["links"]):
                    raise WorkflowError("Worker links changed since the publication. Resolve its scope before recovery.")
            prior = db.execute("SELECT id, status FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                               (args.card,)).fetchone()
            if (prior is None or prior["status"] == "running"
                    or prior["id"] != max((run["id"] for run in show["runs"]), default=None)):
                raise WorkflowError("The card run changed while preparing handoff recovery")
            decision = {"source_run": args.run_id, "after_run": prior["id"], "worker": args.worker,
                        "pull_requests": candidate["pull_requests"]}
            if supersede:
                actor = os.environ.get("HERMES_PROFILE") or "project_host"
                save(card / "runs" / str(args.run_id) / "worker-supersession.json", {"reason": reason, "actor": actor})
                board_event(db, args.card, "worker_handoff_superseded",
                            {**decision, "actor": actor})
            else:
                previous = next((event.get("payload") for event in reversed(show["events"])
                                 if event["kind"] == "worker_handoff_recovery"), None)
                if previous != decision:
                    board_event(db, args.card, "worker_handoff_recovery", decision)
        status = "recovery_superseded" if supersede else "recovery_queued"
        emit({"status": status, "source_run": args.run_id, "lane": task["status"],
              "pull_requests": candidate["pull_requests"]})


def queue_recovery(args):
    decide_recovery(args)


def supersede_recovery(args):
    decide_recovery(args, supersede=True)


def recover_candidate(args, show, workspace, links, candidate, run_dir):
    source = candidate["source_run"]
    previous = max((run["id"] for run in show["runs"] if run["id"] < args.run_id), default=None)
    queued = next((event["payload"] for event in reversed(show["events"])
                   if event["kind"] == "worker_handoff_recovery"), {})
    same_claim = (source, candidate["worker"]) == (args.run_id, args.worker)
    if not same_claim and (
            queued.get("after_run"), queued.get("source_run"), queued.get("worker"), queued.get("pull_requests")
    ) != (previous, source, args.worker, candidate["pull_requests"]):
        raise WorkflowError(f"Run {source} has a verified publication awaiting handoff. "
                            f"Use {recovery_instruction(args, candidate)} after this claim settles.")
    result = candidate["result"]
    if links not in (candidate["original_links"], result["links"]):
        raise WorkflowError("Worker links changed since the publication. Resolve its scope before recovery.")
    current = result["links"] or links
    home = hermes_home()
    thread = saved_thread(worker_directory(card_dir(args), args.worker))
    use_app = configured(home) or bool(thread and thread.get("github_app_required"))
    scratch = scratch_repository(home) if use_app else None
    repositories = {repository_for_url(url) for url in current["repositories"]}
    if scratch and scratch in repositories and repositories != {scratch}:
        raise WorkflowError("Run scratch credential validation on a card with only the scratch repository target")
    work = prepare_reported_workspace(args, workspace, project_manifest(args), {
        "reported_prs": candidate["pull_requests"],
    })
    environment = codex_env(workspace, managed=True, named_worker=True)
    with codex_environment(environment, home, require_app=use_app,
                           repository=scratch if scratch in repositories else None) as env:
        pulls = reported_pr_links(args, work, current["pull_requests"], None, env=env)
        saved = [{key: value for key, value in pull.items() if key != "checkout_source"}
                 for pull in candidate["pull_requests"]]
        if pulls != saved:
            raise WorkflowError(f"The live PR head or base differs from the verified publication for run {source}")
        for pull, prior in zip(pulls, candidate["pull_requests"], strict=True):
            url = pull["pr_url"]
            pr = read_pr(url, PR_PATTERN.fullmatch(url)[1], env=env)
            verify_draft(pr, None)
            branch = quote(pr["headRefName"], safe="/")
            remote_head = command(["gh", "api", f"repos/{head_repository(pr)}/git/ref/heads/{branch}",
                                   "--jq", ".object.sha"], env=env)
            if (pr["headRefOid"], pr["baseRefName"], remote_head) != (
                    pull["head_sha"], pull["base_branch"], pull["head_sha"]):
                raise WorkflowError(f"The live PR or branch changed during verification for {url}")
            pull["checkout_source"] = verify_worker_checkout(workspace, pr, prior)
    save(run_dir / "worker-work.json", {**work, "reported_prs": pulls})
    return result, {"pull_requests": pulls, "handoff_evidence": pr_evidence(pulls), "recovered_from_run": source}


def board_command(args, *argv):
    return command(["hermes", "kanban", "--board", args.board, *argv], env=hermes_env())


def routed_run(show, run_id, outcome):
    return any(run["id"] == run_id and run.get("outcome") == outcome for run in show["runs"])


def restore_implementer(args, implementer, *, completed):
    expected = {"done": "completed"} if completed else {"blocked": "blocked", "triage": "block_loop_detected"}
    with closing(sqlite3.connect(references_db(args).resolve().as_uri() + "?mode=rw", uri=True, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        task = db.execute("SELECT status, assignee, current_run_id FROM tasks WHERE id = ?", (args.card,)).fetchone()
        status = task[0] if task else None
        relevant = db.execute("SELECT run_id FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
                              (args.card, expected.get(status))).fetchone()
        if implementer and relevant == (args.run_id,) and task == (status, implementer, None):
            return
        if not implementer or relevant != (args.run_id,) or db.execute(
            "UPDATE tasks SET assignee = ? WHERE id = ? AND status = ? AND assignee = ? AND current_run_id IS NULL",
            (implementer, args.card, status, args.worker),
        ).rowcount != 1:
            raise WorkflowError("The card changed before restoring the recorded Developer")
        now = int(time.time())
        db.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, ?, 'assigned', ?, ?)",
                   (args.card, args.run_id, json.dumps({"assignee": implementer, "from": args.worker}), now))
        if not completed:
            # Hermes uses the newest lifecycle event to choose the lane on unblock.
            db.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
                       "VALUES (?, ?, 'status', ?, ?)",
                       (args.card, args.run_id, json.dumps({"status": status, "resume_status": "ready"}), now))


def record_verified_review(args, evidence):
    # Native request-changes and block have no metadata parameter. Record the verified
    # publication on the active run. The separate native event establishes the transition.
    with board_write(references_db(args)) as db:
        task = db.execute("SELECT status, current_run_id, assignee FROM tasks WHERE id = ?", (args.card,)).fetchone()
        if not task or tuple(task) != ("running", args.run_id, args.worker):
            raise WorkflowError("The reviewer claim changed before recording the evidence")
        previous = db.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? AND kind = 'review_evidence_verified'",
            (args.card, args.run_id),
        ).fetchone()
        payload = json.dumps(evidence)
        if previous:
            if previous["payload"] != payload:
                raise WorkflowError("This review run already has a different evidence receipt")
        else:
            db.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, ?, ?, ?, ?)",
                       (args.card, args.run_id, "review_evidence_verified", payload, int(time.time())))


def route(args, show, role, result, metadata):
    status = result["status"]
    if status == PRESSURE_STATUS:
        defer_worker_start(args, args.worker, "review" if role == "reviewer" else "ready", result)
    elif status == "ready":
        if not (metadata.get("handoff_evidence") or {}).get("references"):
            raise EvidencePending("Implementation handoff requires verified external evidence")
        reviewer = review_target(show, args.worker)
        board_command(args, "request-review", args.card, "--reviewer", reviewer,
                      "--summary", "Developer worker requested review.", "--metadata", json.dumps(metadata))
    elif status in {"approved", "changes_requested"}:
        if role != "reviewer":
            raise WorkflowError("Only the independent Reviewer can record a verdict")
        implementer = implementation_handoff(show).get("profile")
        if not implementer or implementer == args.worker:
            raise WorkflowError("The review has no separate recorded Developer")
        evidence = metadata.get("review_evidence") or {}
        if evidence.get("verdict") != status or not evidence.get("references"):
            raise EvidencePending("A review verdict requires verified external evidence")
        if status == "approved":
            board_command(args, "complete", args.card, "--summary", "Reviewer worker approved the handoff.",
                          "--metadata", json.dumps(metadata))
            restore_implementer(args, implementer, completed=True)
        else:
            record_verified_review(args, evidence)
            board_command(args, "request-changes", args.card, "Reviewer requested changes in the linked source.")
    else:
        evidence = metadata.get("review_evidence") or {}
        if role == "reviewer" and evidence.get("verdict") == "stack_accepted" and evidence.get("references"):
            record_verified_review(args, evidence)
            reason = STACK_REVIEW_ACCEPTED
        elif status == "operator_intervened":
            reason = OPERATOR_HOLD
        elif result.get("reason") == FIXTURE_BUSY:
            reason = FIXTURE_BUSY
        elif result.get("evidence_pending"):
            reason = REPORT_PENDING
        else:
            reason = "Worker needs attention. Inspect the saved worker result before requeueing."
        board_command(args, "block", "--", args.card, reason)
        if status == "operator_intervened" and role == "reviewer":
            restore_implementer(args, implementation_handoff(show)["profile"], completed=False)


def settled_routing(args, receipt):
    show = read_card_data(args)
    outcome = receipt["outcome"]
    if not routed_run(show, args.run_id, outcome):
        return False
    if outcome == "blocked" and not any(
            event["run_id"] == args.run_id and event["kind"] in {"blocked", "block_loop_detected"}
            and (event.get("payload") or {}).get("reason") == STACK_REVIEW_ACCEPTED for event in show["events"]):
        return False
    if outcome == "completed":
        restore_implementer(args, receipt["implementer"], completed=True)
    return True


def cancel_run(_number, _frame):
    raise Cancelled("The Kanban worker run was stopped")


def run(args):
    require_dispatch(args)
    card = card_dir(args)
    directory = worker_directory(card, args.worker)
    run_dir = files_for_run(card, args.run_id)
    history_key = [args.board, args.card, args.run_id]
    home = hermes_home()

    started_path = run_dir / "worker-started.json"
    result_path = run_dir / "worker-result.json"
    routing_path = run_dir / "worker-routing.json"

    def record_outcome(started, result):
        try:
            timestamp = started.get("started")
            if type(timestamp) is not int:
                timestamp = int(started_path.stat().st_mtime)
            finish(home, started["worker"], "worker", history_key, result["status"],
                   started=timestamp, now=int(result_path.stat().st_mtime))
        except (OSError, ValueError, sqlite3.Error):
            print("Workflow profile history could not record the worker outcome.", file=sys.stderr)

    with lock(card / "run.lock", blocking=False) as lease:
        if lease is None:
            raise WorkflowError("The card already has an active worker or operator session")
        started = load(started_path)
        if started:
            if started["worker"] != args.worker:
                raise WorkflowError("This dispatch belongs to a different worker")
            saved = load(result_path)
            routing = load(routing_path)
            if routing and saved != routing["result"] and settled_routing(args, routing):
                saved = routing["result"]
                save(result_path, saved)
            if saved is not None:
                record_outcome(started, saved)
                return emit(saved)
        show, role = active_card(args)
        correction_path = directory / f"{role}-correction.json"
        if started is None:
            started = {"worker": args.worker, "started": int(time.time())}
            save(started_path, started)
        try:
            begin(home, started["worker"], "worker", history_key, now=started["started"])
        except (OSError, ValueError, sqlite3.Error):
            print("Workflow profile history could not record the worker start.", file=sys.stderr)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        signal.signal(signal.SIGTERM, cancel_run)
        signal.signal(signal.SIGINT, cancel_run)
        executed = False
        workspace = None
        implementation = {}
        try:
            checkpoint = load(correction_path, {})
            handoff = checkpoint.get("handoff")
            # A process can exit after the board commits routing but before local cleanup.
            if handoff and routed_run(show, handoff["run_id"], handoff["outcome"]):
                correction_path.unlink()
                if handoff["outcome"] != "blocked":
                    (directory / f"{role}-report.json").unlink(missing_ok=True)
            links = card_links(show["task"].get("body"))
            implementation = implementation_handoff(show) if role == "reviewer" else {}
            if role == "reviewer" and implementation.get("profile") in (None, args.worker):
                raise WorkflowError("The review requires a separate recorded Developer")
            workspace = worker_workspace(args, show["task"], role)
            if role == "reviewer":
                workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
            candidate = None
            if role == "developer" and not correction_path.exists():
                candidate = pending_candidate(card, show)
            if candidate:
                result, metadata = recover_candidate(args, show, workspace, links, candidate, run_dir)
            else:
                restarting = bool(pending_session_restart(card, saved_thread(directory)))
                expected_review = review_receipt(show) if role == "reviewer" else None
                delivery = implementation.get("metadata") or {}
                result, metadata = execute(args, role, directory, run_dir, workspace, links, lease,
                                           restarting=restarting, expected_review=expected_review,
                                           implementation_run_id=implementation.get("id"),
                                           delivery_evidence=delivery.get("handoff_evidence"),
                                           stacked=any(pr.get("stack_parent") and not pr.get("stack_retargeted")
                                                       for pr in delivery.get("pull_requests", [])))
                executed = True
        except HostResourcePressure as error:
            result, metadata = error.result, {}
        except WorkerDeadline as error:
            result, metadata = {"status": "blocked", "reason": str(error), "deadline": error.kind}, {}
        except Cancelled as error:
            result, metadata = {"status": "blocked", "reason": str(error), "cancelled": True}, {}
        except ResultFormatFailure as error:
            result, metadata = {"status": "result_format_failure", "reason": str(error)}, {}
        except EvidencePending as error:
            result, metadata = {"status": "blocked", "reason": str(error), "evidence_pending": True}, {}
        except (WorkflowError, OSError, ValueError, KeyError, sqlite3.Error, WebSocketException) as error:
            result, metadata = {"status": "blocked", "reason": str(error)}, {}
        finally:
            with lock(directory / "join.lock"):
                (directory / "live.json").unlink(missing_ok=True)
        clear_correction = False
        routed = False
        routing = None
        try:
            with lock(run_dir / "worker-routing.lock"):
                try:
                    check_worker_stop(run_dir)
                except Cancelled as error:
                    result, metadata = {"status": "blocked", "reason": str(error), "cancelled": True}, {}
                if result.get("cancelled") and not (run_dir / "worker-cancelled.json").exists():
                    record_worker_cancellation(directory, role, run_dir, args.run_id, workspace=workspace,
                                               implementation_run_id=implementation.get("id"))
                if result["status"] in SUCCESSFUL_HANDOFFS:
                    update_links(args, links, result["links"] or links,
                                 verified_pr_urls=[pr["pr_url"] for pr in metadata.get("pull_requests", [])],
                                 work=load(run_dir / "worker-work.json") if result["status"] == "ready" else None)
                else:
                    active_card(args)
                checkpoint = load(correction_path, {}) if executed and not result.get("cancelled") else {}
                evidence = metadata.get("review_evidence")
                if result["status"] in SUCCESSFUL_HANDOFFS or evidence:
                    routing = {
                        "result": result, "metadata": metadata, "outcome": HANDOFF_OUTCOMES[result["status"]],
                        "implementer": implementation_handoff(show).get("profile") if role == "reviewer" else None,
                    }
                    save(routing_path, routing)
                if "response" in checkpoint:
                    # Bind checkpoint retirement to the native transition for this attempt.
                    save(correction_path, {**checkpoint, "handoff": {
                        "run_id": args.run_id, "outcome": HANDOFF_OUTCOMES[result["status"]],
                    }})
                route(args, show, role, result, metadata)
                routed = True
                clear_correction = "response" in checkpoint
        except (WorkflowError, OSError, ValueError, KeyError, sqlite3.Error) as error:
            try:
                routed = routing is not None and settled_routing(args, routing)
            except (WorkflowError, OSError, ValueError, KeyError, sqlite3.Error):
                routed = False
            if routed:
                clear_correction = "response" in checkpoint
            else:
                reason = str(error)
                if (candidate := load(run_dir / "worker-candidate.json")) is not None:
                    reason += (f". A verified publication is saved for run {args.run_id}. "
                               f"After the card settles, use {recovery_instruction(args, candidate)}.")
                if result["status"] == "result_format_failure" or "deadline" in result or result.get("cancelled"):
                    result["reason"] += f" Card routing failed: {reason}"
                else:
                    result = {"status": "blocked", "reason": reason}
        save(result_path, result)
        if clear_correction:
            try:
                correction_path.unlink(missing_ok=True)
            except OSError:
                print("Workflow could not retire the routed correction checkpoint.", file=sys.stderr)
        if routed and (result["status"] in (*SUCCESSFUL_HANDOFFS, "operator_intervened")
                       or metadata.get("review_evidence", {}).get("verdict") == "stack_accepted"):
            (directory / f"{role}-report.json").unlink(missing_ok=True)
        if result["status"] not in SUCCESSFUL_HANDOFFS:
            try:
                # The profile's Copilot history is replaced by a later attempt. Keep the
                # redacted draft and diagnostics with the run that could not hand off.
                copilot = load(directory / COPILOT_RUN, {})
                history = directory / COPILOT_HISTORY
                if copilot.get("run_id") == args.run_id and history.is_file():
                    write_file(run_dir / COPILOT_HISTORY, history.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                print("Workflow could not preserve the Copilot conversation for this run.", file=sys.stderr)
        record_outcome(started, result)
        emit(result)


def live_thread(directory):
    live = load(directory / "live.json", {})
    if live.get("accepting") and Path(live["socket"]).is_socket():
        return live["thread_id"]
    return None


def open_rollout(thread_id, *, archived_only=False):
    codex = hermes_home() / "codex"
    name = f"rollout-*-{thread_id}.jsonl"
    patterns = [f"archived_sessions/{name}"]
    if not archived_only:
        patterns.insert(0, f"sessions/*/*/*/{name}")
    for pattern in patterns:
        for path in codex.glob(pattern):
            try:
                descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                continue  # Codex may be moving the rollout to the archive.
            history = os.fdopen(descriptor, "rb")
            if stat.S_ISREG(os.fstat(history.fileno()).st_mode):
                return history
            history.close()
    return None


def print_messages(history):
    while True:
        offset = history.tell()
        line = history.readline()
        if not line.endswith(b"\n"):
            history.seek(offset)  # Retry a partially written record on the next poll.
            return
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("type") != "response_item":
            continue
        item = record.get("payload") or {}
        role = item.get("role")
        if item.get("type") != "message" or role not in ("user", "assistant"):
            continue
        parts = [part["text"] for part in item["content"] if part["type"] in ("input_text", "output_text")]
        if parts:
            text = "\n".join(parts)
            # Codex stores its generated environment context as a user message.
            if role == "user" and text.startswith("<environment_context>") and text.rstrip().endswith("</environment_context>"):
                continue
            # Keep control characters from the conversation out of the operator's terminal.
            text = "".join(char for char in text if char in "\n\t" or not unicodedata.category(char).startswith("C"))
            print(f"{'User' if role == 'user' else 'Codex'}: {text}\n", flush=True)


def view_session(directory):
    thread_id = live_thread(directory) or (saved_thread(directory) or {}).get("thread_id")
    if not thread_id:
        raise WorkflowError("No Codex history for this worker. Check the board, card, and worker, or retry after the worker starts.")
    thread_id = str(UUID(thread_id))
    deadline = time.monotonic() + 15
    while (history := open_rollout(thread_id)) is None:
        if live_thread(directory) != thread_id or time.monotonic() >= deadline:
            # Check once more in case history was just flushed or moved to the archive.
            history = open_rollout(thread_id)
            if history is None:
                raise WorkflowError(f"No Codex transcript for thread {thread_id}. Check this deployment's "
                                    "Codex sessions and archived_sessions directories or restore its saved history.")
            break
        time.sleep(0.25)
    with history:
        while live_thread(directory) == thread_id:
            print_messages(history)
            time.sleep(0.25)
        print_messages(history)


def record_copilot_takeover(args, run_id):
    with board_write(references_db(args)) as db:
        task = db.execute("SELECT status, current_run_id, claim_lock, worker_pid, block_kind FROM tasks WHERE id = ?",
                          (args.card,)).fetchone()
        if (task is None or task["status"] not in {"ready", "review", "todo", "triage", "blocked"}
                or any(task[key] is not None for key in ("current_run_id", "claim_lock", "worker_pid"))):
            raise WorkflowError("Copilot takeover requires an active card with no live or pending dispatch")
        hold_card(db, args.card, task, OPERATOR_HOLD, refresh=task["block_kind"] != "needs_input")
        board_event(db, args.card, "operator_intervened", {"worker": args.worker, "source_run": run_id})


def take_copilot(args, directory, saved, lease):
    if os.environ.get("HERMES_KANBAN_TASK") or os.environ.get("HERMES_DELEGATED_CHILD_CONTEXT"):
        raise WorkflowError("Take over a Copilot session from the project host")
    if "session_id" not in saved:
        raise WorkflowError("This worker has no saved Copilot conversation. Takeover requires a new managed dispatch.")
    role = saved["role"]
    if role not in ("developer", "reviewer"):
        raise WorkflowError("Invalid saved Copilot worker role")
    session_id = UUID(saved["session_id"])
    show = read_card_data(args)
    if show["task"]["status"] == "running":
        raise WorkflowError("The managed worker is still live")
    try:
        workspace = worker_workspace(args, show["task"], role)
        if not saved["workspace"]:
            raise WorkflowError("The scratch filesystem did not provide a stable directory identity")
        if workspace_identity(workspace) != saved["workspace"]:
            raise WorkflowError("The original Copilot workspace changed")
    except (OSError, ValueError, WorkflowError) as error:
        raise WorkflowError(f"The original Copilot workspace is unavailable: {error}") from error

    if (directory / f"{role}-correction.json").exists():
        raise WorkflowError("Settle the pending worker result correction before taking over its Copilot session")
    home = hermes_home()
    overrides = read_card_settings(args).get(role, {})
    checkout = recorded_repository(home)
    settings = read_worker(checkout, args.worker)
    agent, _, _, host_mode = worker_launch(home, settings, overrides)
    _, unsafe = launch_options(home, checkout, args.worker, settings, overrides)
    host_mode = host_mode and not unsafe
    links = card_links(show["task"].get("body"))
    policy, use_app, repository = worker_access(home, unsafe, links, require_app=saved["github_app_required"])
    if agent != "copilot" or (policy, host_mode) != (saved["policy"], saved["host_mode"]):
        raise WorkflowError("The Copilot worker policy changed since dispatch")
    if (use_app, repository) != (saved["github_app_required"], saved["repository"]):
        raise WorkflowError("The GitHub credential scope changed since the Copilot dispatch")
    environment = isolated_environment(codex_env(workspace, managed=True, named_worker=True), github=False)
    environment["TERM"] = os.environ.get("TERM", "dumb")
    with codex_environment(environment, home, require_app=use_app, repository=repository) as env:
        return resume_copilot(workspace, saved["model"], directory, lease,
                              policy=policy, private_paths=copilot_private_paths(args, home, policy),
                              environment=env, token=copilot_token(home, os.environ), host_mode=host_mode,
                              effort=saved["effort"], session_id=session_id, history=directory / COPILOT_HISTORY,
                              on_join=partial(record_copilot_takeover, args, saved["run_id"]))


def resume_worker(args, directory, lease, show, links):
    thread = saved_thread(directory)
    if not thread:
        raise WorkflowError("This card has no saved Codex thread")
    if (history := open_rollout(str(UUID(thread["thread_id"])), archived_only=True)) is not None:
        history.close()
        raise WorkflowError("The saved Codex thread is archived. Run the same command without --take to view it.")
    role = thread.get("role")
    if role is None and type(thread.get("run_id")) is int:
        run_id = thread["run_id"]
        if any(run["id"] == run_id and run["profile"] == args.worker for run in show.get("runs", [])):
            role = claimed_role(show, run_id)
    if role not in ("developer", "reviewer"):
        raise WorkflowError("The saved Codex run has no recorded worker role. View its transcript without --take.")
    if not thread.get("cwd"):
        raise WorkflowError("The saved Codex run has no recorded working directory. View its transcript without --take.")
    if show["task"]["id"] != args.card:
        raise WorkflowError("The saved Codex session does not match the selected card")
    workspace = worker_workspace(args, show["task"], role, saved_cwd=thread["cwd"])
    home = hermes_home()
    card_settings = read_card_settings(args).get(role, {})
    checkout = recorded_repository(home)
    settings = read_worker(checkout, args.worker)
    preset = settings.get("agent", "codex")
    agent = card_settings.get("agent", preset)
    unsafe = (card_settings["unsafe"] if "unsafe" in card_settings else
              agent == preset == "codex" and approved_unsafe(home, checkout, args.worker, settings))
    sandbox, require_app, repository = worker_access(home, unsafe, links,
                                                    require_app=saved_app_work(thread, load(directory / "work.json", {})))
    policy = "Unsafe" if unsafe else "managed"
    permissions, overrides = codex_permissions(args, workspace, sandbox)
    environment = codex_env(workspace, managed=not unsafe or require_app, named_worker=True)
    log_path = directory / "operator-app-server.log"
    effective = "unavailable"
    try:
        with (
            codex_environment(environment, home, require_app=require_app, repository=repository) as env,
            admit_startup() as launched,
        ):
            if not workspace.is_dir():
                workspace.mkdir(parents=True, mode=0o700)
                print(f"Recreated the empty card scratch directory at {workspace}.", file=sys.stderr)
            with app_server(workspace, env, log_path, lease_fd=lease.fileno(),
                            config_overrides=overrides) as (client, endpoint):
                thread_id = client.resume_thread(thread["thread_id"], workspace, None, **permissions,
                                                 developer_instructions=signing_instructions(args.worker, None))
                effective = verify_codex_permissions(client, permissions)
                launched()
                print(f"Saved Codex permissions: {policy} ({effective})." if not unsafe else
                      f"Saved Codex permissions: {effective}.", file=sys.stderr, flush=True)
                # The remote terminal resumes the already loaded thread on this server.
                command = ["codex", "--remote", f"unix://{endpoint}", "resume", thread_id]
                result = subprocess.run(command, env=env)
    except (WorkflowError, OSError, WebSocketException) as error:
        raise WorkflowError(f"Unable to open saved Codex session with {policy} permissions. "
                            f"Effective Codex permissions: {effective}. {error}") from error
    return result.returncode if result.returncode >= 0 else 128 - result.returncode


def session_run(args, run_id=None):
    database = board_database(hermes_home(), args.board)
    if not database.is_file():
        return None
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        return db.execute("""
            SELECT r.id, r.status, r.ended_at,
                   COALESCE(r.error, (SELECT json_extract(e.payload, '$.reason') FROM task_events e
                            WHERE e.task_id = r.task_id AND e.run_id = r.id
                              AND e.kind IN ('blocked', 'block_loop_detected')
                            ORDER BY e.id DESC LIMIT 1)) AS error,
                   r.status = 'running' AND t.status = 'running' AND t.assignee = r.profile
                     AND COALESCE(t.current_run_id, r.id) = r.id AS active,
                   EXISTS (SELECT 1 FROM task_runs newer WHERE newer.task_id = r.task_id
                           AND newer.profile = r.profile AND newer.id > r.id) AS superseded,
                   (SELECT e.payload FROM task_events e WHERE e.task_id = r.task_id AND e.run_id = r.id
                    AND e.kind = 'claimed' ORDER BY e.id DESC LIMIT 1) AS claim
            FROM task_runs r JOIN tasks t ON t.id = r.task_id
            WHERE r.task_id = ? AND r.profile = ? AND r.id = COALESCE(?, r.id)
            ORDER BY r.id DESC LIMIT 1
        """, (args.card, args.worker, run_id)).fetchone()


def session_agent(args, card, directory, run, copilot):
    run_id = run["id"]
    progress = load(card / "runs" / str(run_id) / "worker-progress.json", {})
    if progress.get("run_id") == run_id and progress.get("agent") in {"codex", "copilot"}:
        return progress["agent"]
    if copilot.get("run_id") == run_id:
        return "copilot"
    thread = saved_thread(directory) or {}
    if thread.get("run_id") == run_id:
        return "codex"
    claim = json.loads(run["claim"] or "{}") or {}
    role = "reviewer" if claim.get("source_status") == "review" else "developer"
    overrides = read_card_settings(args).get(role, {})
    settings = profile_worker_settings(hermes_home(), args.worker)
    return overrides.get("agent", settings.get("agent", "codex"))


def view_copilot(args, run_dir, run_id, run, *, launched):
    secrets = credential_values(os.environ)

    def show(text, file=sys.stdout):
        print(copilot_display_text(text, secrets), file=file, flush=True)

    sequence = 0
    previous_state = None
    while True:
        observation = load(run_dir / COPILOT_VIEW, {})
        events = observation.get("events", [])
        last_at = events[-1]["at"] if events else None
        result = load(run_dir / "worker-result.json")
        # Native routing can settle the claim just before the launcher saves its result.
        saving_result = (run and not run["active"] and not run["superseded"] and run["ended_at"]
                         and time.time() - run["ended_at"] < 2 and (run_dir / "worker-started.json").is_file())
        finished = result is not None or not run or run["superseded"] or (not run["active"] and not saving_result)
        response = ""
        if finished:
            status = run["status"] if run and not run["active"] else (result or {}).get("status", "saved")
            state = f"settled ({status})"
            try:
                response = (run_dir / "worker-response.json").read_text(encoding="utf-8").strip()
            except FileNotFoundError:
                pass
        elif not run["active"] or observation.get("phase") == "finishing":
            state = "finishing"
        elif tool := observation.get("waiting"):
            state = f"running, waiting on {tool}"
        elif events:
            state = "running"
        elif observation.get("phase") == "running" or (not observation and launched):
            state = "running, no Copilot output yet"
        else:
            state = "starting"
        # Older saved views wrote only the response to stdout.
        legacy_response = response and not observation
        info = sys.stderr if legacy_response else sys.stdout
        if state != previous_state:
            suffix = f". Last Copilot progress at {last_at}" if last_at else ""
            show(f"Copilot run {run_id} is {state}{suffix}.", info)
            previous_state = state
        for event in events:
            if event["sequence"] > sequence:
                show(f"[{event['at']}] {event['text']}")
                sequence = event["sequence"]
        if finished:
            reason = (result or {}).get("reason") or (run["error"] if run else None)
            if reason:
                show("Worker result: " + reason.removesuffix(f" See {run_dir / 'copilot.log'}"), info)
            if response:
                show(response if legacy_response else f"Final Copilot response\n{response}")
            elif not events:
                show("This run settled without a Copilot transcript.")
            else:
                show("No final Copilot response was saved.")
            if run and run["superseded"]:
                show("A newer run exists for this worker. Reopen the viewer to follow it.", info)
            return
        time.sleep(0.5)
        run = session_run(args, run_id)


def connect(args):
    card = card_dir(args, create=False)
    directory = worker_directory(card, args.worker)
    copilot = load(directory / COPILOT_RUN)
    if getattr(args, "forget_copilot", False):
        if not copilot:
            raise WorkflowError("This card has no saved Copilot dispatch for the requested worker")
        with lock(card / "run.lock", blocking=False) as lease:
            if lease is None:
                raise WorkflowError("The card already has an active worker or operator session")
            (directory / COPILOT_HISTORY).unlink(missing_ok=True)
        return
    if not args.take:
        try:
            run = session_run(args)
            if run and session_agent(args, card, directory, run, copilot or {}) == "copilot":
                run_id = run["id"]
                return view_copilot(args, card / "runs" / str(run_id), run_id, run,
                                    launched=(copilot or {}).get("run_id") == run_id)
            if not run and copilot:
                run_id = copilot["run_id"]
                return view_copilot(args, card / "runs" / str(run_id), run_id, None, launched=True)
            return view_session(directory)
        except KeyboardInterrupt:
            return 130
    if not directory.is_dir():
        raise WorkflowError("This card has no saved session for the requested worker")
    if os.environ.get("HERMES_KANBAN_TASK") or os.environ.get("HERMES_DELEGATED_CHILD_CONTEXT"):
        raise WorkflowError("Take control of a worker session from the Hermes host")
    deadline = time.monotonic() + 15
    while True:
        with lock(card / "run.lock", blocking=False) as lease:
            copilot = load(directory / COPILOT_RUN)
            if copilot:
                if lease is None:
                    raise WorkflowError("The card already has an active worker or operator session")
                return take_copilot(args, directory, copilot, lease)
            if lease is not None:
                show = read_card_data(args)
                links = card_links(show["task"].get("body"))
                return resume_worker(args, directory, lease, show, links)
        attach_live(directory, named_worker=True)
        if time.monotonic() >= deadline:
            raise WorkflowError("The requested worker session is busy or is still starting")
        time.sleep(0.25)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("run", "recover", "supersede", "connect"):
        action = actions.add_parser(name, allow_abbrev=name != "connect")
        action.add_argument("worker", type=profile_name)
        action.add_argument("card")
        if name in ("run", "recover", "supersede"):
            action.add_argument("run_id", type=int)
            if name == "supersede":
                action.add_argument("reason")
        else:
            action.description = "View a worker response or open an exclusive interactive session."
            mode = action.add_mutually_exclusive_group()
            mode.add_argument("--take", action="store_true", help="open an exclusive interactive worker session")
            mode.add_argument("--forget-copilot", action="store_true", help="delete saved Copilot conversation state")
        action.add_argument("--board", default=os.environ.get("HERMES_KANBAN_BOARD") or "default")
    args = parser.parse_args()
    try:
        handlers = {"run": run, "recover": queue_recovery, "supersede": supersede_recovery, "connect": connect}
        return handlers[args.action](args) or 0
    except HostResourcePressure as error:
        emit(error.result)
        return os.EX_TEMPFAIL
    except (WorkflowError, OSError, ValueError, KeyError, sqlite3.Error, WebSocketException) as error:
        emit({"status": "blocked", "reason": str(error)})
        return 1


if __name__ == "__main__":
    sys.exit(main())
