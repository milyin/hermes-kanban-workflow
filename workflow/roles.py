"""Operate the Hermes Kanban board and run project profiles."""
# Copyright (c) 2026

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
from types import SimpleNamespace

from websockets.exceptions import WebSocketException

from board_settings import board_settings
from codex_session import WorkflowError
from deployment import board_database, configured_board
from github_signature import model_id, signing_instructions
from kanban import (CARD_PATTERN, SESSION_RESTART, board_comment, board_event, board_write, card_dir,
                    emit, hermes_home, load, lock,
                    pending_session_restart, references_db, save, saved_thread, workprompt_context,
                    workprompt_repository, workprompt_snapshot)
from profile_names import installed_profile_names, profile_name
from repository import PR_PATTERN, command, git


DEFAULT_IMPLEMENTER = "developer"
MEMORY_TOOLSET = "hermes_kanban_memory"
WORKFLOW_TOOLSETS = {
    # Existing schedule overrides can resolve to the native board tools.
    "hermes_kanban_role": "kanban",
    "hermes_kanban_plan": "kanban",
    "hermes_restart_codex_session": "hermes_kanban_delivery",
    "hermes_merge_reviewed_pr": "hermes_kanban_delivery",
    "hermes_return_pr_for_rework": "hermes_kanban_delivery",
    "hermes_return_merge_conflict": "hermes_kanban_delivery",
    "hermes_integrate_release_branch": "hermes_kanban_delivery",
    "hermes_resolve_release_integration": "hermes_kanban_delivery",
    "hermes_archive_delivered_card": "hermes_kanban_delivery",
    "hermes_project_memory": MEMORY_TOOLSET,
}
ROLE_TOOLSETS = f"kanban,terminal,file,skills,{MEMORY_TOOLSET}"
PROJECT_DOCUMENT_ACTIONS = {"workprompt-read", "memory-read", "memory-commit"}
BOARD_ACTIONS = {"project", "document", "list", "show", "attachments",
                 "comment", "create", "assign", "edit", "link", "promote", "schedule", "unblock",
                 "reopen-review", "escalate", "clear-escalation", "restart-session",
                 "attention", "alert", "acknowledge-attention"}
MARKER = "NEEDS YOU: "
ATTENTION = "COORDINATOR ATTENTION: "
ATTENTION_REASONS = {
    "routing": "Check the latest routing receipt.",
    "publication": "Check linked publication and the saved worker result.",
    "review": "Check the linked review evidence and verdict.",
}
OPERATOR_REQUIRED = "Operator action required. See the linked source."


def installation_root():
    return hermes_home().parent


def policy():
    from deployment import configured_board
    from project_policy import project_repositories

    home = hermes_home()
    return {**project_repositories(home), "board": configured_board(home)}


def kanban(*arguments, profile="default"):
    from deployment import environment

    return command(["hermes", "-p", profile, "kanban", "--board", policy()["board"], *arguments],
                   env=environment(installation_root()))


def show(card):
    return json.loads(kanban("show", "--json", "--", card))


def card_id(value):
    if not CARD_PATTERN.fullmatch(value):
        raise argparse.ArgumentTypeError("Provide a Kanban card ID")
    return value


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


def hold_card(db, card, task, reason, *, refresh=False):
    status = task["status"]
    if status == "triage":
        return
    if status == "blocked" and not refresh:
        prior = db.execute(
            "SELECT kind FROM task_events WHERE task_id = ? AND kind IN ('blocked', 'unblocked') "
            "ORDER BY id DESC LIMIT 1", (card,),
        ).fetchone()
        if prior and prior["kind"] == "blocked":
            return

    # Hermes restores the review queue from the newest lifecycle event on unblock.
    source = status
    if status in {"todo", "blocked"}:
        latest = db.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind IN "
            "('blocked', 'block_loop_detected', 'dependency_wait', 'gave_up', 'unblocked', "
            "'changes_requested', 'review_reopened', 'status', 'reclaimed', 'stale', "
            "'timed_out', 'crashed', 'spawn_failed', 'rate_limited') ORDER BY id DESC LIMIT 1",
            (card,),
        ).fetchone()
        try:
            payload = json.loads(latest["payload"] or "{}") if latest else {}
        except json.JSONDecodeError:
            payload = {}
        if isinstance(payload, dict) and any(
            payload.get(key) == "review" for key in ("resume_status", "retry_status", "source_status")
        ):
            source = "review"

    db.execute("UPDATE tasks SET status = 'blocked', block_kind = 'needs_input', "
               "block_recurrences = MAX(1, block_recurrences), scheduled_until = NULL WHERE id = ?", (card,))
    board_event(db, card, "blocked", {"kind": "needs_input", "source_status": source, "reason": reason})


def preserve_legacy_holds(database):
    """Apply the native hold to cards marked by older workflow versions."""
    try:
        database.lstat()
    except FileNotFoundError:
        return
    if not database.is_file() or database.resolve() != database:
        raise ValueError(f"Cannot preserve legacy operator holds outside the managed board database: {database}")
    with board_write(database) as db:
        tasks = db.execute(
            "SELECT id, status, claim_lock, current_run_id, worker_pid FROM tasks "
            "WHERE substr(title, 1, ?) = ? AND status NOT IN ('triage', 'done', 'archived') ORDER BY id",
            (len(MARKER), MARKER),
        ).fetchall()
        active = [task["id"] for task in tasks if task["status"] == "running" or task["claim_lock"] is not None
                  or task["current_run_id"] is not None or task["worker_pid"] is not None]
        if active:
            raise ValueError("Stop the gateway and settle the active runs on these operator-held cards "
                             "before retrying the update: " + ", ".join(active))
        for task in tasks:
            hold_card(db, task["id"], task, "Preserved an existing operator escalation during workflow update")


def escalate(args):
    database = references_db(SimpleNamespace(board=policy()["board"], card=args.card))
    with board_write(database) as db:
        task = db.execute("SELECT title, status, claim_lock, current_run_id FROM tasks WHERE id = ?",
                          (args.card,)).fetchone()
        if task is None:
            raise WorkflowError("The card is unavailable")
        title = task["title"]
        marked = title.startswith(MARKER)
        clearing = args.action == "clear-escalation"
        if clearing:
            updated_title = title.removeprefix(MARKER)
        else:
            if (task["status"] not in {"triage", "todo", "ready", "scheduled", "blocked", "review"}
                    or task["claim_lock"] or task["current_run_id"] is not None):
                raise WorkflowError("Escalation requires a settled, unfinished card")
            message = MARKER + OPERATOR_REQUIRED
            hold_card(db, args.card, task, OPERATOR_REQUIRED)
            updated_title = title if marked else MARKER + title
            last = db.execute(
                "SELECT body FROM task_comments WHERE task_id = ? AND body LIKE ? ORDER BY id DESC LIMIT 1",
                (args.card, MARKER + "%"),
            ).fetchone()
            if not marked or not last or last["body"] != message:
                board_comment(db, args.card, args.profile or "operator", message)
        if title != updated_title:
            db.execute("UPDATE tasks SET title = ? WHERE id = ?", (updated_title, args.card))
            board_event(db, args.card, "edited", {"fields": ["title"]})
        updated = dict(db.execute("SELECT * FROM tasks WHERE id = ?", (args.card,)).fetchone())
    if clearing:
        return updated
    return {"task": updated, "held": True, "blocked": updated["status"] == "blocked"}


def coordinator_attention(args):
    home = hermes_home()
    board = configured_board(home)
    database = board_database(home, board)
    pending = """
        SELECT e.id, e.task_id AS card, t.status AS lane, e.payload
        FROM task_events e JOIN tasks t ON t.id = e.task_id
        WHERE t.status <> 'archived' AND e.kind = 'coordinator_attention'
          AND NOT EXISTS (
            SELECT 1 FROM task_events ack
            WHERE ack.task_id = e.task_id AND ack.kind = 'coordinator_attention_acknowledged'
              AND json_extract(ack.payload, '$.event_id') = e.id
        )
    """
    if args.action == "attention":
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            return {"board": board, "alerts": [
                {"event_id": row["id"], "card": row["card"], "lane": row["lane"], **json.loads(row["payload"])}
                for row in db.execute(pending + " ORDER BY e.id")
            ]}

    actor = args.profile or os.environ.get("HERMES_PROFILE") or "default"
    with board_write(database) as db:
        if args.action == "acknowledge-attention":
            if not db.execute(pending + " AND t.id = ? AND e.id = ?", (args.card, args.event_id)).fetchone():
                raise WorkflowError("The alert is no longer pending")
            board_event(db, args.card, "coordinator_attention_acknowledged",
                        {"actor": actor, "event_id": args.event_id})
            return {"status": "acknowledged", "card": args.card}
        text = ATTENTION_REASONS.get(args.text)
        if text is None:
            raise WorkflowError("Choose routing, publication, or review. Record details in the linked source.")
        task = db.execute("SELECT status FROM tasks WHERE id = ?", (args.card,)).fetchone()
        if task is None or task["status"] == "archived":
            raise WorkflowError("Select an active project card")
        message = ATTENTION + text
        if not db.execute(pending + " AND t.id = ? AND json_extract(e.payload, '$.message') = ?",
                          (args.card, message)).fetchone():
            board_comment(db, args.card, actor, message)
            board_event(db, args.card, "coordinator_attention", {"actor": actor, "message": message})
        return {"status": "recorded", "card": args.card}


def administrative_body(body):
    from worker_contract import card_link_section, replace_card_links

    start, end, links = card_link_section(body)
    if body[:start].strip() or body[end:].strip():
        raise WorkflowError("Keep the card body to typed Worker links. Put purpose in the short title and details in the linked source.")
    return replace_card_links(body, links, links, canonical=True)


def create(args):
    if not args.title.strip() or not args.body.strip() or not args.key.strip():
        raise WorkflowError("Specify a title, typed Worker links and a stable idempotency key")
    body = administrative_body(args.body)
    if args.title.strip().startswith(MARKER):
        raise WorkflowError("File a card for dispatch only after the operator hold is resolved")
    flags = ["--workspace", "scratch", "--assignee", DEFAULT_IMPLEMENTER, "--completion-contract", "local-only",
             "--created-by", args.profile or "default",
             "--idempotency-key", args.key, "--priority", str(args.priority), "--body=" + body]
    for parent in args.parent:
        show(parent)
        flags.extend(("--parent", parent))
    new_card = json.loads(kanban("create", "--json", *flags, "--", args.title))
    details = show(new_card["id"])
    if details["task"]["workspace_kind"] != "scratch":
        raise WorkflowError("The card already exists with a different workspace kind")
    if not set(args.parent).issubset(details["parents"]):
        raise WorkflowError("The card does not have the requested dependencies")
    return details["task"]


def project_document(args):
    from project import relative_path
    from workprompts import prompt_commit

    repo = workprompt_repository()
    if repo is None:
        raise WorkflowError("The project workflow repository is unavailable")
    path = relative_path(args.path).as_posix()
    if not path.endswith(".md"):
        raise WorkflowError("Select a tracked Markdown document from the project workflow repository")
    revision = prompt_commit(repo)
    entry = git(repo, "ls-tree", revision, "--", path)
    if not entry.startswith(("100644 blob ", "100755 blob ")):
        raise WorkflowError(f"No tracked Markdown document at {path}")
    return {"revision": revision, "path": path, "text": git(repo, "show", f"{revision}:{path}")}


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
                run = directory / "runs" / str(latest["id"])
                result = load(run / "worker-result.json") or load(run / "result.json", {})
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
        raise WorkflowError("Publish discussion in the linked source. Use roles.py alert for Coordinator routing.")
    if action == "link":
        kanban("link", "--", args.parent, args.card)
        return show(args.card)["parents"]
    if action == "assign":
        if show(args.card)["task"]["status"] == "running":
            raise WorkflowError("Wait for the current worker to settle before reassigning")
        kanban("assign", "--", args.card, args.assignee)
    elif action == "edit":
        if args.body is not None:
            args.body = administrative_body(args.body)
        fields = [f"--{name}={getattr(args, name)}" for name in ("title", "body", "priority")
                  if getattr(args, name) is not None]
        if not fields:
            raise WorkflowError("Supply the card fields to edit")
        kanban("edit", *fields, "--", args.card)
    elif action == "unblock":
        kanban("unblock", "--", args.card)
        if show(args.card)["task"]["title"].startswith(MARKER):
            args.action = "clear-escalation"
            escalate(args)
    elif action == "schedule":
        deadline = (f"--until={args.until}",) if args.until else ()
        kanban("schedule", *deadline, "--", args.card)
    elif action == "reopen-review":
        card = show(args.card)
        if card["task"]["status"] != "review":
            raise WorkflowError("Reopen requires a settled Review card")
        implementer = implementation_handoff(card).get("profile")
        if not implementer:
            raise WorkflowError("The card has no recorded implementer to resume")
        kanban("reopen-review", "--reason=Returned for rework in the linked source.", "--", args.card)
        task = show(args.card)["task"]
        if task["status"] not in {"ready", "todo"} or task["assignee"] != implementer:
            raise WorkflowError("Hermes did not restore the card to its implementer; verify routing before dispatch")
        return task
    else:
        kanban(action, "--", args.card)
    return show(args.card)["task"]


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
        named = saved_thread(directory / "workers" / profile_name(task["assignee"]))
        thread = named or saved_thread(directory)
        work = load(directory / "work.json", {})
        if not thread or (not named and (not work or thread.get("cwd") != work.get("cwd"))):
            raise WorkflowError("There is no saved session and matching checkout for this card")
        run = latest["id"]
        intake_run = thread.get("run_id") if named else work.get("run_id") or thread.get("run_id")
        if not named and (type(intake_run) is not int or not (directory / "runs" / str(intake_run) / "intake.json").is_file()):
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


def private_role_directory(home):
    temporary_root = (home / "cache" / "scratch").resolve()
    markers = (path / ".git" for path in (temporary_root, *temporary_root.parents))
    if (not temporary_root.is_relative_to(home)
            or any(marker.is_symlink() or marker.is_file() or (marker / "HEAD").exists() for marker in markers)):
        raise WorkflowError("The scheduled role requires an isolated working directory outside Git checkouts")
    temporary_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(prefix="hermes-role-context-", dir=temporary_root)


def fresh_role_chat(role, context, instructions, env, *, toolsets, timeout=900, include_model=False, scheduled_home=None):
    if scheduled_home is not None:
        from profile_history import reserve_schedule

        try:
            nonce = reserve_schedule(scheduled_home, role)
        except (OSError, ValueError, sqlite3.Error):
            print("Workflow profile history could not record the schedule origin.", file=sys.stderr)
        else:
            instructions = f"Workflow scheduled turn {nonce}\n\n{instructions}"
    argv = ["hermes", "-p", role]
    usage_file = context / "usage.json"
    if include_model:
        argv.extend(["--usage-file", str(usage_file)])
    argv.extend(["chat", "--in", str(context)])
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
    text = final["text"].strip() + "\n"
    if include_model:
        # Hermes' result event omits the model. The one-shot usage report has the settled turn's model.
        try:
            usage = load(usage_file)
        except (OSError, ValueError):
            usage = None
        return text, model_id(usage.get("model")) if isinstance(usage, dict) else None
    return text


def workflow_code():
    directory = Path(__file__).resolve().parent
    return directory if (directory / "cron.yaml").is_file() else directory / "code"


def default_cron_prompt(filename):
    return (workflow_code() / "cron-prompts" / filename).read_text(encoding="utf-8")


def refresh_memory():
    from deployment import environment

    home = hermes_home()
    root = installation_root()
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
                with private_role_directory(home) as directory:
                    summary = fresh_role_chat(role, Path(directory), instructions, env,
                                              toolsets=f"skills,{MEMORY_TOOLSET}", timeout=300)
                results[role] = {"status": "completed", "summary": summary.strip()}
            except (WorkflowError, OSError, ValueError) as error:
                results[role] = {"status": "blocked", "summary": str(error)}
    return results


def schedule_lock(home, role):
    locks = home / "kanban-workflow" / "schedule-locks"
    locks.mkdir(mode=0o700, parents=True, exist_ok=True)
    return lock(locks / f"{profile_name(role)}.lock", blocking=False)


def scheduled_run(role, prompt, *, toolsets=ROLE_TOOLSETS, scheduled=False):
    role = profile_name(role)
    home = hermes_home()
    root = installation_root()
    from deployment import environment

    with schedule_lock(home, role) as lease:
        if lease is None:
            return {"status": "skipped", "summary": f"Skipped because a {role} run is already active."}
        manifest = policy()
        env = {**environment(root, home=home), "HERMES_ENABLE_PROJECT_PLUGINS": "0"}
        for name in ("HERMES_PROFILE", "HERMES_PROFILE_NAME"):
            env.pop(name, None)
        task = (f"Kanban board: {manifest['board']}\nProject workflow: {workprompt_repository()}\n"
                f"Project repositories: {json.dumps(manifest['repositories'])}\n\n{prompt}")
        with private_role_directory(home) as directory:
            content = fresh_role_chat(role, Path(directory), task, env, toolsets=toolsets,
                                      scheduled_home=home if scheduled else None)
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
            signature = signing_instructions(args.profile, args.model)
            snapshot["context"] = "\n\n".join(filter(None, (workprompt_context(snapshot), guidance, signature)))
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
                         | {"run", "refresh-memory"}):
        p = sub.add_parser(action, allow_abbrev=False)
        if action in {"show", "attachments", "comment", "assign", "edit", "link", "promote",
                      "schedule", "unblock", "reopen-review", "escalate", "clear-escalation", "restart-session",
                      "alert", "acknowledge-attention"}:
            p.add_argument("card", type=card_id)
        if action == "list":
            p.add_argument("--archived", action="store_true")
            p.add_argument("--status", choices=("triage", "todo", "ready", "running", "blocked", "scheduled",
                                                "review", "done", "archived"))
        elif action == "document":
            p.add_argument("path")
        elif action in {"comment", "alert"}:
            p.add_argument("text", choices=ATTENTION_REASONS if action == "alert" else None)
        elif action == "acknowledge-attention":
            p.add_argument("event_id", type=int)
        elif action == "assign":
            p.add_argument("assignee", type=profile_name)
        elif action == "edit":
            p.add_argument("--title")
            p.add_argument("--body")
            p.add_argument("--priority", type=int)
        elif action == "link":
            p.add_argument("parent", type=card_id)
        elif action == "restart-session":
            p.add_argument("reason")
        elif action in {"promote", "schedule", "unblock", "reopen-review"}:
            p.add_argument("reason", nargs="?", help=argparse.SUPPRESS)
            if action == "schedule":
                p.add_argument("--until", help="ISO 8601 wake time")
        elif action == "escalate":
            for legacy_argument in ("question", "recommendation", "after_reply"):
                p.add_argument(legacy_argument, nargs="?", help=argparse.SUPPRESS)
        elif action == "create":
            from worker_contract import LABELS

            p.description = "Create or reuse a Scratch card with native local-only acceptance."
            labels = ", ".join(LABELS.values())
            p.epilog = (f"Include one '## Worker links' section with rows of the form "
                        f"'- TYPE: [label](URL)'. Types: {labels}.")
            p.add_argument("title", help="Short card title")
            p.add_argument("--body", required=True, help="Administrative card body with typed Worker links")
            p.add_argument("--key", required=True, help="Stable source key, e.g. lowercase owner/repo#number")
            p.add_argument("--priority", type=int, default=0, help="Recorded issue priority")
            p.add_argument("--parent", action="append", default=[], type=card_id,
                           help="Prerequisite card ID, repeatable")
        elif action == "run":
            p.add_argument("target_profile", type=profile_name)
            p.add_argument("--prompt", help="Run this prompt instead of the first configured board prompt")
        elif action == "workprompt-read":
            p.add_argument("--model", help="Model reported by the active Hermes turn")
    migrate = sub.add_parser("migrate-review-contracts", allow_abbrev=False,
                             help="Move explicitly selected, settled cards to reviewer-owned acceptance")
    migrate.add_argument("cards", nargs="+", type=card_id)
    return cli


def perform(args):
    action = args.action
    if action == "migrate-review-contracts":
        from contextlib import closing
        from review_contracts import migrate_contracts

        if (args.profile not in (None, "default") or os.environ.get("HERMES_KANBAN_TASK")
                or os.environ.get("HERMES_DELEGATED_CHILD_CONTEXT")):
            raise WorkflowError("Run the contract migration as the deployment operator, outside worker turns")
        board = policy()["board"]
        database = references_db(SimpleNamespace(board=board)).resolve()
        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=5)) as conn:
            migrated = migrate_contracts(conn, args.cards)
        return {"board": board, "migrated": migrated, "completion_contract": "local-only"}
    if action in PROJECT_DOCUMENT_ACTIONS:
        return role_document(args)
    if action == "project":
        return policy()
    if action == "document":
        return project_document(args)
    if action == "create":
        return create(args)
    if action in {"escalate", "clear-escalation"}:
        return escalate(args)
    if action in {"attention", "alert", "acknowledge-attention"}:
        return coordinator_attention(args)
    if action == "restart-session":
        return restart_session(args)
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
