# Copyright (c) 2026

from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from test_project import checkout, git, project

import workspace_setup
import workprompts


REPO = "Example/Project_Workspace"
URL = f"https://github.com/{REPO}.git"
BRANCH = "project/definition"
FEATURE = f"refs/remotes/origin/{BRANCH}"
SANDBOX = {"version": 1, "filesystem": "workspace", "network": {"enabled": False}}
DEFAULTS = sorted([f"{role}/prompt.md" for role in workprompts.PROFILES] + ["codex-sandbox.yaml"])


class WorkspaceSetupTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.parent = self.root / "deployment"
        self.parent.mkdir()
        self.workflow = self.parent / workspace_setup.WORKPROMPTS_NAME
        self.workspace = self.parent / project.WORKSPACE_NAME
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

    def publish(self, branch="main"):
        return workspace_setup.publish_workprompts(self.workflow, branch, sandbox_policy=SANDBOX)

    def test_workspace_default_and_selected_branches_preserve_contents(self):
        self.push_origin(feature=True)
        self.workspace.mkdir(mode=0o700)
        self.assertEqual(self.workspace, workspace_setup.acquire_workspace(self.parent, URL, BRANCH))
        self.assertEqual(BRANCH, git(self.workspace, "branch", "--show-current"))
        self.assertEqual(FEATURE, git(self.workspace, "rev-parse", "--symbolic-full-name", "@{upstream}"))
        self.assertEqual("Guidance on this branch.\n", (self.workspace / "AGENTS.md").read_text())
        self.assertEqual(0o700, self.workspace.stat().st_mode & 0o777)
        self.assertEqual(self.workspace, workspace_setup.acquire_workspace(self.parent, URL))
        self.assertEqual("main", git(self.workspace, "branch", "--show-current"))
        self.assertFalse((self.workspace / "AGENTS.md").exists())

    def test_missing_workspace_branch_uses_remote_default_and_is_local(self):
        source = self.push_origin(feature=True)
        git(self.bare, "symbolic-ref", "HEAD", f"refs/heads/{BRANCH}")
        output = StringIO()
        with redirect_stdout(output):
            workspace_setup.acquire_workspace(self.parent, URL, "planned")
        self.assertEqual("planned", git(self.workspace, "branch", "--show-current"))
        self.assertEqual(git(source, "rev-parse", "HEAD"), git(self.workspace, "rev-parse", "HEAD"))
        self.assertIn(f"Created local branch planned from the remote default {BRANCH}", output.getvalue())
        self.assertEqual("", git(self.bare, "for-each-ref", "refs/heads/planned"))

    def test_empty_workspace_gets_one_real_local_commit_on_the_selected_branch(self):
        workspace_setup.acquire_workspace(self.parent, URL, BRANCH)
        self.assertEqual(BRANCH, git(self.workspace, "branch", "--show-current"))
        self.assertEqual("1", git(self.workspace, "rev-list", "--count", "HEAD"))
        self.assertEqual("", git(self.workspace, "ls-tree", "--name-only", "HEAD"))
        self.assertEqual("", git(self.bare, "for-each-ref", "refs/heads"))

    def test_matching_clones_keep_dirty_files_and_require_clean_switch(self):
        self.push_origin(feature=True)
        for destination, clone in (
            (self.workspace, lambda branch: workspace_setup.acquire_workspace(self.parent, URL, branch)),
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
        workspace_setup.acquire_workspace(self.parent, URL)
        (self.workspace / "private-local").write_text("Operator's private settings")
        with self.assertRaisesRegex(ValueError, "ignored local files"):
            workspace_setup.acquire_workspace(self.parent, URL, BRANCH)
        self.assertEqual("main", git(self.workspace, "branch", "--show-current"))
        self.assertEqual("Operator's private settings", (self.workspace / "private-local").read_text())

    def test_nonmatching_fixed_destination_is_preserved(self):
        self.push_origin()
        checkout(self.workspace, "https://github.com/Other/Project.git")
        existing = git(self.workspace, "rev-parse", "HEAD")
        with self.assertRaisesRegex(ValueError, "occupied by a different checkout or files"):
            workspace_setup.acquire_workspace(self.parent, URL)
        self.assertEqual(existing, git(self.workspace, "rev-parse", "HEAD"))
        self.workflow.mkdir()
        (self.workflow / "operator.txt").write_text("preserved")
        with self.assertRaisesRegex(ValueError, "occupied by a different checkout or files"):
            workspace_setup.acquire_workprompts(self.workflow, URL)
        self.assertEqual("preserved", (self.workflow / "operator.txt").read_text())

    def test_same_remote_clones_remain_independent_git_repositories(self):
        self.push_origin()
        workspace_setup.acquire_workspace(self.parent, URL)
        workspace_setup.acquire_workprompts(self.workflow, URL)
        self.assertNotEqual(workspace_setup.git_common_directory(self.workspace),
                            workspace_setup.git_common_directory(self.workflow))

    def test_workflow_publish_only_adds_missing_files_and_retry_does_not_duplicate_commit(self):
        source = self.push_origin(feature=True)
        (source / "architect").mkdir()
        (source / "architect/prompt.md").write_text("Custom architect prompt\n")
        (source / "github-app.yaml").write_text('{"owner_supplied":true}\n')
        git(source, "add", "architect/prompt.md", "github-app.yaml")
        git(source, "commit", "-m", "Existing custom prompt and data")
        git(source, "push", str(self.bare), BRANCH)
        previous = git(source, "rev-parse", "HEAD")
        workspace_setup.acquire_workprompts(self.workflow, REPO, BRANCH)
        self.assertEqual(self.workflow, self.publish(BRANCH))
        published = git(self.bare, "rev-parse", f"refs/heads/{BRANCH}")
        self.assertEqual(previous, git(self.bare, "rev-parse", f"{published}^"))
        self.assertEqual([name for name in DEFAULTS if name != "architect/prompt.md"],
                         git(self.bare, "diff", "--name-only", previous, published).splitlines())
        self.assertEqual("Custom architect prompt", git(self.bare, "show", f"{published}:architect/prompt.md"))
        self.assertEqual('{"owner_supplied":true}', git(self.bare, "show", f"{published}:github-app.yaml"))
        self.assertEqual(published, git(self.workflow, "rev-parse", "HEAD"))
        self.assertEqual(self.workflow, self.publish(BRANCH))
        self.assertEqual(published, git(self.bare, "rev-parse", f"refs/heads/{BRANCH}"))

    def test_empty_workflow_initializes_and_publishes_only_required_defaults(self):
        workspace_setup.acquire_workprompts(self.workflow, URL, BRANCH)
        self.assertEqual(BRANCH, git(self.workflow, "branch", "--show-current"))
        self.assertIsNone(workspace_setup.git_commit(self.workflow))
        self.publish(BRANCH)
        self.assertEqual(DEFAULTS, self.repo_names(BRANCH))
        self.assertEqual(1, int(git(self.bare, "rev-list", "--count", f"refs/heads/{BRANCH}")))
        self.assertEqual(FEATURE, git(self.workflow, "rev-parse", "--symbolic-full-name", "@{upstream}"))

    def test_missing_workflow_branch_is_published_with_defaults_from_remote_default(self):
        source = self.push_origin(feature=True)
        git(self.bare, "symbolic-ref", "HEAD", f"refs/heads/{BRANCH}")
        workspace_setup.acquire_workprompts(self.workflow, URL, "new-branch")
        previous = git(source, "rev-parse", "HEAD")
        self.assertEqual(previous, git(self.workflow, "rev-parse", "HEAD"))
        self.publish("new-branch")
        self.assertEqual(previous, git(self.bare, "rev-parse", "refs/heads/new-branch^"))
        self.assertEqual(sorted([*DEFAULTS, "README.md", "AGENTS.md"]), self.repo_names("new-branch"))
        self.assertEqual(previous, git(self.bare, "rev-parse", f"refs/heads/{BRANCH}"))

    def test_does_not_push_unrelated_local_commits_or_overwrite_dirty_documents(self):
        self.push_origin()
        workspace_setup.acquire_workprompts(self.workflow, URL)
        before = git(self.bare, "rev-parse", "main")
        path = self.workflow / "architect/prompt.md"
        path.parent.mkdir()
        path.write_text("Unfinished architecture guidance")
        with self.assertRaisesRegex(ValueError, "Commit or stash"):
            self.publish()
        git(self.workflow, "add", "architect/prompt.md")
        git(self.workflow, "commit", "-m", "Unpublished operator guidance")
        local = git(self.workflow, "rev-parse", "HEAD")
        with self.assertRaisesRegex(ValueError, "outside the remote history"):
            self.publish()
        self.assertEqual(before, git(self.bare, "rev-parse", "main"))
        self.assertEqual(local, git(self.workflow, "rev-parse", "HEAD"))
        self.assertEqual("Unfinished architecture guidance", path.read_text())

    def test_push_race_reseeds_against_live_head_and_keeps_concurrent_custom_file(self):
        source = self.push_origin()
        workspace_setup.acquire_workprompts(self.workflow, URL)
        run = workspace_setup.run_git
        pushed = []

        def competing_writer(directory, *args):
            if args[0] == "push":
                pushed.append(args)
                if len(pushed) == 1:
                    (source / "architect").mkdir()
                    (source / "architect/prompt.md").write_text("Written by the operator during setup.\n")
                    git(source, "add", "architect/prompt.md")
                    git(source, "commit", "-m", "Concurrent operator update")
                    git(source, "push", str(self.bare), "main")
            return run(directory, *args)

        with patch.object(workspace_setup, "run_git", side_effect=competing_writer):
            self.publish()
        self.assertEqual(2, len(pushed))
        self.assertTrue(all("--force" not in invocation for invocation in pushed))
        self.assertEqual(git(source, "rev-parse", "HEAD"), git(self.bare, "rev-parse", "main^"))
        self.assertEqual("Written by the operator during setup.\n", (self.workflow / "architect/prompt.md").read_text())

    def test_push_denials_are_explained_without_leaking_diagnostics_or_changing_checkout(self):
        self.push_origin()
        workspace_setup.acquire_workprompts(self.workflow, URL)
        before = git(self.workflow, "rev-parse", "HEAD")
        original = workspace_setup.run_git

        failures = (("GH013: Repository rule violations found", "branch protection or repository rules"),
                    ("fatal: Authentication failed", "denied authentication or write access"))
        for detail, expected in failures:
            with self.subTest(detail=detail):
                def rejected(directory, *args):
                    if args[0] == "push":
                        return subprocess.CompletedProcess(args, 1, "", f"{detail}: SECRET")
                    return original(directory, *args)

                with patch.object(workspace_setup, "run_git", side_effect=rejected):
                    with self.assertRaisesRegex(ValueError, expected) as failure:
                        self.publish()
                self.assertNotIn("SECRET", str(failure.exception))
        self.assertEqual(before, git(self.workflow, "rev-parse", "HEAD"))
        self.assertEqual(before, git(self.bare, "rev-parse", "main"))
        self.assertEqual("", git(self.workflow, "status", "--porcelain"))
