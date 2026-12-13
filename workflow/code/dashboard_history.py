"""Read a page of profile history or one of its authenticated artifacts."""

from datetime import datetime
import json
import re
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import CroniterBadDateError, croniter
from dateutil.tz import tzlocal

from kanban import hermes_home, workprompt_repository
from profile_history import ID, history
from profile_report import REPORT
from profile_names import installed_profile_names, profile_name
from project_policy import read_yaml
from proxy_cron import POLL_SECONDS, effective_jobs
from roles import workflow_code

PAGE_SIZE = 50


def history_zone(home):
    try:
        name = (read_yaml(home / "config.yaml") or {}).get("timezone")
        if name:
            return ZoneInfo(name)
    except (OSError, ValueError, TypeError, ZoneInfoNotFoundError):
        pass
    return tzlocal()


def history_schedules():
    try:
        return effective_jobs(workflow_code(), workprompt_repository(), read_prompt_text=False)
    except (OSError, ValueError):
        return None


def hour_groups(jobs, profile, now):
    """Use the next eight intervals per schedule to estimate effective daily volume."""
    daily = 0
    for job in jobs.values():
        if not job["enabled"]:
            continue
        count = sum(item["enabled"] and item["profile"] == profile for item in job["elements"].values())
        if not count:
            continue
        schedule = croniter(job["schedule"], now)
        try:
            first = schedule.get_next(float)
            for _ in range(8):
                last = schedule.get_next(float)
        except CroniterBadDateError:
            continue
        daily += count * 86400 / max(POLL_SECONDS, (last - first) / 8)
    return daily > 24


def profiles(home, db, jobs):
    names = set(installed_profile_names(home))
    if db is not None:
        names.update(row["name"] for row in db.execute("SELECT name FROM profiles"))
    for job in (jobs or {}).values():
        names.update(item["profile"] for item in job["elements"].values())
    return {"profiles": sorted(names), "schedule_available": jobs is not None}


def stamp(seconds, zone):
    return datetime.fromtimestamp(seconds, zone).isoformat()


def verified_url(row):
    url = row["verified_url"]
    return url if url and REPORT.fullmatch(url) else None


def turns(db, profile, cursor, zone, jobs):
    profile_name(profile)
    if cursor and not re.fullmatch(r"[1-9][0-9]{0,17}", cursor):
        raise ValueError("Invalid history cursor")
    rows = []
    if db is not None:
        has_publications = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'report_publications'"
        ).fetchone()
        publication_fields = ("p.url AS verified_url, p.turn AS attempted" if has_publications
                              else "NULL AS verified_url, NULL AS attempted")
        publication_join = "LEFT JOIN report_publications p ON p.turn = t.id" if has_publications else ""
        rows = db.execute(f"""
            SELECT seq, id, kind, started, r.outcome, r.url AS old_url, l.turn AS log, {publication_fields}
            FROM turns t LEFT JOIN reports r ON r.turn = t.id LEFT JOIN logs l ON l.turn = t.id
            {publication_join}
            WHERE t.profile = ? AND t.seq < ? ORDER BY t.seq DESC LIMIT ?
        """, (profile, int(cursor) if cursor else 2**63 - 1, PAGE_SIZE + 1)).fetchall()
    return {
        "profile": profile,
        "hour_groups": jobs is not None and hour_groups(jobs, profile, datetime.now(zone)),
        "schedule_available": jobs is not None,
        "next": str(rows[PAGE_SIZE - 1]["seq"]) if len(rows) > PAGE_SIZE else None,
        "turns": [{"id": row["id"], "kind": row["kind"], "started": stamp(row["started"], zone),
                   "outcome": row["outcome"], "report": row["outcome"] is not None,
                   "project_report": verified_url(row),
                   "publication": "verified" if verified_url(row) else
                   "unavailable" if row["attempted"] or row["old_url"] else "not_requested",
                   "log": row["log"] is not None} for row in rows[:PAGE_SIZE]],
    }


def artifact(db, turn, kind, zone):
    if not ID.fullmatch(turn):
        raise ValueError("Invalid turn identifier")
    if db is not None:
        table = {"report": "reports", "log": "logs"}[kind]
        row = db.execute(f"""
            SELECT t.id, t.profile, t.kind, t.started, a.finished, a.outcome
            FROM turns t JOIN {table} a ON a.turn = t.id WHERE t.id = ?
        """, (turn,)).fetchone()
        if row:
            return {**dict(row), "started": stamp(row["started"], zone),
                    "finished": stamp(row["finished"], zone) if row["finished"] is not None else None}
    return {"error": f"Turn {kind} is unavailable.", "status_code": 404}


def main():
    home = hermes_home()
    action, *args = sys.argv[1:]
    zone = history_zone(home)
    try:
        with history(home) as db:
            if action == "profiles":
                result = profiles(home, db, history_schedules())
            elif action == "turns":
                result = turns(db, *args, zone, history_schedules())
            else:
                result = artifact(db, *args, action, zone)
    except ValueError:
        result = {"error": "Invalid profile history request.", "status_code": 400}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
