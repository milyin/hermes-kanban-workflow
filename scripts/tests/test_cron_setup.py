# Copyright (c) 2026

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cron_setup
import deployment


CREATED = {job: "created" for job, _, _ in cron_setup.DEFAULT_JOBS}
REUSED = dict.fromkeys(CREATED, "reused")
SCHEDULES = ["*/5 * * * *"]


class CronSetupTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "work checkout"
        self.workspace.mkdir()
        with deployment.installation_lock(self.workspace) as self.home:
            pass
        self.jobs = self.home / "cron" / "jobs.json"
        self.scripts = self.home / "scripts"
        self.scripts.mkdir()
        self.jobs.parent.mkdir()
        for role, _, _ in cron_setup.DEFAULT_JOBS:
            (self.scripts / f"hermes-kanban-{role}.sh").write_text("#!/usr/bin/env bash\nexit 0\n")

    def record(self, rows):
        self.jobs.write_text(json.dumps({"jobs": rows}) + "\n")

    def create_job(self, workspace, *args, profile):
        self.assertEqual(self.workspace, workspace)
        self.assertEqual("default", profile)
        self.assertEqual(("cron", "create"), args[:2])
        self.assertIn("--no-agent", args)
        self.assertNotIn("--timezone", args)
        self.assertEqual("local", args[args.index("--deliver") + 1])
        self.assertEqual(self.workspace, args[args.index("--workdir") + 1])
        current = cron_setup._scheduled_jobs(self.home)
        current.append({
            "name": args[args.index("--name") + 1], "schedule": args[2], "no_agent": True,
            "script": args[args.index("--script") + 1],
        })
        self.record(current)

    def test_creates_one_proxy_and_reuses_it(self):
        with patch.object(cron_setup, "hermes", side_effect=self.create_job) as hermes:
            self.assertEqual(CREATED, cron_setup.ensure_default_jobs(self.workspace))
            self.assertEqual(REUSED, cron_setup.ensure_default_jobs(self.workspace))
            hermes.assert_called_once()
        jobs = cron_setup._scheduled_jobs(self.home)
        self.assertEqual(SCHEDULES, [job["schedule"] for job in jobs])
        self.assertEqual("Kanban Schedule Proxy", jobs[0]["name"])

    def test_preserves_paused_proxy_and_unrelated_jobs(self):
        self.record([
            {"name": "Paused proxy", "script": "./hermes-kanban-proxy.sh",
             "schedule": "0 7 * * 1", "enabled": False, "state": "paused"},
            {"name": "Other schedule", "script": str(self.scripts / "custom.sh"), "schedule": "0 16 * * *"},
        ])
        before = self.jobs.read_bytes()
        with patch.object(cron_setup, "hermes") as hermes:
            self.assertEqual(REUSED, cron_setup.ensure_default_jobs(self.workspace))
            hermes.assert_not_called()
        self.assertEqual(before, self.jobs.read_bytes())

    def test_does_not_count_one_shots_or_scripts_outside_the_deployment(self):
        script = "hermes-kanban-proxy.sh"
        existing = [
            {"script": script, "schedule": {"kind": "once"}, "state": "scheduled"},
            {"script": script, "schedule": {"kind": "cron"}, "state": "completed"},
            {"script": str(self.root / script), "schedule": "*/5 * * * *"},
        ]
        self.record(existing)
        with patch.object(cron_setup, "hermes", side_effect=self.create_job) as hermes:
            self.assertEqual(CREATED, cron_setup.ensure_default_jobs(self.workspace))
            hermes.assert_called_once()
        self.assertEqual(existing, cron_setup._scheduled_jobs(self.home)[:len(existing)])

    def test_refuses_missing_readback_or_corrupt_registry(self):
        with patch.object(cron_setup, "hermes") as hermes:
            with self.assertRaisesRegex(ValueError, "did not register the cron job"):
                cron_setup.ensure_default_jobs(self.workspace)
            hermes.assert_called_once()
            self.jobs.write_text('{"jobs":null}')
            with self.assertRaisesRegex(ValueError, "Unexpected Hermes cron schedule records"):
                cron_setup.ensure_default_jobs(self.workspace)
            hermes.assert_called_once()

    @unittest.skipUnless(os.environ.get("TEST_HERMES_PROJECT_CLI") == "1", "requires installed Hermes CLI")
    def test_native_five_minute_proxy_is_script_only(self):
        (self.home / "config.yaml").write_text("security:\n  allow_lazy_installs: false\ntimezone: Europe/Paris\n")
        self.assertEqual(CREATED, cron_setup.ensure_default_jobs(self.workspace))
        self.assertEqual(REUSED, cron_setup.ensure_default_jobs(self.workspace))
        (job,) = cron_setup._scheduled_jobs(self.home)
        self.assertTrue(job["no_agent"])
        self.assertEqual("*/5 * * * *", job["schedule"]["expr"])
        self.assertEqual("hermes-kanban-proxy.sh", job["script"])
