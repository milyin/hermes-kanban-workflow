"""Preserve reviewed artifacts and archive only the verified completed card state."""
# Copyright (c) 2026

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import time

from codex_session import WorkflowError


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
