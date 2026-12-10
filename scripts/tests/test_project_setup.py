import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import install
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
        self.launcher = install.install_root_launcher(self.home, script="setup.sh")
        python = self.home / "workflow-venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        (self.home / "kanban-workflow/default-codex-model").write_text("fixture-default\n")
        self.env = {**os.environ, "HERMES_KANBAN_TASK": "", "HERMES_DELEGATED_CHILD_CONTEXT": ""}
        self.cron = self.checkout / "cron.yaml"

    def setup_command(self, *args, status=0):
        result = subprocess.run([self.launcher, *args], cwd=self.root, env=self.env, stdin=subprocess.DEVNULL,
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
        self.assertIn("copilot with model fixture-model", self.setup_command(
            "worker", "developer", "--agent", "copilot", "--model", "fixture-model").stdout)
        self.assertIn("Keep this guidance.", preset.read_text())
        before = preset.read_bytes()
        self.assertIn("single model ID", self.setup_command(
            "worker", "developer", "--model", "invalid model", status=1).stderr)
        self.assertEqual(before, preset.read_bytes())
        self.assertIn("codex with model fixture-default", self.setup_command("worker", "reviewer").stdout)
        self.assertEqual("developer: []\n", approval.read_text())
        self.assertEqual('{"synthetic": true}\n', auth.read_text())
        self.assertIn("copilot with model auto", self.setup_command("worker", "developer", "--default-model").stdout)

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
