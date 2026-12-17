"""Profile defaults, versioned edits, and standalone-run receipts."""

from datetime import datetime, timezone
from pathlib import Path
import subprocess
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

    def options(self, settings, overrides=None, *, home=None):
        return launch_options(home or self.home, self.project, "developer", settings, overrides or {})

    def test_synced_unsafe_preset_requires_local_approval_for_the_current_values(self):
        upstream = self.root / "upstream"
        subprocess.run(["git", "clone", "--quiet", self.project, upstream], check=True)

        def sync_settings(text):
            path = upstream / "developer/worker.yaml"
            path.write_text(text)
            subprocess.run(["git", "-C", upstream, "add", "developer/worker.yaml"], check=True)
            subprocess.run(["git", "-C", upstream, "-c", "user.name=Fixture",
                            "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                            "commit", "--quiet", "-m", "Update worker preset"], check=True)
            subprocess.run(["git", "-C", self.project, "fetch", "--quiet", upstream, "HEAD"], check=True)
            subprocess.run(["git", "-C", self.project, "merge", "--quiet", "--ff-only", "FETCH_HEAD"], check=True)
            return read_worker(self.project, "developer")

        settings = sync_settings("agent: codex\nmodel: synced\nunsafe: true\n")
        self.assertEqual((None, False), self.options(settings))
        state = dashboard_settings.profile_controls(self.home, "developer")["worker"]
        self.assertTrue(state["value"]["unsafe"])
        self.assertFalse(state["effective"]["unsafe"])
        with self.assertRaises(ValueError):
            self.save("worker", {"configuration": state["value"], "approve_unsafe": False}, state)
        self.save("worker", {"configuration": state["value"], "approve_unsafe": True}, state)
        self.assertEqual((None, True), self.options(settings))
        self.assertEqual((None, False), self.options(settings, {"unsafe": False}))
        other = self.root / "other" / ".hermes-local"
        register(other, self.project)
        self.assertEqual((None, False), self.options(settings, home=other))
        updated = sync_settings("agent: codex\nmodel: changed-remotely\nunsafe: true\n")
        self.assertEqual((None, False), self.options(updated))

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
        self.assertEqual((None, False), self.options(migrated))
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
        self.assertEqual(("high", True), self.options(configured))
        self.assertEqual(("low", False), self.options(configured, {"effort": "low", "unsafe": False}))
        self.assertEqual((None, False), self.options(configured, {"agent": "copilot"}))
        self.assertEqual("auto", worker_launch(self.home, configured, {"agent": "copilot"})[1])
        self.assertEqual("card-model", worker_launch(self.home, configured, {"model": "card-model"})[1])

    def test_copilot_failure_preserves_working_preset(self):
        state = dashboard_settings.profile_controls(self.home, "developer")["worker"]
        config = {"configuration": {"agent": "copilot", "model": "fusion", "effort": "max"}, "approve_unsafe": False}
        with patch("project_setup.check_copilot", side_effect=ValueError("private diagnostic")) as check:
            with self.assertRaises(dashboard_settings.PreflightFailed):
                self.save("worker", config, state)
        check.assert_called_once_with(self.home, self.project, "fusion", effort="max")
        self.assertEqual({}, read_worker(self.project, "developer"))

    def test_dashboard_rewrites_legacy_copilot_presets_with_the_managed_policy(self):
        path = self.project / "developer/worker.yaml"
        path.write_text("agent: copilot\nmodel: fixture-model\nhost_mode: true\nprompt: Keep this guidance\n")
        state = dashboard_settings.profile_controls(self.home, "developer")["worker"]
        self.assertEqual({"agent": "copilot", "model": "fixture-model", "effort": None, "unsafe": False},
                         state["effective"])
        with patch("project_setup.check_copilot") as check:
            self.save("worker", {"configuration": state["value"], "approve_unsafe": False}, state)
        check.assert_called_once_with(self.home, self.project, "fixture-model")
        self.assertEqual({"agent": "copilot", "model": "fixture-model", "prompt": "Keep this guidance"},
                         read_worker(self.project, "developer"))

    def test_native_model_and_effort_clear_without_touching_the_worker(self):
        path = self.project / "developer/worker.yaml"
        path.write_text("model: managed-model\neffort: high\n")
        preset = path.read_bytes()
        self.config.write_text("model: {provider: fixture, default: old, api_mode: test}\n"
                               "agent: {reasoning_effort: low, max_turns: 23}\n")
        state = dashboard_settings.profile_controls(self.home, "developer")["model"]
        self.assertEqual(("old", "low"), (state["value"], state["effort"]))
        state = self.save("hermes_model", {"model": "new-custom-model", "effort": "custom-effort"}, state)
        self.assertEqual(("new-custom-model", "custom-effort"), (state["value"], state["effort"]))
        self.assertIn("effort: custom-effort", self.config.read_text())
        state = self.save("hermes_model", {"model": None, "effort": None}, state)
        self.assertIsNone(state["value"])
        self.assertIsNone(state["effort"])
        self.assertIn("provider: fixture", self.config.read_text())
        self.assertIn("api_mode: test", self.config.read_text())
        self.assertIn("max_turns: 23", self.config.read_text())
        self.assertEqual(preset, path.read_bytes())

    def test_worker_saves_partial_updates_and_explicit_clear_and_rejects_auto_effort(self):
        path = self.project / "developer/worker.yaml"
        path.write_text("model: managed-model\neffort: high\n")
        state = dashboard_settings.profile_controls(self.home, "developer")["worker"]
        state = self.save("worker", {"configuration": {"effort": "new-effort"}, "approve_unsafe": False}, state)
        self.assertEqual({"model": "managed-model", "effort": "new-effort"}, state["value"])
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "Auto requires the default effort"):
            self.save("worker", {"configuration": {"agent": "copilot", "model": "auto"},
                                 "approve_unsafe": False}, state)
        self.assertEqual(before, path.read_bytes())
        state = self.save("worker", {"configuration": {"model": None, "effort": None},
                                     "approve_unsafe": False}, state)
        self.assertEqual("codex-default", state["effective"]["model"])
        self.assertIsNone(state["effective"]["effort"])

    def test_due_job_replays_both_deferred_and_new_occurrences(self):
        slot = int(datetime(2026, 12, 4, 15, 20, tzinfo=timezone.utc).timestamp())
        job = {"enabled": True, "schedule": "*/5 * * * *",
               "elements": {"probe": {"enabled": True, "profile": "developer"}}}
        state = self.home / "kanban-workflow/proxy-cron-state.json"
        attempts = []

        def run(element):
            attempts.append((element["profile"], proxy_cron.load(state)["job"]))
            return "Completed"

        def tick(now):
            return proxy_cron.run_due({"job": job}, state, now, timezone.utc, run,
                                      defer=lambda items: proxy_cron.profiles_busy(self.home, items))

        self.assertEqual(0, tick(slot))
        with schedule_lock(self.home, "developer"):
            self.assertEqual(0, tick(slot + 300))
            self.assertEqual([("developer", slot)], attempts)
            self.assertEqual({"job": [slot + 300]}, proxy_cron.load(state))
        self.assertEqual(0, tick(slot + 600))
        self.assertEqual([("developer", slot), ("developer", [slot + 600]), ("developer", slot + 600)], attempts)
        self.assertEqual(0, tick(slot + 601))
        self.assertEqual(3, len(attempts))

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
