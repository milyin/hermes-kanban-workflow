"""Profile defaults, versioned edits, and standalone-run receipts."""

from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import dashboard_profiles
import dashboard_settings
import profile_history
import proxy_cron
from codex_session import WorkflowError
from roles import schedule_lock
from worker_settings import launch_options, read_worker, worker_launch
from workprompts import initialize, register


class ProfileControlsTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / ".hermes-local"
        self.project = initialize(self.root / "project")
        register(self.home, self.project)
        self.profile = self.home / "profiles/developer"
        self.profile.mkdir(parents=True)
        self.config = self.profile / "config.yaml"
        self.config.write_text("model: legacy\nprivate_setting: synthetic-secret\n")
        (self.home / "kanban-workflow/default-codex-model").write_text("codex-default\n")
        self.addCleanup(patch.stopall)
        patch.object(dashboard_settings, "workprompt_repository", return_value=self.project).start()

    def save(self, setting, value, state):
        return dashboard_settings.save(self.home, {
            "setting": setting, "profile": "developer", "value": value, "version": state["version"],
        })

    def test_native_save_preserves_separate_settings_and_versions(self):
        state = dashboard_settings.profile_controls(self.home, "developer")
        self.assertNotIn("synthetic-secret", str(state))
        self.assertEqual("legacy", state["model"]["value"])
        self.save("hermes_model", "new", state["model"])
        self.assertIn("private_setting: synthetic-secret", self.config.read_text())
        self.save("soul", "Use synthetic data.", state["soul"])
        self.assertEqual("Use synthetic data.", (self.profile / "SOUL.md").read_text())
        self.assertTrue((self.profile / ".workflow-local-soul").is_file())
        with self.assertRaises(dashboard_settings.Conflict):
            self.save("hermes_model", "stale", state["model"])
        soul = dashboard_settings.profile_controls(self.home, "developer")["soul"]
        self.save("soul", "", soul)
        self.assertEqual("", (self.profile / "SOUL.md").read_text())

    def test_legacy_defaults_and_card_precedence(self):
        path = self.project / "developer/worker.yaml"
        path.write_text("agent: codex\nmodel: legacy-worker\nprompt: Private worker guidance\n")
        migrated = read_worker(self.project, "developer")
        self.assertEqual((None, False), launch_options(migrated, {}))
        self.assertEqual("legacy-worker", worker_launch(self.home, migrated)[1])
        state = dashboard_settings.profile_controls(self.home, "developer")["worker"]
        self.assertNotIn("Private worker guidance", str(state))
        config = {"agent": "codex", "model": "legacy-worker", "effort": "high", "unsafe": True}
        with self.assertRaises(ValueError):
            self.save("worker", {"configuration": config, "approve_unsafe": False}, state)
        self.assertEqual(migrated, read_worker(self.project, "developer"))
        self.save("worker", {"configuration": config, "approve_unsafe": True}, state)
        configured = read_worker(self.project, "developer")
        self.assertEqual("Private worker guidance", configured["prompt"])
        self.assertEqual(("high", True), launch_options(configured, {}))
        self.assertEqual(("low", False), launch_options(configured, {"effort": "low", "unsafe": False}))
        self.assertEqual((None, False), launch_options(configured, {"agent": "copilot"}))
        self.assertEqual("auto", worker_launch(self.home, configured, {"agent": "copilot"})[1])
        self.assertEqual("card-model", worker_launch(self.home, configured, {"model": "card-model"})[1])

    def test_copilot_failure_preserves_working_preset(self):
        state = dashboard_settings.profile_controls(self.home, "developer")["worker"]
        config = {"configuration": {"agent": "copilot", "effort": "max"}, "approve_unsafe": False}
        with patch("project_setup.check_copilot", side_effect=ValueError("private diagnostic")) as check:
            with self.assertRaises(dashboard_settings.PreflightFailed):
                self.save("worker", config, state)
        check.assert_called_once_with(self.home, self.project, "auto", host_mode=False)
        self.assertEqual({}, read_worker(self.project, "developer"))

    def test_due_job_remains_due_while_manual_turn_holds_profile(self):
        slot = datetime(2026, 12, 4, 15, 20, tzinfo=timezone.utc).timestamp()
        job = {"enabled": True, "schedule": "20 15 * * *",
               "elements": {"probe": {"enabled": True, "profile": "developer"}}}
        state = self.home / "kanban-workflow/proxy-cron-state.json"
        attempts = []

        def run(element):
            attempts.append(element["profile"])
            return "Completed"

        def tick(now):
            return proxy_cron.run_due({"job": job}, state, now, timezone.utc, run,
                                      defer=lambda items: proxy_cron.profiles_busy(self.home, items))

        with schedule_lock(self.home, "developer"):
            self.assertEqual(0, tick(slot))
            self.assertEqual([], attempts)
        self.assertEqual(0, tick(slot + proxy_cron.POLL_SECONDS))
        self.assertEqual(["developer"], attempts)

    def test_manual_overlap_retry_and_failed_outcome_are_idempotent(self):
        controls = dashboard_settings.profile_controls(self.home, "developer")
        request = {"deployment": controls["deployment"], "request": "ab" * 16, "prompt": "Synthetic secret prompt"}
        with patch.object(dashboard_profiles, "fresh_role_chat", side_effect=WorkflowError("secret diagnostic")) as chat:
            with schedule_lock(self.home, "developer"):
                with self.assertRaises(dashboard_profiles.Busy):
                    dashboard_profiles.run_manual(self.home, "developer", request)
            failed = dashboard_profiles.run_manual(self.home, "developer", request)
            self.assertEqual(failed, dashboard_profiles.run_manual(self.home, "developer", request))
        chat.assert_called_once()
        self.assertEqual("", chat.call_args.kwargs["toolsets"])
        self.assertEqual("failed", failed["outcome"])
        with profile_history.history(self.home) as db:
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM scheduled_requests").fetchone()[0])
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM turns").fetchone()[0])
            self.assertEqual(failed["turn"], db.execute("SELECT turn FROM logs").fetchone()[0])
        self.assertNotIn(b"Synthetic secret", profile_history.database_path(self.home).read_bytes())
