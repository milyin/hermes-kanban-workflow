"""Read and update the configured workflow board for the dashboard."""

from contextlib import closing, nullcontext
import fcntl
import json
import re
import sqlite3
import sys
import time
from types import SimpleNamespace

from board_settings import board_settings
from card_settings import ROLES, read_card_settings, settings_path, validate_card_settings
from codex_session import WorkflowError
from deployment import board_database, configured_board, environment
from kanban import CARD_PATTERN, board_event, board_write, emit, hermes_home, load, lock, save, workprompt_repository
from model_choices import validate_effort, worker_catalog
from roles import MARKER, board_action
from worker_contract import LINK_NAMES, PROGRESS_KINDS, card_links, normalize_links
from worker_settings import CODEX_MODEL_FILE, launch_options, read_worker, worker_launch


ACTIVE = "t.status NOT IN ('done', 'archived')"
RELAUNCH = {"blocked", "scheduled", "todo", "triage"}
CARD_QUERY = f"""
    SELECT t.id, t.title, t.status, t.assignee, t.body, t.claim_lock, t.current_run_id,
           t.last_failure_error, e.kind, e.payload, e.run_id,
           r.id AS latest_run, r.summary, r.error, r.outcome, review.payload AS review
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
    checkout = workprompt_repository()
    for role, profile in worker_profiles(row).items():
        override = configuration.get(role, {})
        settings = read_worker(checkout, profile) if profile else {}
        if profile:
            agent, model, _, _ = worker_launch(home, settings, override)
        else:
            agent, model = override.get("agent", "codex"), override.get("model")
        effort, unsafe = launch_options(home, checkout, profile, settings, override)
        result[role] = {"profile": profile, "agent": agent, "model": model, "effort": effort, "unsafe": unsafe}
    return result


def live_worker(directory, run_id):
    run_dir = directory / "runs" / str(run_id)
    try:
        # Probe the launcher's existing lease without creating a card or a lock.
        with (directory / "run.lock").open("rb") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if not (run_dir / "worker-result.json").exists() and not (run_dir / "worker-stop.json").exists():
                    return load(run_dir / "worker-progress.json")
    except (OSError, ValueError):
        return None


def long_running(scope, row):
    run_id = row["current_run_id"]
    if row["status"] != "running" or type(run_id) is not int:
        return None
    data = live_worker(settings_path(scope).parent, run_id)
    if not isinstance(data, dict) or data.get("run_id") != run_id or data.get("agent") not in ("codex", "copilot"):
        return None
    now = int(time.time())
    started, threshold = data.get("started"), data.get("warning_seconds")
    if type(started) is not int or type(threshold) is not int or threshold <= 0 or now - started < threshold:
        return None
    progress = data.get("last_progress")
    last = None
    if isinstance(progress, dict) and isinstance(progress.get("kind"), str) and progress["kind"] in PROGRESS_KINDS:
        at = progress.get("at")
        if type(at) is int and started <= at <= now:
            last = {"kind": progress["kind"], "at": at, "age_seconds": now - at}
    return {"run_id": run_id, "agent": data["agent"], "elapsed_seconds": now - started, "last_progress": last}


def stop_worker(scope, database, run_id):
    if type(run_id) is not int or run_id < 1:
        raise ValueError("Invalid managed worker run ID")
    directory = settings_path(scope).parent
    run_dir = directory / "runs" / str(run_id)
    if not run_dir.is_dir():
        raise WorkflowError("This managed worker run has already changed. Refresh the card.")
    with lock(run_dir / "worker-routing.lock", blocking=False) as routing:
        if routing is None:
            raise WorkflowError("The managed worker is routing its result. Refresh the card.")
        with board_write(database) as db:
            row = db.execute("SELECT status, current_run_id FROM tasks WHERE id = ?", (scope.card,)).fetchone()
            if not row or tuple(row) != ("running", run_id) or not live_worker(directory, run_id):
                raise WorkflowError("This managed worker run has already changed. Refresh the card.")
            save(run_dir / "worker-stop.json", {"requested_at": int(time.time())})
    return {"stop_requested": True}


def card_data(home, board, row):
    scope = SimpleNamespace(board=board, card=row["id"])
    data = {
        "id": row["id"], "title": row["title"], "status": row["status"], "assignee": row["assignee"],
        "needs_you": row["title"].startswith(MARKER), "links": links_from_body(row["body"]),
        "can_relaunch": can_relaunch(row), "reason": block_reason(scope, row),
        "long_running": long_running(scope, row),
    }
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
    try:
        codex_default = (home / "kanban-workflow" / CODEX_MODEL_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        codex_default = None
    return {"board": board, "codex_default": codex_default, "cards": [card_data(home, board, row) for row in rows]}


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
        catalogs = {}
        for role in ROLES:
            override = settings.get(role, {})
            agent, model, effort = (effective[role][key] for key in ("agent", "model", "effort"))
            if override != expected.get(role, {}) and effort is not None:
                if agent not in catalogs:
                    catalogs[agent] = worker_catalog(home, agent, environment(home.parent, home=home))
                validate_effort(agent, model, effort, catalogs[agent])
            if (effective[role]["unsafe"] and override != expected.get(role, {})
                    and request.get("approve_unsafe") is not True):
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
            title = row["title"].removeprefix(MARKER)
            db.execute("UPDATE tasks SET status = 'ready', title = ? WHERE id = ?", (title, scope.card))
            if title != row["title"]:
                board_event(db, scope.card, "edited", {"fields": ["title"]})
            board_event(db, scope.card, "status", {"status": "ready", "requested_status": "ready"})
            return {"status": "ready"}
    # This is the same native transition used by a drag into Ready for these lanes.
    task = board_action(SimpleNamespace(action="unblock", card=scope.card, reason="Relaunched from Workflow Cards"))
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
    if action == "stop":
        return stop_worker(scope, database, request["run_id"])
    raise ValueError("Unknown workflow card action")


if __name__ == "__main__":
    try:
        emit(main())
    except WorkflowError as error:
        emit({"error": str(error), "status_code": 409})
    except (ValueError, KeyError) as error:
        emit({"error": str(error), "status_code": 400})
