"""Store deployment-local reports and metadata-only event logs for Workflow turns."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time
from uuid import uuid4

from profile_names import profile_name


ID = re.compile(r"[0-9a-f]{32}")
REPORT = re.compile(
    r"https://github\.com/([a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+)/"
    r"(?:wiki/[a-zA-Z0-9_-]+(?:#[a-zA-Z0-9_-]+)?|"
    r"(?:issues|pull)/[1-9][0-9]*(?:#(?:issuecomment|pullrequestreview)-[1-9][0-9]*)?)"
)
OUTCOMES = {"completed", "interrupted", "failed", "unavailable", "ready", "approved",
            "changes_requested", "blocked", "operator_intervened", "result_format_failure"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS turns (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    identity TEXT NOT NULL UNIQUE,
    profile TEXT NOT NULL,
    kind TEXT NOT NULL,
    started INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS turns_profile ON turns (profile, seq DESC);
CREATE TABLE IF NOT EXISTS reports (
    turn TEXT PRIMARY KEY,
    outcome TEXT NOT NULL,
    finished INTEGER,
    url TEXT
);
CREATE TABLE IF NOT EXISTS logs (
    turn TEXT PRIMARY KEY,
    finished INTEGER,
    outcome TEXT
);
CREATE TABLE IF NOT EXISTS scheduled_requests (
    nonce TEXT PRIMARY KEY,
    profile TEXT NOT NULL,
    expires INTEGER NOT NULL
);
"""


def database_path(home):
    return home / "kanban-workflow" / "profile-history" / "history.sqlite3"


@contextmanager
def history(home, *, write=False):
    path = database_path(home)
    if write:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.resolve() != path:
        raise ValueError("Invalid profile history location")
    try:
        directory = path.parent.stat()
    except FileNotFoundError:
        yield None
        return
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o077:
        raise ValueError("Invalid profile history directory")
    for suffix in ("-journal", "-wal", "-shm"):
        if path.with_name(path.name + suffix).is_symlink():
            raise ValueError("Invalid profile history sidecar")
    if write:
        os.close(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600))
    try:
        info = path.lstat()
    except FileNotFoundError:
        yield None
        return
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
        raise ValueError("Invalid profile history database")
    with closing(sqlite3.connect(path.as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True,
                                 timeout=5)) as db:
        db.row_factory = sqlite3.Row
        if write:
            db.executescript(SCHEMA)
        with db:
            yield db


def identity(profile, kind, key):
    return sha256(json.dumps([profile, kind, key]).encode()).hexdigest()


def reserve_schedule(home, profile):
    nonce = uuid4().hex
    now = int(time.time())
    with history(home, write=True) as db:
        db.execute("DELETE FROM scheduled_requests WHERE expires < ?", (now,))
        db.execute("INSERT INTO scheduled_requests VALUES (?, ?, ?)", (nonce, profile_name(profile), now + 900))
    return nonce


def begin(home, profile, kind, key, *, nonce="", now=None):
    profile_name(profile)
    if kind not in {"manual", "scheduled", "worker"}:
        raise ValueError("Invalid profile turn kind")
    # Native turns retain the same key even after a schedule reservation was consumed.
    key = identity(profile, "worker" if kind == "worker" else "native", key)
    now = int(time.time()) if now is None else now
    with history(home, write=True) as db:
        if nonce and db.execute("DELETE FROM scheduled_requests WHERE nonce = ? AND profile = ? AND expires >= ?",
                                (nonce, profile, now)).rowcount:
            kind = "scheduled"
        turn = uuid4().hex
        inserted = db.execute(
            "INSERT INTO turns (id, identity, profile, kind, started) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(identity) DO NOTHING", (turn, key, profile, kind, now)
        )
        if inserted.rowcount:
            db.execute("INSERT OR IGNORE INTO profiles VALUES (?)", (profile,))
            db.execute("INSERT INTO reports VALUES (?, 'unavailable', NULL, NULL)", (turn,))
            db.execute("INSERT INTO logs VALUES (?, NULL, NULL)", (turn,))
            return turn
        return db.execute("SELECT id FROM turns WHERE identity = ?", (key,)).fetchone()["id"]


def report_reference(home, response):
    if not isinstance(response, str):
        return None
    if len(response) > 512 or not response.startswith("Workflow report: "):
        return None
    url = response.removeprefix("Workflow report: ")
    match = REPORT.fullmatch(url)
    if not match:
        return None
    from project_policy import project_repositories
    if match[1].lower() in {entry["url"] for entry in project_repositories(home)["repositories"]}:
        return url
    return None


def record_reference(home, profile, key, response):
    url = report_reference(home, response)
    if url:
        with history(home, write=True) as db:
            db.execute("UPDATE reports SET url = ? WHERE url IS NULL AND turn = "
                       "(SELECT id FROM turns WHERE identity = ?)", (url, identity(profile, "native", key)))


def finish(home, profile, kind, key, outcome, *, now=None):
    if outcome not in OUTCOMES:
        raise ValueError("Invalid profile turn outcome")
    now = int(time.time()) if now is None else now
    with history(home, write=True) as db:
        row = db.execute("SELECT id FROM turns WHERE identity = ?", (identity(profile, kind, key),)).fetchone()
        if row:
            db.execute("UPDATE reports SET outcome = ?, finished = ? WHERE turn = ? AND finished IS NULL",
                       (outcome, now, row["id"]))
            db.execute("UPDATE logs SET outcome = ?, finished = ? WHERE turn = ? AND finished IS NULL",
                       (outcome, now, row["id"]))


def native_event(home, event):
    profile, key, action = (event[name] for name in ("profile", "key", "action"))
    if not isinstance(key, str) or not key or len(key) > 1024:
        return
    if action == "begin":
        return begin(home, profile, event["kind"], key, nonce=event["nonce"])
    elif action == "report":
        record_reference(home, profile, key, event["receipt"])
    elif action == "finish":
        finish(home, profile, "native", key, event["outcome"])


if __name__ == "__main__":
    from kanban import hermes_home

    turn = native_event(hermes_home(), json.load(sys.stdin))
    if turn:
        print(turn)
