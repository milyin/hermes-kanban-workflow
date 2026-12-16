import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import call, patch

import install
import project_setup
from runtime_packages import deploy, prepare
from workprompts import initialize, register


class ProjectSetupTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / ".hermes-local"
        self.checkout = self.root / "project-workflow"
        initialize(self.checkout)
        register(self.home, self.checkout)
        deploy(prepare(Path(__file__).resolve().parents[2], self.home))
        self.launcher = install.install_root_launcher(self.home, script="workflow")
        python = self.home / "workflow-venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        (self.home / "kanban-workflow/default-codex-model").write_text("fixture-default\n")
        self.env = {**os.environ, "HERMES_KANBAN_TASK": "", "HERMES_DELEGATED_CHILD_CONTEXT": ""}
        self.env.pop("COPILOT_GITHUB_TOKEN", None)
        self.cron = self.checkout / "cron.yaml"

    def setup_command(self, *args, status=0):
        result = subprocess.run([self.launcher, "setup", *args], cwd=self.root, env=self.env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(status, result.returncode, result.stdout + result.stderr)
        return result

    def editor(self, lines):
        path = self.root / "test editor"
        path.write_text("#!/bin/sh\n" + lines)
        path.chmod(0o700)
        self.env["VISUAL"] = f'"{path}"'

    def test_worker_updates_are_profile_local_and_validated(self):
        self.assertIn("codex with model fixture-default", self.setup_command("worker", "developer").stdout)
        preset = self.checkout / "developer/worker.yaml"
        preset.parent.mkdir(exist_ok=True)
        preset.write_text("prompt: Keep this guidance.\nmodel: previous-codex\n")
        approval = self.checkout / "command-approvals.yaml"
        approval.write_text("developer: []\n")
        auth = self.home / "auth.json"
        auth.write_text('{"synthetic": true}\n')
        self.assertIn("codex with model fixture-model", self.setup_command(
            "worker", "developer", "--model", "fixture-model").stdout)
        self.assertIn("Keep this guidance.", preset.read_text())
        before = preset.read_bytes()
        self.assertIn("single model ID", self.setup_command(
            "worker", "developer", "--model", "invalid model", status=1).stderr)
        self.assertEqual(before, preset.read_bytes())
        self.assertIn("codex with model fixture-default", self.setup_command("worker", "reviewer").stdout)
        self.assertEqual("developer: []\n", approval.read_text())
        self.assertEqual('{"synthetic": true}\n', auth.read_text())
        self.assertIn("codex with model fixture-default",
                      self.setup_command("worker", "developer", "--default-model").stdout)

    def test_unattended_effort_update_and_clear_preserve_the_model(self):
        self.setup_command("worker", "developer", "--model", "manual-model", "--effort", "manual-effort")
        preset = self.checkout / "developer/worker.yaml"
        self.assertIn("effort: manual-effort", preset.read_text())
        before = preset.read_bytes()
        result = self.setup_command("worker", "developer", "--agent", "copilot", "--model", "auto",
                                    "--effort", "max", status=1)
        self.assertIn("Auto requires the default effort", result.stderr)
        self.assertEqual(before, preset.read_bytes())
        self.setup_command("worker", "developer", "--default-effort")
        self.assertEqual("model: manual-model\n", preset.read_text())

    def test_worker_batch_restores_presets_if_a_write_fails(self):
        developer = self.checkout / "developer/worker.yaml"
        previous = b"# keep this comment\nmodel: previous\n"
        developer.write_bytes(previous)
        write = project_setup.write_atomic

        def fail_second(path, value, mode):
            if path.parent.name == "reviewer":
                raise OSError("synthetic write failure")
            write(path, value, mode)

        with patch.object(project_setup, "write_atomic", side_effect=fail_second):
            with self.assertRaisesRegex(OSError, "synthetic write failure"):
                project_setup.save_workers(self.home, self.checkout,
                                           [("developer", "codex", "new", None),
                                            ("reviewer", "codex", "new", None)])
        self.assertEqual(previous, developer.read_bytes())
        self.assertFalse((self.checkout / "reviewer/worker.yaml").exists())

    def test_installed_setup_rejects_interactive_login_only_without_changing_preset(self):
        profile = self.checkout / "developer"
        profile.mkdir(exist_ok=True)
        preset = profile / "worker.yaml"
        before = b"agent: codex\nmodel: previous-codex\n"
        preset.write_bytes(before)
        login_home = self.root / "user"
        login = login_home / ".copilot/config.json"
        login.parent.mkdir(parents=True)
        login.write_text('{"token": "synthetic-interactive-token"}')
        self.env["HOME"] = str(login_home)
        result = self.setup_command("worker", "developer", "--agent", "copilot", status=1)
        self.assertIn("Configure COPILOT_GITHUB_TOKEN", result.stderr)
        self.assertNotIn("synthetic-interactive-token", result.stdout + result.stderr)
        self.assertEqual(before, preset.read_bytes())

    def test_preflight_validates_the_candidate_before_saving_and_can_check_without_writing(self):
        (self.home / "profiles/custom").mkdir(parents=True)
        (self.home / "profiles/custom/config.yaml").touch()
        preset = self.checkout / "custom/worker.yaml"
        with patch.object(project_setup, "check_copilot") as check:
            command = ["--deployment-root", str(self.root), "worker", "custom", "--agent", "copilot"]
            self.assertEqual(0, project_setup.main([*command, "--check"]))
            self.assertFalse(preset.exists())
            check.assert_called_once_with(self.home, self.checkout, "auto", host_mode=False, require_policy_binding=False)
            self.assertEqual(0, project_setup.main(command))
            self.assertEqual("agent: copilot\n", preset.read_text())
            self.assertFalse((self.checkout / "reviewer/worker.yaml").exists())
            check.side_effect = ValueError("fixture policy failure")
            self.assertEqual(1, project_setup.main([*command, "--model", "other"]))
            self.assertEqual("agent: copilot\n", preset.read_text())

    def test_host_mode_is_an_explicit_profile_option_and_checks_before_writing(self):
        command = ["--deployment-root", str(self.root), "worker", "developer", "--agent", "copilot"]
        preset = self.checkout / "developer/worker.yaml"
        with patch.object(project_setup, "check_copilot") as check:
            self.assertEqual(0, project_setup.main([*command, "--host-mode", "--check"]))
            check.assert_called_once_with(self.home, self.checkout, "auto", host_mode=True, require_policy_binding=False)
            self.assertFalse(preset.exists())
            self.assertEqual(0, project_setup.main([*command, "--host-mode"]))
            self.assertIn("host_mode: true", preset.read_text())
            self.assertFalse((self.checkout / "reviewer/worker.yaml").exists())
            check.side_effect = ValueError("fixture policy failure")
            self.assertEqual(1, project_setup.main([*command, "--sandboxed"]))
            self.assertIn("host_mode: true", preset.read_text())
            check.side_effect = None
            self.assertEqual(0, project_setup.main([*command, "--sandboxed"]))
            check.assert_called_with(self.home, self.checkout, "auto", host_mode=False, require_policy_binding=False)
            self.assertIn("host_mode: false", preset.read_text())

    def test_checks_all_worker_candidates_before_saving(self):
        reviewer = self.checkout / "reviewer/worker.yaml"
        reviewer.parent.mkdir(exist_ok=True)
        original = "model: previous-codex\n"
        reviewer.write_text(original)
        with patch.object(project_setup, "check_copilot", side_effect=[None, ValueError("fixture failure")]) as check:
            with self.assertRaisesRegex(ValueError, "fixture failure"):
                project_setup.save_workers(self.home, self.checkout,
                                           [("developer", "copilot", "", None),
                                            ("reviewer", "copilot", "fixture-model", True)], require_local_host=True)
            check.assert_has_calls([
                call(self.home, self.checkout, "auto", host_mode=False, require_policy_binding=False),
                call(self.home, self.checkout, "fixture-model", host_mode=True, require_policy_binding=True),
            ])
        self.assertFalse((self.checkout / "developer/worker.yaml").exists())
        self.assertEqual(original, reviewer.read_text())
        with patch.object(project_setup, "check_copilot") as check:
            project_setup.save_workers(self.home, self.checkout,
                                       [("developer", "codex", "", None), ("reviewer", "copilot", "", None)])
            check.assert_called_once_with(self.home, self.checkout, "auto", host_mode=False, require_policy_binding=False)
        self.assertFalse((self.checkout / "developer/worker.yaml").exists())
        self.assertEqual("agent: copilot\n", (self.checkout / "reviewer/worker.yaml").read_text())

    def test_cron_show_edit_cancel_and_invalid_input(self):
        self.assertIn("operational:", self.setup_command("cron", "show").stdout)
        self.assertFalse(self.cron.exists())
        self.editor("exit 0\n")
        self.setup_command("cron", "edit")
        self.assertFalse(self.cron.exists())
        self.editor("printf 'jobs:\\n  operational:\\n    enabled: false\\n' > \"$1\"\n")
        self.setup_command("cron", "edit")
        before = self.cron.read_text()
        self.assertEqual(before, self.setup_command("cron", "show").stdout)
        for edit, diagnostic in [
            ("printf 'jobs: [\\n' > \"$1\"\n", "valid YAML"),
            ("printf 'jobs:\\n  operational:\\n    schedule: invalid\\n' > \"$1\"\n", "cron expression"),
            ("printf 'quota_policy: invalid\\n' > \"$1\"\n", "quota_policy"),
            ("printf 'jobs: {}\\n' > \"$1\"\nexit 1\n", "cancelled"),
        ]:
            with self.subTest(diagnostic=diagnostic):
                self.editor(edit)
                self.assertIn(diagnostic, self.setup_command("cron", "edit", status=1).stderr)
                self.assertEqual(before, self.cron.read_text())
