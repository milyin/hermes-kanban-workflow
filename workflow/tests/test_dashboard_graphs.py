from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import time
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import dashboard_graphs as graphs
import kanban


class DashboardGraphsTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "kanban.db"
        self.db = self.enterContext(closing(sqlite3.connect(self.database)))
        self.db.executescript("""
            CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT, current_run_id INTEGER, body TEXT);
            CREATE TABLE task_events (
                id INTEGER PRIMARY KEY, task_id TEXT, run_id INTEGER, kind TEXT, payload TEXT, created_at INTEGER
            );
            CREATE INDEX idx_events_task ON task_events(task_id, created_at);
            INSERT INTO tasks VALUES ('t_207', 'Synthetic #207 replay', 'running', 640, 'PRIVATE prompt');
            INSERT INTO tasks VALUES ('t_217', 'Other task', 'running', 664, 'PRIVATE log');
        """)

    def event(self, card, kind, at, run=None, **data):
        self.db.execute("INSERT INTO task_events(task_id, run_id, kind, payload, created_at) VALUES (?, ?, ?, ?, ?)",
                        (card, run, kind, json.dumps(data), at))
        self.db.commit()

    def test_refusal_readings_and_manual_hold_next_to_lifecycle_events(self):
        self.event("t_207", "created", 90, status="ready")
        self.event("t_207", "claimed", 120, 638)
        self.event("t_207", "spawned", 121, 638)
        self.event("t_207", "host_resource_pressure", 128, 638, reason="PRIVATE logs",
                   measurements={"available_mib": 605.75}, failed_threshold={"metric": "available_mib", "minimum": 1024})
        self.event("t_207", "claimed", 320, 640)
        self.event("t_207", "host_resource_pressure", 328, 640,
                   measurements={"available_mib": 811.04}, failed_threshold={"metric": "available_mib", "minimum": 1024})
        self.event("t_207", "blocked", 490, reason=kanban.OPERATOR_HOLD)
        self.event("t_217", "claimed", 500, 664)
        self.event("t_217", "provider_started", 501, 664)
        self.event("t_217", "review_requested", 590, 664)
        self.event("t_217", "completed", 600, 665)

        result = graphs.task_history(self.database, 90, 600, "")
        self.assertEqual(["queued", "claimed", "deferred", "claimed", "deferred", "hold",
                          "claimed", "running", "review", "done"], [e["state"] for e in result["events"]])
        self.assertNotIn("PRIVATE", json.dumps(result))
        only_replay = graphs.task_history(self.database, 100, 550, "t_207")
        markers = [(e["at"], e["admission"]["available_mib"], e["admission"]["limit"])
                   for e in only_replay["events"] if "admission" in e]
        self.assertEqual([(128, 605.75, 1024), (328, 811.04, 1024)], markers)
        self.assertEqual(490, only_replay["events"][-1]["at"])
        self.assertEqual({"t_207": "Synthetic #207 replay"}, only_replay["tasks"])

    def test_provider_event_requires_matching_live_claim_and_keeps_first_timestamp(self):
        with patch.object(kanban, "references_db", return_value=self.database):
            kanban.record_provider_start(SimpleNamespace(card="t_207", run_id=638), 100)
            kanban.record_provider_start(SimpleNamespace(card="t_207", run_id=640), 200)
            kanban.record_provider_start(SimpleNamespace(card="t_207", run_id=640), 300)
        self.assertEqual([(640, 200)], self.db.execute("SELECT run_id, created_at FROM task_events").fetchall())

    def test_host_history_matches_utc_preserves_missing_fields_and_bounds_samples(self):
        def row(at, available=None):
            return {"timestamp": {"date": "2026-10-25", "time": at, "utc": 1},
                    "memory": {} if available is None else {"avail": available, "swpused": 0},
                    "psi": {"psi-mem": {"some_avg10": 0}}, "cpu-load": [{"cpu": "all", "idle": 98}],
                    "queue": {"ldavg-1": 1.1}}

        rows = [row("00:50:00", 1048576), row("01:00:00"), row("01:10:00", 2097152), row("01:40:00", 1048576)]
        start = datetime(2026, 10, 25, 0, 40, tzinfo=timezone.utc).timestamp()
        with patch.object(graphs, "archive_paths", return_value=[Path("sa25")]), \
                patch.object(graphs.shutil, "which", return_value="sadf"), \
                patch.object(graphs, "archive_rows", return_value=rows), \
                patch.object(graphs, "MAX_SAMPLES", 3):
            host = graphs.host_history(start, start + 3600)
        self.assertEqual([start + 1200, start + 1800, start + 3600], [p["at"] for p in host["samples"]])
        sample = host["samples"][0]
        self.assertIsNone(sample["available_mib"])
        self.assertEqual(0, sample["memory_psi_some_avg10"])
        self.assertEqual(2, sample["cpu_busy_percent"])
        self.assertEqual(600, host["cadence_seconds"])
        self.assertTrue(host["limited"])

    def test_host_history_reads_adjacent_archive_dates_regardless_of_dashboard_timezone(self):
        def utc(date, clock):
            return datetime.fromisoformat(f"{date}T{clock}+00:00").timestamp()

        def row(date, clock, interval=600):
            return {"timestamp": {"date": date, "time": clock, "utc": 1, "interval": interval},
                    "memory": {"avail": 1048576}}

        directory = self.database.parent
        day = "2026-12-16"
        archives = {
            "sa15": [row(day, "00:20:00")],  # The collector rotates west of UTC.
            "sa16": [row(day, "22:40:00"), row(day, "22:10:00", 60), row(day, "22:11:00", 60)],
            "sa20261217": [row(day, "23:20:00")],  # The collector rotates east of UTC.
        }
        for name, rows in archives.items():
            path = directory / name
            path.touch()
            modified = utc(day, rows[0]["timestamp"]["time"])
            os.utime(path, (modified, modified))

        self.addCleanup(time.tzset)
        with patch.object(graphs, "ARCHIVE_DIRS", (directory,)), \
                patch.object(graphs.shutil, "which", return_value="sadf"), \
                patch.object(graphs, "archive_rows", side_effect=lambda _, path: archives[path.name]):
            for zone in ("UTC0", "EST5", "JST-9"):
                with self.subTest(zone=zone), patch.dict(os.environ, {"TZ": zone}):
                    time.tzset()
                    host = graphs.host_history(utc(day, "22:30:00"), utc(day, "23:30:00"))
                    self.assertEqual([utc(day, at) for at in ("22:40:00", "23:20:00")],
                                     [point["at"] for point in host["samples"]])
                    self.assertEqual(600, host["cadence_seconds"])
                    self.assertFalse(host["limited"])

                    host = graphs.host_history(utc(day, "00:10:00"), utc(day, "00:50:00"))
                    self.assertEqual([utc(day, "00:20:00")], [point["at"] for point in host["samples"]])

    def test_archive_paths_excludes_stale_rotating_filenames(self):
        start = datetime(2026, 12, 16, 23, tzinfo=timezone.utc).timestamp()
        directory = self.database.parent
        fresh, stale = directory / "sa16", directory / "sa17"
        for path, modified in ((fresh, start), (stale, start - 30 * 86400)):
            path.touch()
            os.utime(path, (modified, modified))
        with patch.object(graphs, "ARCHIVE_DIRS", (directory,)):
            self.assertEqual([fresh], list(graphs.archive_paths(start, start + 1800)))

    def test_missing_sysstat_leaves_the_host_history_empty(self):
        with patch.object(graphs.shutil, "which", return_value=None):
            self.assertEqual({"samples": [], "cadence_seconds": None, "limited": False}, graphs.host_history(0, 600))

    def test_history_limit_flags_older_events_and_card_query_still_finds_them(self):
        self.event("t_207", "claimed", 100, 1)
        self.event("t_217", "claimed", 200, 2)
        self.event("t_217", "blocked", 300, 2)
        with patch.object(graphs, "EVENT_SCAN", 2), patch.object(graphs, "MAX_EVENTS", 1):
            all_tasks = graphs.task_history(self.database, 90, 300, "")
            one_task = graphs.task_history(self.database, 90, 300, "t_207")
        self.assertTrue(all_tasks["limited"])
        self.assertEqual([300], [event["at"] for event in all_tasks["events"]])
        self.assertEqual([100], [event["at"] for event in one_task["events"]])


if __name__ == "__main__":
    unittest.main()
