"""Regression tests for scratch card creation, clone policy, and retries."""
# Copyright (c) 2026

from argparse import Namespace
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from codex_session import WorkflowError


class ScratchCardTests(unittest.TestCase):
    def test_create_uses_scratch_without_a_project(self):
        import roles

        args = Namespace(title="Update docs", body="## Worker links\n\n- Issue: [Docs](https://github.com/example/project/issues/1)", key="update-docs",
                         profile="architect", priority=0, parent=[])
        task = {"id": "t_a1", "status": "ready", "workspace_kind": "scratch", "assignee": "developer"}
        with patch.object(roles, "kanban", return_value=json.dumps(task)) as call, \
                patch.object(roles, "show", return_value={"task": task, "parents": []}):
            self.assertEqual(roles.create(args), task)
        argv = call.call_args.args
        self.assertEqual(argv[argv.index("--workspace") + 1], "scratch")
        self.assertNotIn("--project", argv)
        self.assertNotIn("--triage", argv)
        self.assertEqual("developer", argv[argv.index("--assignee") + 1])

    def test_native_scratch_path_isolated_per_board(self):
        import codex_runner

        args = Namespace(card="t_a1", board="project")
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            scratch = home / "kanban" / "boards" / "project" / "workspaces" / args.card
            scratch.mkdir(parents=True)
            with patch.object(codex_runner, "hermes_home", return_value=home), patch.dict(os.environ, {}, clear=True):
                card = {"workspace_kind": "scratch", "workspace_path": str(scratch)}
                self.assertEqual(codex_runner.card_scratch_workspace(args, card), scratch)
                with self.assertRaisesRegex(WorkflowError, "scratch"):
                    codex_runner.card_scratch_workspace(args, {**card, "workspace_kind": "worktree"})
                with self.assertRaisesRegex(WorkflowError, "scratch"):
                    codex_runner.card_scratch_workspace(args, {**card, "workspace_path": str(home)})

    def test_launcher_reuses_the_card_scratch_and_reports_multiple_prs(self):
        import codex_runner

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            runtime = home / "kanban-workflow"
            runtime.mkdir()
            (runtime / codex_runner.CODEX_MODEL_FILE).write_text("gpt-test\n")
            scratch = home / "kanban" / "workspaces" / "t_a1"
            scratch.mkdir(parents=True)
            checkout = scratch / "repo"
            checkout.mkdir()
            (checkout / "unfinished.txt").write_text("preserve this")
            request = home / "task.md"
            request.write_text("Apply the same API change to both repositories.")
            card = {"title": "Shared API", "workspace_kind": "scratch", "workspace_path": str(scratch)}
            args = Namespace(card="t_a1", board="default", run_id=3, instruction_file=request)
            repositories = [
                {"url": "owner/first", "source_url": "owner/first", "base_branch": "main", "final_branch": "main"},
                {"url": "owner/second", "source_url": "owner/upstream", "base_branch": "dev", "final_branch": "dev"},
            ]
            links = [{"pr_url": "https://github.com/owner/first/pull/1"},
                     {"pr_url": "https://github.com/owner/second/pull/2"}]
            result = {"status": "ready", "metadata": {"pull_requests": links}}
            with patch.dict(os.environ, {"HERMES_DELEGATED_CHILD_CONTEXT": "1", "HERMES_KANBAN_HOME": str(home)}, clear=True), \
                    patch.object(codex_runner, "hermes_home", return_value=home), \
                    patch.object(codex_runner, "read_running_card", return_value=(card, [])), \
                    patch.object(codex_runner, "worker_sandbox_policy", return_value=None), \
                    patch.object(codex_runner, "project_manifest", return_value={"repositories": repositories}), \
                    patch("github_app.read_project_config", return_value=None), \
                    patch.object(codex_runner.signal, "signal"), \
                    patch.object(codex_runner, "run_codex", return_value=result) as run, \
                    redirect_stdout(io.StringIO()):
                codex_runner.cmd_run(args)
                codex_runner.cmd_run(args)
            run.assert_called_once()
            work = run.call_args.args[2]
            self.assertEqual(work["cwd"], str(scratch))
            self.assertEqual(work["project_pr_bases"], {"owner/first": ["main"], "owner/second": ["dev"]})
            self.assertIn("owner/upstream", run.call_args.args[3])
            self.assertEqual((checkout / "unfinished.txt").read_text(), "preserve this")
            saved = runtime / "cards" / "default" / "t_a1" / "runs" / "3" / "result.json"
            self.assertEqual(json.loads(saved.read_text())["metadata"]["pull_requests"], links)


if __name__ == "__main__":
    unittest.main()
