"""Read local sysstat samples and the configured board's timestamped lifecycle events."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import shutil
import sqlite3
import stat
import statistics
import subprocess
import sys
import time

from codex_session import WorkflowError
from deployment import board_database, configured_board
from host_admission import memory_thresholds
from kanban import CARD_PATTERN, OPERATOR_HOLD, hermes_home


WINDOWS = {"1h": 3600, "6h": 21600, "24h": 86400, "3d": 259200, "7d": 604800}
ARCHIVE_DIRS = (Path("/var/log/sysstat"), Path("/var/log/sa"))
MAX_ARCHIVE_BYTES = 4 * 1024 * 1024
MAX_SAMPLES = 2048
MAX_EVENTS = 750
EVENT_SCAN = 20_000
STATES = {
    "ready": "queued", "todo": "queued", "triage": "queued", "scheduled": "deferred",
    "blocked": "blocked", "review": "review", "done": "done", "archived": "archived",
}
EVENT_STATES = {
    "claimed": "claimed", "provider_started": "running", "completed": "done",
    "review_requested": "review", "review_reopened": "queued", "changes_requested": "queued",
    "promoted": "queued", "promoted_manual": "queued", "scheduled": "deferred",
    "host_resource_pressure": "deferred", "spawn_failed": "deferred", "rate_limited": "deferred",
    "blocked": "blocked", "dependency_wait": "blocked", "block_loop_detected": "blocked",
    "gave_up": "blocked", "operator_intervened": "hold", "archived": "archived",
    "crashed": "stopped", "reclaimed": "stopped", "stale": "stopped", "timed_out": "stopped",
    "created": "queued", "unblocked": "queued", "status": None,
}
ADMISSION_METRICS = {
    "available_mib": "minimum", "memory_psi_some_avg10": "maximum",
    "concurrent_startups": "maximum", "seconds_since_startup": "minimum",
    "adaptive_concurrency": "maximum", "adaptive_concurrency_lease": "required",
}


def number(value):
    return value if type(value) in (int, float) and 0 <= value <= 1e15 and math.isfinite(value) else None


def mib(value):
    value = number(value)
    return value / 1024 if value is not None else None


def object_value(value):
    return value if isinstance(value, dict) else {}


def archive_paths(start, end):
    # Archive names follow the collector's calendar, while sample timestamps are UTC.
    padding = timedelta(days=1)
    day = datetime.fromtimestamp(start, timezone.utc).date() - padding
    last = datetime.fromtimestamp(end, timezone.utc).date() + padding
    earliest_mtime = start - padding.total_seconds()
    while day <= last:
        candidates = (directory / day.strftime(pattern) for directory in ARCHIVE_DIRS
                      for pattern in ("sa%Y%m%d", "sa%d"))
        for path in candidates:
            try:
                info = path.stat()
            except OSError:
                continue
            # A rotating saDD name can still refer to the previous month.
            if stat.S_ISREG(info.st_mode) and info.st_mtime >= earliest_mtime:
                yield path
                break
        day += padding


def archive_rows(sadf, archive):
    if archive.stat().st_size > MAX_ARCHIVE_BYTES:
        return None
    for queue in ("ALL", None):
        args = [sadf, "-j", str(archive), "--", "-r", "-S", "-q"]
        if queue:
            args.append(queue)
        result = subprocess.run([*args, "-u"], capture_output=True, timeout=0.6,
                                env={"LC_ALL": "C", "TZ": "UTC"})
        if result.returncode == 0:
            return json.loads(result.stdout)["sysstat"]["hosts"][0]["statistics"]
    return None


def sample(row):
    stamp = row["timestamp"]
    if stamp.get("utc") != 1:
        return None
    at = datetime.fromisoformat(stamp["date"] + "T" + stamp["time"]).replace(tzinfo=timezone.utc).timestamp()
    memory = row.get("memory", {})
    psi = row.get("psi", {}).get("psi-mem", {})
    cpu = next((cpu for cpu in row.get("cpu-load", []) if cpu.get("cpu") == "all"), {})
    idle = number(cpu.get("idle"))
    return {"at": at, "available_mib": mib(memory.get("avail")), "swap_mib": mib(memory.get("swpused")),
            "memory_psi_some_avg10": number(psi.get("some_avg10")),
            "cpu_busy_percent": round(100 - idle, 2) if idle is not None and idle <= 100 else None,
            "load_1": number(row.get("queue", {}).get("ldavg-1"))}


def host_history(start, end):
    sadf = shutil.which("sadf")
    samples = {}
    intervals = []
    incomplete = False
    if sadf:
        for path in archive_paths(start, end):
            try:
                rows = archive_rows(sadf, path)
                if rows is None:
                    incomplete = True
                    continue
                for row in rows:
                    point = sample(row)
                    if point is None or not start <= point["at"] <= end:
                        continue
                    samples[point["at"]] = point
                    interval = number(row["timestamp"].get("interval"))
                    if interval:
                        intervals.append(interval)
            except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, subprocess.SubprocessError):
                incomplete = True
    times = sorted(samples)
    if not intervals:
        intervals = [b - a for a, b in zip(times, times[1:])]
    cadence = statistics.median(intervals) if intervals else None
    return {"samples": [samples[at] for at in times[-MAX_SAMPLES:]], "cadence_seconds": cadence,
            "limited": incomplete or len(times) > MAX_SAMPLES}


def admission(data):
    threshold = object_value(data.get("failed_threshold"))
    measured = object_value(data.get("measurements"))
    metric = threshold.get("metric")
    if not isinstance(metric, str) or metric not in ADMISSION_METRICS:
        metric = None
    rule = ADMISSION_METRICS.get(metric)
    limit = threshold.get(rule)
    return {"metric": metric, "rule": rule, "limit": limit if rule == "required" and limit is True else number(limit),
            "available_mib": number(measured.get("available_mib")),
            "memory_psi_some_avg10": number(measured.get("memory_psi_some_avg10")),
            "seconds_since_startup": number(measured.get("seconds_since_startup"))}


def lifecycle_event(row):
    try:
        data = object_value(json.loads(row["payload"] or "{}"))
    except ValueError:
        data = {}
    kind = row["kind"]
    state = EVENT_STATES[kind]
    status = data.get("status")
    if kind in {"created", "status", "unblocked", "promoted", "review_reopened", "changes_requested"}:
        if isinstance(status, str) and status in STATES:
            state = STATES[status]
    if kind == "blocked" and data.get("reason") == OPERATOR_HOLD:
        state = "hold"
    if state is None:
        return None
    return {"id": row["id"], "at": row["created_at"], "card": row["task_id"],
            "run": row["run_id"], "kind": kind, "state": state,
            **({"admission": admission(data)} if kind == "host_resource_pressure" else {})}


def task_history(database, start, end, card):
    if not database.is_file():
        return {"events": [], "tasks": {}, "limited": False}
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        deadline = time.monotonic() + 1
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        kinds = ",".join("?" for _ in EVENT_STATES)
        params = [start, end, *EVENT_STATES]
        source = "e.task_id = ?" if card else "e.id > coalesce((SELECT max(id) FROM task_events), 0) - ?"
        params.append(card or EVENT_SCAN)
        rows = db.execute(f"""
            SELECT e.id, e.task_id, e.run_id, e.kind, e.created_at, substr(e.payload, 1, 8192) AS payload,
                   substr(t.title, 1, 140) AS title
            FROM task_events e LEFT JOIN tasks t ON t.id = e.task_id
            WHERE e.created_at BETWEEN ? AND ? AND e.kind IN ({kinds}) AND {source}
            ORDER BY e.created_at DESC, e.id DESC LIMIT ?
        """, (*params, MAX_EVENTS + 1)).fetchall()
        older = not card and db.execute("""
            SELECT created_at FROM task_events
            WHERE id <= (SELECT max(id) FROM task_events) - ? ORDER BY id DESC LIMIT 1
        """, (EVENT_SCAN,)).fetchone()
    tasks = {}
    events = []
    for row in reversed(rows[:MAX_EVENTS]):
        event = lifecycle_event(row)
        if event:
            events.append(event)
            tasks[event["card"]] = row["title"] or event["card"]
    return {"events": events, "tasks": tasks,
            "limited": len(rows) > MAX_EVENTS or bool(older and older["created_at"] >= start)}


def graph_data(home, window, card, *, now=None):
    if window not in WINDOWS or (card and (len(card) > 64 or not CARD_PATTERN.fullmatch(card))):
        raise ValueError("Invalid graph range or task")
    end = int(time.time()) if now is None else now
    start = end - WINDOWS[window]
    board = configured_board(home)
    try:
        floor, _ = memory_thresholds()
    except WorkflowError:
        floor = None
    return {"start": start, "end": end, "board": board, "current_floor_mib": floor,
            "host": host_history(start, end), "board_history": task_history(board_database(home, board), start, end, card)}


if __name__ == "__main__":
    try:
        print(json.dumps(graph_data(hermes_home(), *sys.argv[1:]), allow_nan=False))
    except ValueError:
        print(json.dumps({"error": "Invalid graph range or task.", "status_code": 400}))
