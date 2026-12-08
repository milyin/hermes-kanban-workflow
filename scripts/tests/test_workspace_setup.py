# Copyright (c) 2026

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_project import checkout, git

import workspace_setup
import workprompts
from project_branches import commit_workflow_edits, configure_branch, sync_project_branch


REPO = "Example/Project_Workspace"
URL = f"https://github.com/{REPO}.git"
BRANCH = "project/definition"
FEATURE = f"refs/remotes/origin/{BRANCH}"
SANDBOX = {"version": 1, "filesystem": "workspace", "network": {"enabled": False}}
DEFAULTS = sorted([f"{role}/prompt.md" for role in workprompts.PROFILES] + ["codex-sandbox.yaml", "repositories.yaml"])


class WorkspaceSetupTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.parent = self.root / "deployment"
        self.parent.mkdir()
        self.workflow = self.parent / workspace_setup.WORKPROMPTS_NAME
        self.bare = self.root / "remote.git"
        self.bare.mkdir()
        git(self.bare, "init", "--bare", "-b", "main")
        self.env = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{self.bare.as_uri()}.insteadOf",
            "GIT_CONFIG_VALUE_0": URL,
            "GIT_AUTHOR_NAME": "Hermes test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Hermes test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        environment = patch.dict(os.environ, self.env)
        environment.start()
        self.addCleanup(environment.stop)

    def push_origin(self, *, feature=False):
        source = self.root / "source"
        checkout(source, URL)
        (source / "README.md").write_text("Operator-owned source.\n")
        git(source, "add", "README.md")
        git(source, "commit", "-m", "Add existing project README")
        git(source, "push", str(self.bare), "main")
        if feature:
            git(source, "switch", "-c", BRANCH)
            (source / "AGENTS.md").write_text("Guidance on this branch.\n")
            git(source, "add", "AGENTS.md")
            git(source, "commit", "-m", "Add ordinary workspace guidance")
            git(source, "push", str(self.bare), BRANCH)
        return source

    def repo_names(self, branch):
        return git(self.bare, "ls-tree", "-r", "--name-only", f"refs/heads/{branch}").splitlines()

    def test_matching_clones_keep_dirty_files_and_require_clean_switch(self):
        self.push_origin(feature=True)
        for destination, clone in (
            (self.workflow, lambda branch: workspace_setup.acquire_workprompts(self.workflow, URL, branch)),
            (self.workflow, lambda branch: workspace_setup.acquire_workprompts(self.workflow, REPO, branch)),
        ):
            with self.subTest(destination=destination):
                clone("main")
                note = destination / "unfinished.txt"
                note.write_text("Preserve this work.")
                self.assertEqual(destination, clone("main"))
                with self.assertRaisesRegex(ValueError, "Commit or stash"):
                    clone(BRANCH)
                self.assertEqual("Preserve this work.", note.read_text())
                self.assertEqual("main", git(destination, "branch", "--show-current"))
                note.unlink()
                self.assertEqual(destination, clone(BRANCH))
                self.assertEqual(BRANCH, git(destination, "branch", "--show-current"))

    def test_conflicting_ignored_file_prevents_existing_checkout_branch_change(self):
        source = self.push_origin()
        (source / ".gitignore").write_text("/private-local\n")
        git(source, "add", ".gitignore")
        git(source, "commit", "-m", "Ignore local settings")
        git(source, "push", str(self.bare), "main")
        git(source, "switch", "-c", BRANCH)
        (source / "private-local").write_text("Branch file")
        git(source, "add", "-f", "private-local")
        git(source, "commit", "-m", "Track configuration on feature")
        git(source, "push", str(self.bare), BRANCH)
        workspace_setup.acquire_workprompts(self.workflow, URL)
        (self.workflow / "private-local").write_text("Operator's private settings")
        with self.assertRaisesRegex(ValueError, "ignored local files"):
            workspace_setup.acquire_workprompts(self.workflow, URL, BRANCH)
        self.assertEqual("main", git(self.workflow, "branch", "--show-current"))
        self.assertEqual("Operator's private settings", (self.workflow / "private-local").read_text())

    def test_nonmatching_fixed_destination_is_preserved(self):
        self.push_origin()
        checkout(self.workflow, "https://github.com/Other/Project.git")
        existing = git(self.workflow, "rev-parse", "HEAD")
        with self.assertRaisesRegex(ValueError, "occupied by a different checkout or files"):
            workspace_setup.acquire_workprompts(self.workflow, URL)
        self.assertEqual(existing, git(self.workflow, "rev-parse", "HEAD"))
        occupied = self.parent / "occupied"
        occupied.mkdir()
        (occupied / "operator.txt").write_text("preserved")
        with self.assertRaisesRegex(ValueError, "occupied by a different checkout or files"):
            workspace_setup.acquire_workprompts(occupied, URL)
        self.assertEqual("preserved", (occupied / "operator.txt").read_text())

    def initialize_installation(self, destination, starting_branch):
        workspace_setup.acquire_workprompts(destination, URL, starting_branch)
        branch = configure_branch(destination, destination.parent / ".hermes-local")
        workprompts.initialize(destination, sandbox_policy=SANDBOX)
        sync_project_branch(destination)
        return branch

    def test_installations_publish_only_to_their_own_branch(self):
        self.push_origin(feature=True)
        first = self.initialize_installation(self.workflow, BRANCH)
        second_checkout = self.root / "other-installation" / workspace_setup.WORKPROMPTS_NAME
        second_checkout.parent.mkdir()
        second = self.initialize_installation(second_checkout, "main")
        self.assertNotEqual(first, second)
        self.assertEqual(["AGENTS.md", "README.md"], self.repo_names(BRANCH))
        self.assertEqual(["README.md"], self.repo_names("main"))
        self.assertEqual(sorted(["AGENTS.md", "README.md", *DEFAULTS]), self.repo_names(first))
        self.assertEqual(sorted(["README.md", *DEFAULTS]), self.repo_names(second))
        (self.workflow / "developer/prompt.md").write_text("New project guidance\n")
        (self.workflow / "GOALS.md").write_text("Project goals\n")
        (self.workflow / "unrelated.txt").write_text("Keep local")
        commit_workflow_edits(self.workflow)
        sync_project_branch(self.workflow)
        self.assertEqual("New project guidance", git(self.bare, "show", f"{first}:developer/prompt.md"))
        self.assertIn("GOALS.md", self.repo_names(first))
        self.assertNotIn("unrelated.txt", self.repo_names(first))
        self.assertNotEqual("New project guidance", git(self.bare, "show", f"{second}:developer/prompt.md"))

    def test_memory_tool_publishes_immediately_on_the_installation_branch(self):
        self.push_origin()
        branch = self.initialize_installation(self.workflow, "main")
        start = git(self.workflow, "rev-parse", "HEAD")
        new = workprompts.edit_memory(self.workflow, "developer", expected_commit=start,
                                     facts={"example": "Remember the project rule.\n"}, escalations={})
        self.assertEqual(new, git(self.bare, "rev-parse", branch))
        self.assertEqual("Remember the project rule.", git(self.bare, "show", f"{branch}:developer/memory/example.md"))
        self.assertEqual(["README.md"], self.repo_names("main"))

    def test_empty_remote_gets_the_installation_branch_only(self):
        branch = self.initialize_installation(self.workflow, "main")
        self.assertEqual(branch, git(self.workflow, "branch", "--show-current"))
        self.assertEqual(branch, git(self.bare, "branch", "--format=%(refname:short)"))
        self.assertEqual(DEFAULTS, self.repo_names(branch))

    def test_failed_push_keeps_local_revision_for_retry(self):
        self.push_origin()
        branch = self.initialize_installation(self.workflow, "main")
        (self.workflow / "coordinator/prompt.md").write_text("Preserved project change\n")
        commit_workflow_edits(self.workflow)
        head = git(self.workflow, "rev-parse", "HEAD")
        git(self.bare, "config", "receive.denyCurrentBranch", "refuse")
        hook = self.bare / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o700)
        with self.assertRaisesRegex(ValueError, "saved locally"):
            sync_project_branch(self.workflow)
        self.assertEqual(head, git(self.workflow, "rev-parse", "HEAD"))
        hook.unlink()
        sync_project_branch(self.workflow)
        self.assertEqual(head, git(self.bare, "rev-parse", branch))


if __name__ == "__main__":
    unittest.main()
