"""Read and update the configured workflow board for the dashboard."""

from contextlib import closing, nullcontext
import json
import re
import sqlite3
import sys
from types import SimpleNamespace

from board_settings import board_settings
from card_attention import ALERT, MARKER, RESOLVED, clear_operator_marker
from card_settings import EFFORTS, ROLES, read_card_settings, settings_path, validate_card_settings
from codex_session import WorkflowError
from deployment import board_database, configured_board
from kanban import CARD_PATTERN, board_event, board_write, emit, hermes_home, load, lock, save, workprompt_repository
from roles import kanban
from worker_contract import LINK_NAMES, card_links, normalize_links
from worker_settings import resolve_worker


ACTIVE = "t.status NOT IN ('done', 'archived')"
RELAUNCH = {"blocked", "scheduled", "todo", "triage"}
CARD_QUERY = f"""
    SELECT t.id, t.title, t.status, t.assignee, t.body, t.claim_lock, t.current_run_id,
           t.last_failure_error, e.kind, e.payload, e.run_id,
           r.id AS latest_run, r.summary, r.error, r.outcome, review.payload AS review,
           attention.id AS alert_event, attention.kind AS alert_kind, attention.payload AS alert,
           escalation.id AS escalation_event, escalation.payload AS escalation
    FROM tasks t
    LEFT JOIN task_events e ON e.id = (
        SELECT id FROM task_events WHERE task_id = t.id AND kind IN (
            'blocked', 'block_loop_detected', 'gave_up', 'timed_out', 'crashed',
            'spawn_failed', 'rate_limited', 'unblocked', 'status', 'claimed', 'scheduled',
            'review_requested', 'changes_requested', 'review_reopened', 'reclaimed',
            'stale', 'dependency_wait', 'promoted', 'promoted_manual')
        ORDER BY id DESC LIMIT 1
    )
    LEFT JOIN task_runs r ON r.id = (
        SELECT id FROM task_runs WHERE task_id = t.id ORDER BY id DESC LIMIT 1
    )
    LEFT JOIN task_events review ON review.id = (
        SELECT id FROM task_events WHERE task_id = t.id AND kind = 'review_requested'
        ORDER BY id DESC LIMIT 1
    )
    LEFT JOIN task_events attention ON attention.id = (
        SELECT id FROM task_events WHERE task_id = t.id AND kind IN ('{ALERT}', '{RESOLVED}')
        ORDER BY id DESC LIMIT 1
    )
    LEFT JOIN task_events escalation ON escalation.id = (
        SELECT id FROM task_events WHERE task_id = t.id AND kind = 'operator_escalated'
        ORDER BY id DESC LIMIT 1
    )
    WHERE {ACTIVE}
"""
BLOCK_EVENTS = {"blocked", "block_loop_detected", "dependency_wait", "gave_up",
                "crashed", "timed_out", "spawn_failed", "rate_limited"}
GITHUB_LINK = re.compile(r"https://github\.com/[^\s<>\[\](){},;\"']+", re.IGNORECASE | re.ASCII)


def links_from_body(body):
    try:
        return card_links(body)
    except WorkflowError:
        # Legacy cards can have source URLs and a References list.
        links = {kind: [] for kind in LINK_NAMES}
        for match in GITHUB_LINK.finditer(body or ""):
            url = match[0].rstrip(".!?")
            for kind in LINK_NAMES:
                entries = {name: [url] if name == kind else [] for name in LINK_NAMES}
                try:
                    links[kind].extend(normalize_links(entries)[kind])
                    break
                except WorkflowError:
                    continue
        return {kind: list(dict.fromkeys(urls)) for kind, urls in links.items()}


def payload(text):
    value = json.loads(text or "{}")
    return value if isinstance(value, dict) else {}


def block_reason(scope, row):
    if row["status"] != "blocked" and (row["status"] != "triage" or row["kind"] not in BLOCK_EVENTS):
        return None
    data = payload(row["payload"]) if row["kind"] in BLOCK_EVENTS else {}
    reason = data.get("reason")
    if (row["kind"] in {"blocked", "block_loop_detected"} and row["outcome"] == "blocked"
            and row["run_id"] is not None and row["run_id"] == row["latest_run"]):
        # The matching attempt identifies the receipt even when Hermes normalizes or clips the event text.
        directory = settings_path(scope).parent / "runs" / str(row["run_id"])
        for name in ("worker-result.json", "worker-response.json", "result.json"):
            try:
                result = load(directory / name, {})
            except (OSError, ValueError):
                continue
            if not isinstance(result, dict):
                continue
            exact = result.get("reason")
            if result.get("status") == "blocked" and isinstance(exact, str) and exact.strip():
                return exact
    return (reason or data.get("error") or row["last_failure_error"]
            or (row["error"] or row["summary"] if row["outcome"] in
                {"blocked", "crashed", "timed_out", "spawn_failed", "gave_up", "failed"} else None))


def worker_profiles(row):
    review = payload(row["review"])
    reviewer = review.get("reviewer") or board_settings(workprompt_repository()).get("review_profile")
    developer = row["assignee"]
    if developer == reviewer and review.get("implementer"):
        developer = review["implementer"]
    return {"developer": developer, "reviewer": reviewer}


def resolved_settings(home, row, configuration):
    result = {}
    for role, profile in worker_profiles(row).items():
        if profile:
            agent, model, _, _ = resolve_worker(home, profile, configuration.get(role))
        else:
            agent, model = configuration.get(role, {}).get("agent", "codex"), configuration.get(role, {}).get("model")
        result[role] = {"profile": profile, "agent": agent, "model": model}
    return result


def card_data(home, board, row):
    scope = SimpleNamespace(board=board, card=row["id"])
    data = {
        "id": row["id"], "title": row["title"], "status": row["status"], "assignee": row["assignee"],
        "needs_you": row["title"].startswith(MARKER), "links": links_from_body(row["body"]),
        "can_relaunch": can_relaunch(row), "reason": block_reason(scope, row),
    }
    if data["needs_you"]:
        data["operator_escalation"] = payload(row["escalation"]) or None
    elif row["alert_kind"] == ALERT:
        data["coordinator_attention"] = {"alert_event": row["alert_event"], **payload(row["alert"])}
    try:
        data["configuration"] = read_card_settings(scope)
        data["effective"] = resolved_settings(home, row, data["configuration"])
        data["defaults"] = resolved_settings(home, row, {})
    except (OSError, ValueError, WorkflowError) as error:
        data["settings_error"] = str(error)
    return data


def can_relaunch(row):
    return row["status"] in RELAUNCH and row["claim_lock"] is None and row["current_run_id"] is None


def list_cards(home, board, database):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(CARD_QUERY + " ORDER BY t.priority DESC, t.created_at DESC, t.id").fetchall()
    return {"board": board, "efforts": EFFORTS, "cards": [card_data(home, board, row) for row in rows]}


def update_settings(home, scope, database, request):
    settings = validate_card_settings(request["configuration"])
    expected = validate_card_settings(request["expected"])
    with board_write(database) as db:
        row = db.execute(CARD_QUERY + " AND t.id = ?", (scope.card,)).fetchone()
        if row is None:
            raise WorkflowError("This card is no longer active")
        if read_card_settings(scope) != expected:
            raise WorkflowError("Worker settings changed. Refresh the card before saving.")
        effective = resolved_settings(home, row, settings)
        for role in ROLES:
            override = settings.get(role, {})
            effort = override.get("effort")
            agent = effective[role]["agent"]
            if effort is not None and effort not in EFFORTS[agent]:
                raise ValueError(f"{role} reasoning effort {effort!r} is unavailable for {agent}")
            if override.get("unsafe") and override != expected.get(role) and request.get("approve_unsafe") is not True:
                raise ValueError(f"Explicit approval is required for unsafe {role} worker configuration")
        save(settings_path(scope), settings)
        return card_data(home, scope.board, row)


def relaunch(scope, database, expected):
    directory = settings_path(scope).parent
    # A worker can record a block before it releases the card's launcher lease.
    guard = lock(directory / "run.lock", blocking=False) if directory.is_dir() else nullcontext(True)
    with guard as lease:
        if lease is None:
            raise WorkflowError("Wait for the current card launcher to finish before relaunching.")
    # Release the probe before publishing a dispatchable status so a new worker can claim it.
    with board_write(database) as db:
        row = db.execute(CARD_QUERY + " AND t.id = ?", (scope.card,)).fetchone()
        if row is None or row["status"] != expected or not can_relaunch(row):
            raise WorkflowError("This card changed or cannot be relaunched. Refresh the card.")
        if expected in {"todo", "triage"}:
            parents = db.execute(
                "SELECT p.id FROM task_links l JOIN tasks p ON p.id = l.parent_id "
                "WHERE l.child_id = ? AND p.status NOT IN ('done', 'archived')", (scope.card,),
            ).fetchall()
            if parents:
                raise WorkflowError("Unfinished parent cards: " + ", ".join(parent["id"] for parent in parents))
            clear_operator_marker(db, row, "dashboard")
            db.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (scope.card,))
            board_event(db, scope.card, "status", {"status": "ready", "requested_status": "ready"})
            return {"status": "ready"}
    # This is the same native transition used by a drag into Ready for these lanes.
    kanban("unblock", "--reason=Relaunched from Workflow Cards", "--", scope.card)
    with board_write(database) as db:
        task = db.execute("SELECT id, title, status FROM tasks WHERE id = ?", (scope.card,)).fetchone()
        # Clear only the escalation that was present in the dashboard snapshot.
        latest = db.execute("SELECT max(id) FROM task_events WHERE task_id = ? AND kind = 'operator_escalated'",
                            (scope.card,)).fetchone()[0]
        if task["title"] == row["title"] and latest == row["escalation_event"]:
            clear_operator_marker(db, task, "dashboard")
        return {"status": task["status"]}


def main():
    home = hermes_home()
    board = configured_board(home)
    database = board_database(home, board)
    if len(sys.argv) == 1:
        return list_cards(home, board, database)
    action, card = sys.argv[1:]
    if not CARD_PATTERN.fullmatch(card):
        raise ValueError("Invalid Kanban card ID")
    request = json.load(sys.stdin)
    if request["board"] != board:
        raise WorkflowError("The workflow board changed. Refresh the card.")
    scope = SimpleNamespace(board=board, card=card)
    if action == "save":
        return update_settings(home, scope, database, request)
    if action == "relaunch":
        return relaunch(scope, database, request["status"])
    raise ValueError("Unknown workflow card action")


if __name__ == "__main__":
    try:
        emit(main())
    except WorkflowError as error:
        emit({"error": str(error), "status_code": 409})
    except (ValueError, KeyError) as error:
        emit({"error": str(error), "status_code": 400})
