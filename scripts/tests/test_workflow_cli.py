import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

import install
import runtime_packages


TEMPLATE = Path(__file__).resolve().parents[2]


class WorkflowHelpTest(unittest.TestCase):
    def test_source_and_installed_help_work_without_python_site_packages(self):
        commands = {
            (): ("bootstrap", "worker"),
            ("bootstrap",): ("--parent DIRECTORY",),
            ("install",): ("{init,update,check,uninstall}",),
            ("install", "init"): ("--workflow-repo",),
            ("install", "update"): ("--approve-command",),
            ("install", "check"): ("project binding",),
            ("install", "uninstall"): ("retaining deployment data",),
            ("shell",): ("Open the deployment shell.",),
            ("setup",): ("the gateway service",),
            ("setup", "worker"): ("Hermes profile", "CLI that runs card work", "set the worker model override",
                                   "clear the worker model override"),
            ("setup", "cron"): ("{show,edit}",),
            ("setup", "service"): ("{enable,disable,restart,status,run}",),
            ("update",): ("--reconcile-from", "--approve-command"),
            ("quota",): ("Show Codex quota and reset times.",),
            ("worker",): ("forget-copilot",),
            ("worker", "view"): ("--board",),
            ("worker", "take"): ("--board", "--force"),
            ("worker", "forget-copilot"): ("--board",),
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            binaries = root / "bin"
            binaries.mkdir()
            python = binaries / "python3"
            python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -S "$@"\n')
            python.chmod(0o700)
            env = {"PATH": f"{binaries}{os.pathsep}{os.defpath}", "HOME": str(root), "PYTHONDONTWRITEBYTECODE": "1"}
            home = root / ".hermes-local"
            runtime_packages.deploy(runtime_packages.prepare(TEMPLATE, home))
            launcher = install.install_root_launcher(home, script="workflow")
            source = home / "kanban-workflow/source"
            source.mkdir()
            shutil.copy2(TEMPLATE / "bootstrap.sh", source)

            for entry in (TEMPLATE / "scripts/workflow", launcher):
                for command, expected in commands.items():
                    with self.subTest(entry=entry, command=command):
                        result = subprocess.run([entry, *command, "--help"], cwd=root, env=env,
                                                capture_output=True, text=True, timeout=15)
                        self.assertEqual(0, result.returncode, result.stderr)
                        self.assertEqual("", result.stderr)
                        self.assertIn(" ".join(("./workflow", *command)), result.stdout)
                        help_text = " ".join(result.stdout.split())
                        for item in expected:
                            self.assertIn(item, help_text)
                        if command in (("worker", "view"), ("worker", "forget-copilot")):
                            self.assertNotIn("--force", help_text)
                        if command in (("install", "check"), ("install", "uninstall")):
                            self.assertNotIn("--workflow-repo", help_text)
