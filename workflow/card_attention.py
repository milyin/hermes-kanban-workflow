"""Manage board attention markers and their routing history."""

from contextlib import closing, contextmanager
import json
import re
import sqlite3
import time

if __package__:
    from .comment_text import plain_comment
else:
    from comment_text import plain_comment


MARKER = "NEEDS YOU: "
OPERATOR_HOLD = "The Coordinator must clear the operator escalation before work can resume."
ATTENTION = "COORDINATOR ATTENTION: "
ALERT = "coordinator_attention"
RESOLVED = "coordinator_attention_resolved"
LEGACY_CONFLICT = MARKER + "Resolve a Field Service workflow merge"
COMMIT = r"(?:[0-9a-f]{40}|[0-9a-f]{64})"
CONFLICT_KEY = re.compile(rf"field-service-merge:({COMMIT}):({COMMIT})")


def is_reserved_title(title):
    return title.lstrip().upper().startswith((MARKER.rstrip(), ATTENTION.rstrip()))


def reserved_title(column):
    # The SQL check also covers native title writes that bypass the workflow CLI.
    title = f"upper(ltrim({column}, char(9,10,11,12,13,32,160)))"
    return f"({title} LIKE '{MARKER.rstrip()}%' OR {title} LIKE '{ATTENTION.rstrip()}%')"


@contextmanager
def board_write(database):
    """Serialize a workflow transition with Hermes claims on the same board."""
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True, timeout=5)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        yield db


def board_event(db, card, kind, payload):
    db.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
               (card, kind, json.dumps(payload), int(time.time())))


def board_comment(db, card, actor, message):
    message = plain_comment(message)
    db.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
               (card, actor, message, int(time.time())))
    board_event(db, card, "commented", {"author": actor, "len": len(message)})


def latest_attention(db, card):
    return db.execute(
        "SELECT id, kind, payload FROM task_events WHERE task_id = ? AND kind IN (?, ?) ORDER BY id DESC LIMIT 1",
        (card, ALERT, RESOLVED),
    ).fetchone()


def install_attention_triggers(db):
    # Execute individual statements to keep installation and migration atomic.
    db.execute("CREATE TABLE IF NOT EXISTS workflow_marker_write (card TEXT PRIMARY KEY, title TEXT NOT NULL)")
    db.execute(f"""
        CREATE TRIGGER IF NOT EXISTS workflow_marker_insert BEFORE INSERT ON tasks
        WHEN {reserved_title('NEW.title')}
        BEGIN
            SELECT RAISE(ABORT, 'Use the workflow attention or escalation operation for reserved card titles');
        END
    """)
    db.execute(f"""
        CREATE TRIGGER IF NOT EXISTS workflow_marker_update BEFORE UPDATE OF title ON tasks
        WHEN NEW.title IS NOT OLD.title AND ({reserved_title('NEW.title')} OR {reserved_title('OLD.title')})
             AND NOT EXISTS (SELECT 1 FROM workflow_marker_write WHERE card = OLD.id AND title = NEW.title)
        BEGIN
            SELECT RAISE(ABORT, 'Use the workflow attention or escalation operation for reserved card titles');
        END
    """)
    # Keep the hold in force through the native write, including when a
    # dashboard request was issued before the Coordinator added the marker.
    db.execute(f"""
        CREATE TRIGGER IF NOT EXISTS workflow_operator_hold BEFORE UPDATE OF status ON tasks
        WHEN substr(OLD.title, 1, {len(MARKER)}) = '{MARKER}'
             AND OLD.status NOT IN ('done', 'archived')
             AND NEW.status IS NOT OLD.status
             AND NEW.status IN ('todo', 'scheduled', 'ready', 'running', 'review')
        BEGIN
            SELECT RAISE(ABORT, '{OPERATOR_HOLD}');
        END
    """)
    db.execute(f"""
        CREATE TRIGGER IF NOT EXISTS workflow_mark_attention AFTER INSERT ON task_events
        WHEN NEW.kind = '{ALERT}' AND EXISTS (
            SELECT 1 FROM tasks WHERE id = NEW.task_id AND NOT {reserved_title('title')}
            AND status NOT IN ('done', 'archived')
        )
        BEGIN
            INSERT INTO workflow_marker_write (card, title)
                SELECT id, '{ATTENTION}' || title FROM tasks WHERE id = NEW.task_id;
            UPDATE tasks SET title = (SELECT title FROM workflow_marker_write WHERE card = NEW.task_id)
                WHERE id = NEW.task_id;
            DELETE FROM workflow_marker_write WHERE card = NEW.task_id;
            INSERT INTO task_events (task_id, kind, payload, created_at)
                VALUES (NEW.task_id, 'edited', '{{"fields":["title"]}}', NEW.created_at);
        END
    """)
    # Native needs_input also covers unverified requests and automatic
    # dependency fallbacks. Keep the native hold and store its original kind,
    # while classifying the notification as diagnostic until confirmation.
    payload = "CASE WHEN json_valid(NEW.payload) THEN NEW.payload ELSE '{}' END"
    reason = f"coalesce(json_extract({payload}, '$.reason'), json_extract({payload}, '$.error'), NEW.kind)"
    lane = f"coalesce(json_extract({payload}, '$.retry_status'), json_extract({payload}, '$.source_status'))"
    native_kind = f"json_extract({payload}, '$.kind')"
    block_category = "CASE WHEN NEW.kind = 'block_loop_detected' THEN 'blocked' ELSE NEW.kind END"
    key = f"json_array('kanban', {block_category}, {lane}, {reason})"
    db.execute(f"""
        CREATE TRIGGER IF NOT EXISTS workflow_diagnostic_attention AFTER INSERT ON task_events
        WHEN NEW.kind IN ('gave_up', 'blocked', 'block_loop_detected')
             AND EXISTS (SELECT 1 FROM tasks WHERE id = NEW.task_id AND status IN ('blocked', 'triage')
                         AND substr(title, 1, {len(MARKER)}) <> '{MARKER}')
        BEGIN
            UPDATE task_events
                SET payload = json_set(payload, '$.native_kind', 'needs_input', '$.kind', '{ALERT}')
                WHERE id = NEW.id AND {native_kind} = 'needs_input';
            INSERT INTO task_events (task_id, run_id, kind, payload, created_at)
            SELECT NEW.task_id, NEW.run_id, '{ALERT}', json_object(
                'source', 'kanban', 'key', {key}, 'kind', NEW.kind, 'reason', {reason},
                'source_event', NEW.id, 'run_id', NEW.run_id, 'lane', {lane}, 'native_kind', {native_kind}
            ), NEW.created_at
            WHERE {key} IS NOT (
                SELECT CASE WHEN kind = '{ALERT}' THEN json_extract(payload, '$.key') END
                FROM task_events WHERE task_id = NEW.task_id AND kind IN ('{ALERT}', '{RESOLVED}')
                ORDER BY id DESC LIMIT 1
            );
        END
    """)


def write_marker_title(db, task, title):
    # Authorize this exact edit in the current transaction, then discard the authorization.
    if title == task["title"]:
        return
    card = task["id"]
    db.execute("INSERT INTO workflow_marker_write (card, title) VALUES (?, ?)", (card, title))
    db.execute("UPDATE tasks SET title = ? WHERE id = ?", (title, card))
    db.execute("DELETE FROM workflow_marker_write WHERE card = ?", (card,))
    board_event(db, card, "edited", {"fields": ["title"]})


def record_conflict_attention(db, card, key, local, incoming):
    if db.execute(
        "SELECT 1 FROM task_events WHERE task_id = ? AND kind = ? AND json_extract(payload, '$.key') = ?",
        (card, ALERT, key),
    ).fetchone():
        return
    board_event(db, card, ALERT, {
        "source": "field_service", "key": key, "kind": "downstream_merge_conflict",
        "reason": "Local and upstream workflow changes need reconciliation.",
        "local": local, "incoming": incoming,
    })


def resolve_attention(db, task, actor, reason, *, expected):
    card = task["id"]
    alert = latest_attention(db, card)
    if alert is None or alert["kind"] != ALERT or alert["id"] != expected:
        raise ValueError("The Coordinator alert changed. Read the current alert before resolving it.")
    write_marker_title(db, task, task["title"].removeprefix(ATTENTION))
    board_event(db, card, RESOLVED, {"alert_event": alert["id"], "actor": actor, "reason": reason})


def pending_alerts(database):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        rows = db.execute("""
            SELECT t.id, t.title, t.status, t.assignee, e.id, e.payload
            FROM tasks t JOIN task_events e ON e.id = (
                SELECT id FROM task_events WHERE task_id = t.id AND kind IN (?, ?)
                ORDER BY id DESC LIMIT 1
            )
            WHERE t.status NOT IN ('done', 'archived') AND e.kind = ? AND substr(t.title, 1, ?) <> ?
            ORDER BY e.id
        """, (ALERT, RESOLVED, ALERT, len(MARKER), MARKER)).fetchall()
    return [dict(card=card, title=title, status=status, assignee=assignee, alert_event=event, **json.loads(payload))
            for card, title, status, assignee, event, payload in rows]


def hold_card(db, card, task, reason, *, preserve_block=False):
    status = task["status"]
    if status == "triage":
        return
    if status == "blocked" and (preserve_block or task["block_kind"] == "needs_input"):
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
    """Upgrade known automatic marks and preserve genuine or ambiguous holds."""
    if not database.is_file() or database.resolve() != database:
        raise ValueError(f"Expected a regular managed Kanban database: {database}")
    with board_write(database) as db:
        install_attention_triggers(db)
        tasks = db.execute(
            "SELECT id, title, created_by, idempotency_key, status, claim_lock, current_run_id, worker_pid "
            "FROM tasks WHERE substr(title, 1, ?) = ? AND status NOT IN ('done', 'archived') ORDER BY id",
            (len(MARKER), MARKER),
        ).fetchall()
        held = []
        for task in tasks:
            card = task["id"]
            key = task["idempotency_key"] or ""
            if (task["title"] == LEGACY_CONFLICT and task["created_by"] == "field_service"
                    and (match := CONFLICT_KEY.fullmatch(key))
                    and not db.execute("SELECT 1 FROM task_comments WHERE task_id = ? AND body LIKE ?",
                                       (card, MARKER + "%")).fetchone()):
                write_marker_title(db, task, task["title"].removeprefix(MARKER))
                record_conflict_attention(db, card, key, *match.groups())
            else:
                held.append(task)
        active = [task["id"] for task in held if task["status"] == "running" or task["claim_lock"] is not None
                  or task["current_run_id"] is not None or task["worker_pid"] is not None]
        if active:
            raise ValueError("Stop the gateway and settle the active runs on these operator-held cards "
                             "before retrying the update: " + ", ".join(active))
        for task in held:
            hold_card(db, task["id"], task, "Preserved an existing operator escalation during workflow update",
                      preserve_block=True)


def coordinator_decision(database, card, actor, decision, **fields):
    """Apply a decision from the authenticated Coordinator profile's tool."""
    with board_write(database) as db:
        task = db.execute("SELECT * FROM tasks WHERE id = ?", (card,)).fetchone()
        if (task is None or task["status"] not in {"triage", "todo", "ready", "scheduled", "blocked", "review"}
                or any(task[key] is not None for key in ("claim_lock", "current_run_id", "worker_pid"))):
            raise ValueError("The Coordinator decision requires a settled, unfinished card")
        clean = {key: plain_comment(value.strip()) for key, value in fields.items()}
        if not all(clean.values()):
            raise ValueError("Give a specific reason and complete the required decision fields")
        if decision == "resolve":
            event = clean.pop("alert_event")
            if not event.isascii() or not event.isdecimal() or len(event) > 19:
                raise ValueError("Supply the current alert event ID")
            resolve_attention(db, task, actor, clean["reason"], expected=int(event))
        elif decision == "clear":
            if task["title"].startswith(MARKER):
                title = task["title"].removeprefix(MARKER)
                alert = latest_attention(db, card)
                board_comment(db, card, actor, clean["reason"])
                write_marker_title(db, task, ATTENTION + title if alert and alert["kind"] == ALERT else title)
                board_event(db, card, "operator_escalation_cleared", {"actor": actor})
        elif decision == "escalate":
            title = task["title"]
            message = (f"{MARKER}{clean['action']}\n\nWhy: {clean['reason']}"
                       f"\n\nAfter your reply: {clean['next_step']}")
            last = db.execute(
                "SELECT body FROM task_comments WHERE task_id = ? AND body LIKE ? ORDER BY id DESC LIMIT 1",
                (card, MARKER + "%"),
            ).fetchone()
            if not title.startswith(MARKER) or last is None or last["body"] != message:
                alert = latest_attention(db, card)
                write_marker_title(db, task, MARKER + title.removeprefix(ATTENTION).removeprefix(MARKER))
                hold_card(db, card, task, clean["reason"])
                board_comment(db, card, actor, message)
                board_event(db, card, "operator_escalated", {"actor": actor, **clean})
                if alert and alert["kind"] == ALERT:
                    board_event(db, card, RESOLVED, {
                        "alert_event": alert["id"], "actor": actor, "reason": "Promoted to operator escalation",
                    })
        else:
            raise ValueError("Unknown Coordinator decision")
        return dict(db.execute("SELECT * FROM tasks WHERE id = ?", (card,)).fetchone())
