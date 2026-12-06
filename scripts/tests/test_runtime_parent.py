# Copyright (c) 2026

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import install
import project
import workspace_setup
from test_project import checkout, git, MANIFEST


class RuntimeParentTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        home = patch.object(Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)

    def test_explicit_project_init_rejects_runtime_in_home_before_creating_it(self):
        template = self.home / "template"
        template.mkdir()
        workspace = self.home / "workspace"
        checkout(workspace, MANIFEST["workspace"]["url"])
        manifest = {**MANIFEST, "authoritative_docs": [], "repositories": []}
        (workspace / project.MANIFEST_FILE).write_text(json.dumps(manifest))
        (workspace / ".gitignore").write_text("/.worktrees/\n")
        git(workspace, "add", ".")
        git(workspace, "commit", "-m", "Approve project configuration")
        git(workspace, "update-ref", "refs/remotes/origin/main", "HEAD")
        stderr = StringIO()
        with patch.object(install, "TEMPLATE", template), patch.object(install, "check_prerequisites") as prereqs, \
                redirect_stderr(stderr):
            self.assertEqual(1, install.main(["init", "--non-interactive", "--workspace-repo", "example/workspace",
                                              "--workspace-branch", "main", "--workflow-repo", "example/workflow",
                                              "--workflow-branch", "main"]))
        self.assertIn("directly in your home directory", stderr.getvalue())
        prereqs.assert_not_called()
        self.assertFalse((self.home / ".hermes-local").exists())
        self.assertFalse((workspace / ".hermes-local").exists())
        self.assertFalse((self.home / project.WORKSPACE_NAME).exists())

    def test_checkout_acquisition_refuses_before_running_git(self):
        with patch.object(workspace_setup.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "directly in your home directory"):
                workspace_setup.acquire_workspace(self.home, "https://github.com/example/workspace", None)
            with self.assertRaisesRegex(ValueError, "directly in your home directory"):
                workspace_setup.acquire_workspace(self.home, None)
        run.assert_not_called()
        self.assertEqual([], list(self.home.iterdir()))

    def test_nested_runtime_and_legacy_standalone_remain_available(self):
        parent = self.home / "dedicated parent"
        parent.mkdir()
        self.assertEqual(parent / project.WORKSPACE_NAME, workspace_setup.workspace_destination(parent))
        template = self.home / "template"
        template.mkdir()
        with patch.object(install, "check_prerequisites", side_effect=RuntimeError("next setup step")) as prereqs:
            with self.assertRaisesRegex(RuntimeError, "next setup step"):
                install.install(template, None, "init", False, True, None)
        prereqs.assert_called_once_with(template)

    def test_existing_home_root_runtime_can_still_be_checked(self):
        workspace = self.home / "workspace"
        workspace.mkdir()
        runtime = self.home / ".hermes-local"
        marker = runtime / project.WORKSPACE_ROOT_FILE
        marker.parent.mkdir(parents=True)
        marker.write_text(str(workspace) + "\n")
        with patch.object(install, "validate_workspace") as validate, \
                patch.object(install, "ensure_default_jobs") as cron, \
                patch.object(install, "check_deployment", return_value="p_example") as verify, redirect_stdout(StringIO()):
            install.install(workspace, MANIFEST, "check", False, False, None)
        validate.assert_called_once_with(workspace, MANIFEST, home=runtime)
        verify.assert_called_once_with(workspace, MANIFEST)
        cron.assert_not_called()
