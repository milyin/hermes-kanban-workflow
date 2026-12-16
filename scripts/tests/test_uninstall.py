# Copyright (c) 2026

from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
import json
from io import StringIO
import os
from pathlib import Path

import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import install
from runtime_packages import CODE_ROOT, save_state
from template_update import INSTALLED_REF


class UninstallTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve()
        self.root = self.workspace / "project"
        self.home = self.root / ".hermes-local"
        self.runtime = self.home / "kanban-workflow"
        self.source = self.runtime / "source"
        self.source.mkdir(parents=True)
        self.config = self.home / "config.yaml"
        self.project = self.root / ".hermes-kanban-project-workflow"
        self.project.mkdir()
        self.env = patch.dict(os.environ, {"HERMES_INSTALL_PARENT": str(self.root),
                                           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        template = patch.object(install, "TEMPLATE", self.source)
        template.start()
        self.addCleanup(template.stop)
        native = patch.object(install, "hermes", side_effect=self.native_config)
        self.hermes = native.start()
        self.addCleanup(native.stop)

    def native_config(self, root, command, action, key, *args, capture=False):
        self.assertEqual(self.root, root)
        self.assertEqual(("config", "kanban.dispatch_in_gateway"), (command, key))
        data = yaml.safe_load(self.config.read_text()) or {}
        kanban = data.setdefault("kanban", {})
        if action == "get":
            value = kanban.get("dispatch_in_gateway", True)
            if value == "n":
                value = False
            return json.dumps(value)
        if action == "set":
            kanban["dispatch_in_gateway"] = json.loads(args[0])
        else:
            self.assertEqual("unset", action)
            del kanban["dispatch_in_gateway"]
        self.config.write_text(json.dumps(data))
        return ""

    def cli(self, *args, status=0):
        log = StringIO()
        with redirect_stdout(log), redirect_stderr(log):
            self.assertEqual(status, install.main(args), log.getvalue())
        return log.getvalue()

    def write(self, path, text):
        path = self.workspace / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def snapshot(self):
        result = {}
        for path in self.workspace.rglob("*"):
            # Compare regular files, symlink destinations and modes without following links.
            relative = path.relative_to(self.workspace).as_posix()
            if path.is_symlink():
                result[relative] = ("link", str(path.readlink()))
            elif path.is_file():
                result[relative] = (path.stat().st_mode, hashlib.sha256(path.read_bytes()).hexdigest())
        return result

    def simulated_setup(self):
        # Only the native Hermes and package operations are substituted. The real installer
        # runs its deployment lock, lifecycle checks, launcher creation and metadata handling.
        path = self.home / CODE_ROOT / "kanban.py"
        self.write(path, "retained runtime code")
        self.write(self.home / "workflow-venv/bin/python", "test interpreter")
        save_state(self.home, {(CODE_ROOT / "kanban.py").as_posix(): "workflow/kanban.py"}, ())
        self.alias = self.runtime / "kanban.py"
        if not self.alias.is_symlink():
            self.alias.symlink_to("code/kanban.py")

    def initialize(self):
        subprocess.run(["git", "init", "-q", self.source], check=True)
        subprocess.run(["git", "-C", self.source, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                        "-c", "commit.gpgsign=false", "commit", "-qm", "Fixture", "--allow-empty"], check=True)
        with patch.object(install, "initialize_workflow"), patch.object(install, "check_prerequisites"), \
                patch.object(install, "check_hermes_features"), \
                patch.object(install, "registered_repository", return_value=self.project), \
                patch.object(install, "configure_workprompts", return_value=self.project), \
                patch.object(install, "review_project_workflow"), \
                patch.object(install, "prepare_workflow_branch"), patch.object(install, "configure_field_service"), \
                patch.object(install, "project_repositories"), patch.object(install, "prepare_board", return_value="default"), \
                patch.object(install, "setup_settings", return_value={"HERMES_DASHBOARD_ACCESS": "local"}), \
                patch.object(install, "refresh_workflow", side_effect=lambda *args, **kwargs: self.simulated_setup()), \
                patch.object(install, "configure_cron_jobs"), patch.object(install, "configure_native_dispatch"), \
                patch.object(install, "configure_approvals"), patch.object(install, "protect_if_deployed"):
            self.cli("init", "--non-interactive")
            installed = subprocess.check_output(["git", "-C", self.source, "rev-parse", INSTALLED_REF])
            self.cli("init", "--non-interactive")
            self.assertEqual(installed, subprocess.check_output(["git", "-C", self.source, "rev-parse", INSTALLED_REF]))

    def check_ready(self):
        with patch.object(install, "configure_workprompts", return_value=self.project), \
                patch.object(install, "prompt_commit"), patch.object(install, "project_repositories"), \
                patch.object(install, "configured_board", return_value="default"), patch.object(install, "read_board", return_value={"archived": False}):
            self.assertIn("ready for scratch cards", self.cli("check"))

    def test_completed_setup_cycle_preserves_state_and_external_installations(self):
        self.initialize()
        self.check_ready()
        self.write(self.root / "env.sh", "changed generated script")
        (self.root / "quota.sh").chmod(0o700)
        (self.root / "session.sh").unlink()
        external = self.write("separate-codex/bin/codex", "separate Codex")
        (self.root / "session.sh").symlink_to(external)
        for path in (self.source / "untracked.txt", self.project / "board.yaml",
                     self.runtime / "code/local-plugin.py", self.home / "profiles/developer/user.md",
                     self.home / "codex/config.toml", self.home / "codex/auth.json", self.home / "credentials/app.pem",
                     self.home / "cron/jobs.json", self.root / "unrelated.txt", "separate-hermes/bin/hermes",
                     "separate-hermes/config.yaml", "separate-codex/config.toml"):
            self.write(path, f"sentinel for {Path(path).name}\n")
        initial_config = {"kanban": {"dispatch_in_gateway": True, "review_dispatch": False, "max_concurrent": 3},
                          "terminal": {"backend": "local"}}
        self.config.write_text(json.dumps(initial_config))
        with closing(sqlite3.connect(self.home / "kanban.db")) as db, db:
            db.execute("CREATE TABLE cards (title text)")
            db.execute("INSERT INTO cards VALUES ('existing card')")
        before = self.snapshot()
        log = self.cli("uninstall")
        self.assertIn("Removed update.sh", log)
        self.assertIn("Kept occupied env.sh", log)
        after = self.snapshot()
        self.assertEqual({"project/workflow", "project/update.sh", "project/setup.sh",
                          "project/.hermes-local/kanban-workflow/kanban.py"},
                         before.keys() - after.keys())
        self.assertEqual({"project/.hermes-local/kanban-workflow/uninstalled"}, after.keys() - before.keys())
        self.assertEqual({"project/.hermes-local/config.yaml"},
                         {path for path in before.keys() & after.keys() if before[path] != after[path]})
        expected_config = {**initial_config, "kanban": {**initial_config["kanban"], "dispatch_in_gateway": False}}
        self.assertEqual(expected_config, json.loads(self.config.read_text()))
        self.assertNotIn("Removed ", self.cli("uninstall"))
        self.assertEqual(after, self.snapshot())
        writes = [call for call in self.hermes.call_args_list if call.args[2] == "set"]
        self.assertEqual(1, len(writes))
        self.assertIn("uninstalled", self.cli("check", status=1))
        with patch.object(install, "check_prerequisites", side_effect=AssertionError("reinstall should use retained runtime")):
            self.assertIn("reinstalled", self.cli("init"))
        self.assertEqual(before, self.snapshot())
        self.check_ready()

    def test_interrupted_prerequisite_check_retains_source_and_project(self):
        self.write(self.source / "note", "unknown source file")
        self.write(self.project / "note", "project settings from interrupted setup")
        with patch.object(install, "select_project_workflow", return_value=(self.project, "main")), \
                patch.object(install, "review_project_workflow"), \
                patch.object(install, "check_prerequisites", side_effect=RuntimeError("fixture dependency unavailable")):
            self.assertIn("fixture dependency unavailable", self.cli("init", "--non-interactive", status=1))
        before = self.snapshot()
        self.assertIn("uninstalled", self.cli("uninstall"))
        self.assertIn("uninstalled", self.cli("uninstall"))
        after = self.snapshot()
        self.assertEqual(before, {path: after[path] for path in before})
        self.assertTrue((self.home / install.FRESH_INSTALL_PENDING).is_file())
        self.assertEqual(install.DISABLED_GATEWAY_CONFIG, self.config.read_bytes())
        self.hermes.assert_not_called()
        self.initialize()
        self.check_ready()

    def test_reinstall_restores_disabled_and_default_dispatch_and_keeps_later_config_edits(self):
        self.initialize()
        for value in (False, None):
            with self.subTest(previous=value):
                kanban = {"review_dispatch": True}
                if value is not None:
                    kanban["dispatch_in_gateway"] = value
                self.config.write_text(json.dumps({"kanban": kanban}))
                self.cli("uninstall")
                self.assertIs(False, json.loads(self.config.read_text())["kanban"]["dispatch_in_gateway"])
                self.config.write_text(json.dumps({"kanban": {**kanban, "dispatch_in_gateway": False},
                                                   "terminal": {"backend": "local"}}))
                self.cli("uninstall")
                self.cli("init")
                self.assertEqual({"kanban": kanban, "terminal": {"backend": "local"}},
                                 json.loads(self.config.read_text()))

    def test_uninstall_and_reinstall_empty_and_comments_only_config(self):
        self.initialize()
        for contents in ("", "# User note\n", "# User note without a final newline", "\ufeff# UTF-8 note"):
            with self.subTest(contents=contents):
                self.config.write_text(contents)
                self.cli("uninstall")
                self.assertIs(False, yaml.safe_load(self.config.read_text())["kanban"]["dispatch_in_gateway"])
                self.cli("uninstall")
                self.cli("init")
                self.assertEqual(contents, self.config.read_text())
        self.hermes.assert_not_called()

    def test_uninstall_and_reinstall_native_yaml_boolean_without_rewriting_config(self):
        self.initialize()
        contents = "kanban: {dispatch_in_gateway: n, review_dispatch: true}\n"
        self.config.write_text(contents)
        for action in ("uninstall", "uninstall", "init"):
            self.cli(action)
            self.assertEqual(contents, self.config.read_text())
        self.assertTrue(all(call.args[2] == "get" for call in self.hermes.call_args_list))

    def test_changed_alias_and_unowned_entries_are_kept(self):
        self.initialize()
        outsider = self.write("somewhere/other.py", "external sentinel")
        self.alias.unlink()
        self.alias.symlink_to(outsider)
        alias = self.runtime / "roles.py"
        alias.symlink_to("code/roles.py")
        self.assertIn("Kept occupied .hermes-local/kanban-workflow/kanban.py", self.cli("uninstall"))
        self.assertIn("before reinstalling", self.cli("init", status=1))
        self.assertEqual(outsider, self.alias.readlink())
        self.assertEqual(Path("code/roles.py"), alias.readlink())
        self.assertTrue((self.home / install.UNINSTALLED).exists())

    def test_refuses_foreign_template_and_symlinked_lock_marker_or_config(self):
        with patch.object(install, "TEMPLATE", self.workspace / "other-template"), \
                patch.dict(os.environ, {}, clear=True):
            self.assertIn("bootstrap", self.cli("uninstall", status=1))
        outsider = self.write("somewhere/lock", "external sentinel")
        lock = self.home / "deployment.lock"
        lock.symlink_to(outsider)
        self.cli("uninstall", status=1)
        self.assertEqual("external sentinel", outsider.read_text())
        self.assertFalse((self.home / install.UNINSTALLED).exists())
        lock.unlink()
        marker = self.home / install.UNINSTALLED
        marker.symlink_to(outsider)
        self.cli("uninstall", status=1)
        self.assertEqual(outsider, marker.readlink())
        marker.unlink()
        self.config.symlink_to(outsider)
        self.cli("uninstall", status=1)
        self.assertEqual(outsider, self.config.readlink())
        self.assertEqual("external sentinel", outsider.read_text())
        self.assertFalse(marker.exists())
