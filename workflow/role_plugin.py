"""Expose project memory and dedicated workflow tools to Hermes."""
# Copyright (c) 2026

from concurrent.futures import Future
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from threading import Lock, Thread

if __package__:
    from .card_attention import MARKER, coordinator_decision
    from .comment_text import plain_comment
else:
    from card_attention import MARKER, coordinator_decision
    from comment_text import plain_comment


# Return before Hermes's default 420-second tool deadline. The subprocess
# retains its original run identity and manages Codex termination.
NAMED_WORKER_WAIT = 390


DELIVERY_TOOLSET = "hermes_kanban_delivery"
MEMORY_TOOLSET = "hermes_kanban_memory"
MEMORY = "hermes_project_memory"


def reopen_conflicted_card(verification, *, actor="workflow"):
    from hermes_cli import kanban_db as board, kanban_db_connect

    card = verification["card"]
    reviewer_run = verification["review_run_id"]
    implementer = verification["implementer"]
    if not implementer:
        raise ValueError("The reviewed handoff has no implementer to resume it")
    with kanban_db_connect.connect_closing(db_path=Path(verification["database"])) as conn:
        with board.write_txn(conn):
            task = board.get_task(conn, card)
            completion = conn.execute(
                "SELECT run_id FROM task_events WHERE task_id = ? AND kind = 'completed' ORDER BY id DESC LIMIT 1",
                (card,),
            ).fetchone()
            if (task is None or task.status != "done" or task.title.startswith(MARKER) or task.claim_lock or completion is None
                    or completion["run_id"] != reviewer_run):
                raise ValueError("The Done card or its review changed while checking the conflict")
            status = board._landing_status_after_parents(conn, card)
            conn.execute(
                "UPDATE tasks SET status = ?, assignee = ?, current_run_id = NULL, completed_at = NULL "
                "WHERE id = ?",
                (status, implementer, card),
            )
            reason = verification["reason"]
            board.add_comment(conn, card, actor, plain_comment(reason))
            board._append_event(conn, card, "status", {"status": status, "reason": reason})
            board._append_event(conn, card, "review_reopened", {"status": status, "implementer": implementer})
            changes = board.invalidate_descendants_for_parent_reopen(conn, card, author=actor)
        for pid, claim_lock, started_at in changes["terminations"]:
            board._terminate_reclaimed_worker(pid, claim_lock, started_at=started_at)
    return {"status": status, "card": card, "assignee": implementer, "reason": reason}


def requeue_session_restart(verification, *, actor="workflow"):
    from hermes_cli import kanban_db as board, kanban_db_connect
    from hermes_cli.kanban_db_dispatch import check_respawn_guard

    card = verification["card"]
    evidence = verification.get("status") == "evidence_pending"
    assignee = verification["profile"]
    with kanban_db_connect.connect_closing(db_path=Path(verification["database"])) as conn:
        task = board.get_task(conn, card)
        run = board.latest_run(conn, card)
        if (task is None or task.title.startswith(MARKER) or task.assignee != assignee
                or task.current_run_id or task.claim_lock
                or run is None or run.profile != assignee or run.id != verification["run_id"]
                or run.outcome != verification["outcome"]):
            raise ValueError("The card or its implementation run changed while preparing session recovery")
        if task.status == "blocked":
            moved = board.unblock_task(conn, card)
        elif task.status == "triage":
            moved = board.specify_triage_task(conn, card)
        else:
            moved = False
        current = board.get_task(conn, card)
        if current is None or current.status not in {"ready", "todo"} or current.assignee != assignee:
            raise ValueError("Hermes could not return the card to its implementer's dispatch queue")
        if moved or verification["first_request"]:
            note = verification["reason"] if evidence else (f"Recovering the Codex session for run {run.id}. "
                   f"{verification['reason']}\n\nStart a fresh session using the current Worker links and existing checkout.")
            board.add_comment(conn, card, actor, plain_comment(note))
        result = {"status": current.status, "card": card}
        if evidence:
            result["run_mode"] = "evidence-only"
        else:
            result.update(codex_session="restart", previous_thread_id=verification["thread_id"])
        if current.status == "ready" and (hold := check_respawn_guard(conn, card, lane="ready")):
            result["dispatch_hold"] = hold
        return result


def register(context):
    profile_home = Path(__file__).resolve().parents[2]
    if profile_home.parent.name == "profiles":
        profile, home = profile_home.name, profile_home.parents[1]
    else:
        profile, home = "default", profile_home
    marker = home / "kanban-workflow" / "uninstalled"
    if marker.exists() or marker.is_symlink():
        return
    command = [str(home / "workflow-venv" / "bin" / "python"),
               str(home / "kanban-workflow" / "roles.py"), "--profile", profile]
    delivery = [command[0], str(home / "kanban-workflow" / "role_evidence.py")]

    def run_json(argv, *, data=None, timeout=360):
        source = {"stdin": subprocess.DEVNULL} if data is None else {"input": json.dumps(data, ensure_ascii=False)}
        try:
            result = subprocess.run(argv, cwd=home, **source, capture_output=True, text=True, timeout=timeout)
            return json.loads(result.stdout)
        except (ValueError, OSError, subprocess.SubprocessError):
            return {"status": "blocked", "reason": "The workflow operation did not return valid JSON"}

    def invoke(action, arguments=(), *, data=None):
        return run_json([*command, action, *arguments], data=data)

    history_command = [command[0], str(home / "kanban-workflow" / "profile_history.py")]

    def record_turn(action, session_id, turn_id, **fields):
        if not session_id or not turn_id:
            return
        try:
            event = {"action": action, "profile": profile, "key": json.dumps([session_id, turn_id]), **fields}
            result = subprocess.run(history_command, cwd=home, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    input=json.dumps(event), text=True,
                                    timeout=30 if action == "report" else 8, check=True)
            return result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            logging.getLogger(__name__).warning("Workflow profile history could not record %s", action)

    def report_turn(session_id=None, turn_id=None, assistant_response=None, **_):
        if isinstance(assistant_response, str):
            receipt = assistant_response.rstrip().rpartition("\n")[2]
            if len(receipt) <= 512 and receipt.startswith("Workflow report: "):
                record_turn("report", session_id, turn_id, receipt=receipt)

    def finish_turn(session_id=None, turn_id=None, completed=None, failed=False, interrupted=False, **_):
        outcome = ("interrupted" if interrupted else "failed" if failed else
                   "completed" if completed is True else "unavailable")
        record_turn("finish", session_id, turn_id, outcome=outcome)

    def load_project_context(model=None, session_id=None, turn_id=None, platform=None, user_message=None, **_):
        marker = re.match(r"Workflow scheduled turn ([0-9a-f]{32})\n\n", user_message or "") if isinstance(
            user_message, str) else None
        entry = record_turn("begin", session_id, turn_id, kind="scheduled" if platform == "cron" else "manual",
                            nonce=marker[1] if marker else "")
        result = invoke("workprompt-read", (f"--model={model}",) if model else ())
        if not isinstance(result, dict):
            result = {"status": "blocked", "reason": "The workflow did not return valid project context"}
        if result.get("status") == "blocked":
            return {"action": "block", "message": f"Could not load the {profile} project context. {result['reason']}"}
        context_text = result.get("context") or ""
        if entry and re.fullmatch(r"[0-9a-f]{32}", entry):
            context_text += (f"\n\nWorkflow turn reference {entry}. If project instructions call for an external "
                             "turn report, use this reference to check for a prior copy, preserve earlier reports, "
                             "exclude credentials and logs, and publish Markdown with the exact heading "
                             f"'## Workflow turn {entry}' followed by the report. Verify publication and end "
                             "with 'Workflow report: URL' on its own line. For a shared Wiki page, use "
                             f"the '#workflow-turn-{entry}' link.")
        return {"context": context_text} if context_text else None

    memory_fields = {"expected_revision": {"type": "string"}, "facts": {"type": "object"},
                     "escalations": {"type": "object"}}

    def project_memory(args, **_):
        action = args.get("action")
        if action == "read" and set(args) == {"action"}:
            result = invoke("memory-read")
        elif action == "commit" and set(args) == {*memory_fields, "action"}:
            result = invoke("memory-commit", data={key: args[key] for key in memory_fields})
        else:
            result = {"status": "blocked", "reason": "Read project memory or supply its revision, facts, and escalations"}
        return json.dumps(result, ensure_ascii=False)

    context.register_tool(name=MEMORY, toolset=MEMORY_TOOLSET, handler=project_memory, schema={
        "name": MEMORY,
        "description": "Read or commit this profile's durable facts and escalations. "
                       "Use the project-memory skill for the update procedure.",
        "parameters": {
            "type": "object", "additionalProperties": False, "required": ["action"],
            "properties": {"action": {"type": "string", "enum": ["read", "commit"]}, **memory_fields},
        },
    })
    context.register_skill(
        "project-memory", home / "kanban-workflow/code/skills/project-memory/SKILL.md",
        "Save durable project facts, log recurring problems, and review memory and escalations.",
        {"metadata": {"hermes": {"requires_tools": [MEMORY]}}},
    )
    context.register_hook("pre_llm_call", load_project_context)
    context.register_hook("post_llm_call", report_turn)
    context.register_hook("on_session_end", finish_turn)

    # Terminal children intentionally lose Kanban worker identity in Hermes.
    # Only the dispatched profile's in-process tool can start its own worker.
    def dispatcher_task():
        try:
            from agent.delegation_context import owned_kanban_task
        except ImportError:
            return ""
        return owned_kanban_task()

    def can_run_named_worker():
        return bool(dispatcher_task() and os.environ.get("HERMES_PROFILE") == profile)

    try:
        from tools.registry import no_cache_check_fn
    except ImportError:
        pass
    else:
        no_cache_check_fn(can_run_named_worker)

    named_workers = {}
    named_workers_lock = Lock()

    def run_named_worker(args, **_):
        if args or not can_run_named_worker():
            return json.dumps({"status": "blocked", "reason": "Only the dispatched profile can launch its own worker"})
        card = dispatcher_task()
        run = os.environ.get("HERMES_KANBAN_RUN_ID", "")
        board = os.environ.get("HERMES_KANBAN_BOARD", "")
        if not (re.fullmatch(r"t_[0-9a-f]+", card) and re.fullmatch(r"[1-9][0-9]*", run)
                and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", board)):
            return json.dumps({"status": "blocked", "reason": "Invalid dispatcher worker context"})
        key = (board, card, run)
        with named_workers_lock:
            future = named_workers.get(key)
            if future is None:
                # The dispatcher may stop waiting independently of the managed worker.
                future = Future()
                named_workers[key] = future

                def launch():
                    try:
                        result = run_json([command[0], str(home / "kanban-workflow" / "worker.py"),
                                           "run", profile, card, run, "--board", board], timeout=None)
                    except Exception as error:
                        future.set_exception(error)
                    else:
                        future.set_result(result)

                Thread(target=launch, daemon=True).start()
        try:
            result = future.result(timeout=NAMED_WORKER_WAIT)
        except TimeoutError:
            result = {"status": "pending", "run_id": int(run),
                      "reason": "The caller stopped waiting. The named worker is still running. "
                                "Call hermes_run_named_worker again to wait for this dispatch."}
        return json.dumps(result, ensure_ascii=False)

    context.register_tool(name="hermes_run_named_worker", toolset="kanban", handler=run_named_worker,
                          check_fn=can_run_named_worker, schema={"name": "hermes_run_named_worker",
                          "description": "Run and route the named worker for this dispatched card only.",
                          "parameters": {"type": "object", "properties": {}, "additionalProperties": False}})

    def protect_pending_worker(tool_name="", args=None, **_):
        if tool_name != "kanban_block" or not can_run_named_worker():
            return
        card = dispatcher_task()
        board = os.environ.get("HERMES_KANBAN_BOARD", "")
        run = os.environ.get("HERMES_KANBAN_RUN_ID", "")
        arguments = args or {}
        if arguments.get("task_id") not in (None, card) or arguments.get("board") not in (None, board):
            return
        with named_workers_lock:
            future = named_workers.get((board, card, run))
        if future is not None and not future.done():
            return {"action": "block", "message": "The named worker is still running. "
                    "Call hermes_run_named_worker again to wait for this dispatch."}

    context.register_hook("pre_tool_call", protect_pending_worker)

    def verify_review_references(tool_name="", args=None, **_):
        if tool_name != "kanban_request_review":
            return
        card = os.environ.get("HERMES_KANBAN_TASK", "")
        run = os.environ.get("HERMES_KANBAN_RUN_ID", "")
        board = os.environ.get("HERMES_KANBAN_BOARD", "")
        arguments = args or {}
        if (not re.fullmatch(r"t_[0-9a-f]+", card) or not re.fullmatch(r"[1-9][0-9]*", run)
                or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", board)
                or arguments.get("task_id") not in (None, card)
                or arguments.get("board") not in (None, board)):
            return
        runtime = home / "kanban-workflow"
        path = runtime / "cards" / board / card / "runs" / run / "result.json"
        try:
            saved = json.loads(path.read_text())
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            return {"action": "block", "message": "Could not read the saved implementation handoff"}
        if saved.get("status") == "blocked":
            return {"action": "block", "message": saved.get("reason") or "The saved Codex run is blocked"}
        if draft := saved.get("metadata", {}).get("evidence_draft"):
            metadata = arguments.get("metadata") or {}
            if (metadata.get("evidence_draft") != draft or metadata.get("pull_requests") or metadata.get("pr_url")
                    or not metadata.get("artifact_attachment_ids")):
                return {"action": "block", "message": "Carry the exact evidence_draft and attached test receipts into Review. "
                        "Leave publication metadata empty for an evidence-only run."}
        writeback = saved.get("references_writeback", {})
        if writeback.get("status") == "failed":
            reason = writeback.get("reason") or "No verification receipt"
            return {"action": "block", "message": f"Could not record the verified PR links. {reason}"}
        if writeback.get("status") != "pending":
            return
        result = run_json([command[0], str(runtime / "kanban.py"), "references", card, run, "--board", board],
                          timeout=20)
        receipt = result.get("references_writeback", {})
        if receipt.get("status") != "verified":
            reason = receipt.get("reason") or result.get("reason") or "No verification receipt"
            return {"action": "block", "message": f"Could not record the verified PR links. {reason}"}

    context.register_hook("pre_tool_call", verify_review_references)

    def register_card_tool(name, description, fields, handler, *, toolset=DELIVERY_TOOLSET):
        properties = {"task_id": {"type": "string", "pattern": "^t_[0-9a-f]+$"}, **fields}

        def handle(args, **_):
            if not isinstance(args, dict) or set(args) != properties.keys() or any(
                not isinstance(value, str) for value in args.values()
            ):
                return json.dumps({"status": "blocked", "reason": "Supply the required string fields for this tool"})
            try:
                result = handler(args)
            except (KeyError, ValueError, sqlite3.Error) as error:
                result = {"status": "blocked", "reason": str(error)}
            return json.dumps(result, ensure_ascii=False)

        schema = {"name": name, "description": description, "parameters": {
            "type": "object", "additionalProperties": False, "required": list(properties),
            "properties": properties,
        }}
        context.register_tool(name=name, toolset=toolset, schema=schema, handler=handle,
                              **({"default_platforms": ["cron"]} if toolset == DELIVERY_TOOLSET else {}))

    def apply_coordinator_decision(decision, args):
        from hermes_constants import get_hermes_home

        if (get_hermes_home().resolve() != profile_home or os.environ.get("HERMES_KANBAN_TASK")
                or os.environ.get("HERMES_DELEGATED_CHILD_CONTEXT") or dispatcher_task()):
            raise ValueError("Only the active Coordinator profile can make this decision")
        scope = invoke("coordination-context")
        if scope.get("status") == "blocked":
            return scope
        if scope.get("profile") != profile:
            raise ValueError("Only the configured Coordinator profile can make this decision")
        card = args["task_id"]
        if not re.fullmatch(r"t_[0-9a-f]+", card):
            raise ValueError("Supply a Kanban card ID")
        return coordinator_decision(Path(scope["database"]), card, profile, decision,
                                    **{key: value for key, value in args.items() if key != "task_id"})

    reason = {"type": "string", "description": "Verified reason for this decision."}
    register_card_tool("hermes_escalate_to_operator",
                       "Confirm an operator prerequisite and hold the card for that action. Coordinator only.",
                       {"action": {"type": "string", "description": "Specific operator decision, permission or action."},
                        "reason": reason,
                        "next_step": {"type": "string", "description": "What resumes after the prerequisite is met."}},
                       lambda args: apply_coordinator_decision("escalate", args), toolset="kanban")
    register_card_tool("hermes_clear_operator_escalation",
                       "Record how a confirmed operator prerequisite was resolved. Leaves the lane in place. Coordinator only.",
                       {"reason": reason}, lambda args: apply_coordinator_decision("clear", args), toolset="kanban")
    register_card_tool("hermes_resolve_coordinator_attention",
                       "Record how the current technical alert was routed or resolved. Leaves the lane in place. Coordinator only.",
                       {"alert_event": {"type": "string", "description": "Event ID from the current Coordinator alert."},
                        "reason": reason}, lambda args: apply_coordinator_decision("resolve", args), toolset="kanban")


    def restart_codex(args):
        result = invoke("restart-session", ("--", args["task_id"], args["reason"]))
        return requeue_session_restart(result, actor=profile) if result.get("status") == "restart_pending" else result

    def handoff_recovery(action, args, *extra):
        return run_json([command[0], str(home / "kanban-workflow" / "worker.py"),
                         action, "--board", args["board"], "--",
                         args["worker"], args["task_id"], args["source_run"], *extra])

    def merge_reviewed_pr(args):
        return run_json([*delivery, "merge", "--method", args["method"], "--", args["task_id"], args["pr_url"]])

    def return_merge_conflict(args):
        result = run_json([*delivery, "rework-conflict", "--", args["task_id"], args["pr_url"]])
        return reopen_conflicted_card(result, actor=profile) if result.get("status") == "merge_conflict" else result

    def archive_delivered_card(args):
        return run_json([*delivery, "archive", "--", args["task_id"]])

    url = {"type": "string", "description": "Full GitHub pull request URL from the card's review."}
    register_card_tool("hermes_restart_codex_session",
                       "Queue a fresh Codex conversation for a settled card, keeping its checkout and draft.",
                       {"reason": {"type": "string", "description": "Observed failure and why a fresh session will help."}},
                       restart_codex)
    handoff_fields = {"board": {"type": "string"}, "worker": {"type": "string"},
                      "source_run": {"type": "string", "pattern": "^[1-9][0-9]*$"}}
    register_card_tool("hermes_recover_worker_handoff",
                       "Queue handoff-only recovery of a verified publication on a settled card.",
                       handoff_fields, lambda args: handoff_recovery("recover", args))
    register_card_tool("hermes_supersede_worker_handoff",
                       "Record why a verified publication can no longer be handed off on a settled card.",
                       {**handoff_fields, "reason": {"type": "string"}},
                       lambda args: handoff_recovery("supersede", args, args["reason"]))
    register_card_tool("hermes_merge_reviewed_pr",
                       "Merge a PR on a Done card after verifying its reviewed head, approval, final branch, and checks.",
                       {"pr_url": url, "method": {"type": "string", "enum": ["merge", "squash", "rebase"]}},
                       merge_reviewed_pr)
    register_card_tool("hermes_return_merge_conflict",
                       "Return a Done card to its recorded implementer when GitHub confirms a conflict on the exact accepted PR.",
                       {"pr_url": url}, return_merge_conflict)
    register_card_tool("hermes_archive_delivered_card",
                       "Archive a Done card after verifying that all its accepted PRs landed and preserving its evidence.",
                       {}, archive_delivered_card)
