import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

WORKFLOW = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKFLOW.parent / "scripts"))
sys.path.insert(0, str(WORKFLOW))
import codex_runner
import github_app
import kanban
import profile_github
from codex_session import WorkflowError


class ActiveCardRunTest(unittest.TestCase):
    def setUp(self):
        self.args = SimpleNamespace(card="t_a1", board="project", run_id=42)
        self.show = {
            "task": {"id": self.args.card, "status": "running", "assignee": "builder", "workspace_path": "/workspace"},
            "runs": [{"id": self.args.run_id, "status": "running", "profile": "builder"}],
            "events": [{"kind": "claimed", "run_id": self.args.run_id, "payload": {"source_status": "ready"}}],
            "comments": [],
        }
        read_card = patch.object(kanban, "read_card_data", return_value=self.show)
        read_card.start()
        self.addCleanup(read_card.stop)

    def test_run_uses_the_board_assignment_and_active_run(self):
        with patch.dict(os.environ, {"HERMES_KANBAN_TASK": self.args.card,
                                    "HERMES_KANBAN_BOARD": self.args.board,
                                    "HERMES_KANBAN_RUN_ID": str(self.args.run_id)}):
            card, _ = kanban.read_running_card(self.args)
        self.assertEqual(card["current_run_id"], self.args.run_id)

    def test_active_run_from_review_lane_cannot_launch_codex(self):
        self.show["events"][0]["payload"]["source_status"] = "review"
        with self.assertRaisesRegex(WorkflowError, "active card run is a review"):
            kanban.read_running_card(self.args)

    def test_worker_cannot_launch_a_run_owned_by_another_card(self):
        with patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_a2",
                                    "HERMES_KANBAN_BOARD": self.args.board,
                                    "HERMES_KANBAN_RUN_ID": str(self.args.run_id)}):
            with self.assertRaisesRegex(WorkflowError, "does not match the dispatched board, card and run"):
                kanban.read_running_card(self.args)


class CodexModelSelectionTest(unittest.TestCase):
    def test_only_project_configured_authors_set_model_from_comments(self):
        comments = [{"author": "release-lead", "body": "model: approved-model"},
                    {"author": "default", "body": "model: unapproved-model"}]
        with tempfile.TemporaryDirectory() as area:
            repository = Path(area)
            (repository / "board.yaml").write_text("model_override_comment_authors: [release-lead]\n")
            with patch.object(codex_runner, "workprompt_repository", return_value=repository):
                self.assertEqual(codex_runner.codex_model({}, comments, "fallback"), "approved-model")
                self.assertEqual(codex_runner.codex_model({"body": "model: card-model"}, comments, "fallback"),
                                 "card-model")


class ReportedWorkspaceTest(unittest.TestCase):
    def test_app_identity_without_legacy_list_still_requires_managed_authentication(self):
        args = SimpleNamespace(card="t_a1", run_id=42)
        manifest = {"repositories": [{"url": "https://github.com/example/project.git", "base_branch": "main"}]}
        with patch.object(github_app, "read_project_config", return_value={"app_id": "123", "slug": "app"}):
            work = codex_runner.prepare_reported_workspace(args, Path("/workspace"), manifest, None)
        self.assertTrue(codex_runner.saved_app_work(None, work))
        self.assertNotIn("allowed_pr_repositories", work)
        self.assertEqual({"example/project": ["main"]}, work["project_pr_bases"])

    def test_saved_repo_list_preserves_app_auth_but_project_policy_controls_pr_targets(self):
        repository = "example/project"
        url = f"https://github.com/{repository}/pull/1"
        work = {"reported_prs": [], "allowed_pr_repositories": ["example/older"],
                "project_pr_bases": {repository: ["main"]}}
        pr = {"url": url, "headRefOid": "a" * 40, "baseRefName": "main",
              "state": "OPEN", "isDraft": True, "body": "## Verification\nTests passed"}
        self.assertTrue(codex_runner.saved_app_work(None, work))
        with patch.object(kanban, "read_pr", return_value=pr) as read:
            (link,) = kanban.reported_pr_links(None, work, [url], "Tests passed")
            self.assertEqual(url, link["pr_url"])
            with self.assertRaisesRegex(WorkflowError, "outside the project's approved PR repositories"):
                kanban.reported_pr_links(None, work, ["https://github.com/example/older/pull/1"], "Tests passed")
        read.assert_called_once_with(url, repository)


@patch("codex_runner.admit_startup", lambda: nullcontext(lambda: None))
class CompletedHandoffTest(unittest.TestCase):
    def run_completed(self, log_path, finish):
        client = MagicMock()
        client.completed = {"turn": {"status": "completed"}}
        client.start_turn.return_value = "turn"
        client.open_thread.return_value = "thread"
        lease = MagicMock()
        with ExitStack() as stack:
            for name, replacement in (
                ("save", MagicMock()),
                ("app_server", MagicMock(return_value=nullcontext((client, None)))),
                ("wait_for_handoff", MagicMock(return_value=False)),
                ("read_report", MagicMock(return_value={"status": "ready"})),
                ("finish", finish),
            ):
                stack.enter_context(patch.object(codex_runner, name, replacement))
            result = codex_runner.run_codex(
                log_path.parent, 1, {"cwd": str(log_path.parent)},
                "instruction", "model", log_path, lease,
            )
            client.open_thread.assert_called_once()
            self.assertEqual((log_path.parent, "model"), client.open_thread.call_args.args)
            self.assertIsNone(client.open_thread.call_args.kwargs["permissions"])
            self.assertIn("Sign every GitHub issue", client.open_thread.call_args.kwargs["developer_instructions"])
            self.assertTrue(client.start_turn.call_args.kwargs["signing_profile"])
            return result

    def test_recovered_network_denial_does_not_override_verified_handoff(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "app-server.log"
            log.write_text('Network access to "cafe.github.com" was blocked: '
                           'domain is not on the allowlist for the current sandbox mode.')
            finish = MagicMock(return_value={"status": "ready", "metadata": {"head_sha": "verified"}})
            result = self.run_completed(log, finish)
        self.assertEqual(result["status"], "ready")
        finish.assert_called_once()

    def test_recovered_denial_does_not_hide_failed_checkout_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "app-server.log"
            log.write_text('Network access to "cafe.github.com" was blocked: '
                           'domain is not on the allowlist for the current sandbox mode.')
            with self.assertRaisesRegex(WorkflowError, "Uncommitted files"):
                self.run_completed(log, MagicMock(side_effect=WorkflowError("Uncommitted files remain")))


@patch("codex_runner.admit_startup", lambda: nullcontext(lambda: None))
class SavedCodexAuthenticationTest(unittest.TestCase):
    def test_fresh_run_and_standalone_resume_use_the_app_for_read_only_gh(self):
        with tempfile.TemporaryDirectory() as area:
            root = Path(area)
            home, workspace, binaries = (root / name for name in (".hermes-local", "workspace", "bin"))
            workspace.mkdir()
            binaries.mkdir()
            probe_output = root / "resume-probe"
            config_output = root / "resume-config"
            gh = binaries / "gh"
            gh.write_text("""#!/bin/sh
set -eu
test "$1" = api && test "$2" = /installation/repositories || exit 2
test "$GH_TOKEN" = "$EXPECTED_PROBE_TOKEN"
test -z "${GITHUB_TOKEN:-}" && test -z "${GH_ENTERPRISE_TOKEN:-}" && test -z "${GH_REPO:-}" || exit 3
printf 'example/private-probe\\n'
""")
            transport = binaries / "git-remote-https"
            transport.write_text("""#!/bin/sh
set -eu
test "$2" = https://github.com/example/private-probe.git
basic=$(printf '%s' "x-access-token:$GH_TOKEN" | base64 -w0)
test "$(git config --get-urlmatch http.extraHeader "$2")" = "Authorization: Basic $basic"
read -r request
test "$request" = capabilities
printf '\\n'
read -r request
test "$request" = list
printf 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa HEAD\\n\\n'
""")
            codex = binaries / "codex"
            codex.write_text("""#!/bin/sh
set -eu
test "$1" = resume && test "$2" = --no-daemon || exit 2
test -z "${COPILOT_GITHUB_TOKEN+x}"
export EXPECTED_PROBE_TOKEN=fixture-resume-token
gh api /installation/repositories > "$PROBE_OUTPUT"
git ls-remote --exit-code https://github.com/example/private-probe.git HEAD >> "$PROBE_OUTPUT"
printf '%s\\n' "$GH_CONFIG_DIR" > "$CONFIG_OUTPUT"
""")
            gh.chmod(0o700)
            transport.chmod(0o700)
            codex.chmod(0o700)
            settings = {
                "HERMES_KANBAN_HOME": str(home), "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
                "PROBE_OUTPUT": str(probe_output), "CONFIG_OUTPUT": str(config_output),
                "GH_TOKEN": "fixture-personal", "GITHUB_TOKEN": "fixture-personal",
                "GH_ENTERPRISE_TOKEN": "fixture-personal", "GH_CONFIG_DIR": "/personal",
                "GH_REPO": "personal/elsewhere", "GIT_EXEC_PATH": str(binaries),
                "COPILOT_GITHUB_TOKEN": "synthetic-copilot-token",
            }
            args = SimpleNamespace(card="t_a1", board="project")
            client = MagicMock()
            client.open_thread.return_value = "thread"
            client.start_turn.return_value = "turn"
            client.completed = {"turn": {"status": "completed"}}
            config = None

            @contextmanager
            def app_server(cwd, env, log, **_):
                nonlocal config
                self.assertNotIn("COPILOT_GITHUB_TOKEN", env)
                config = Path(env["GH_CONFIG_DIR"])
                probe = subprocess.check_output(
                    ["gh", "api", "/installation/repositories"], text=True,
                    env={**env, "EXPECTED_PROBE_TOKEN": "fixture-fresh-token"},
                )
                self.assertEqual("example/private-probe", probe.strip())
                git_probe = subprocess.check_output(
                    ["git", "ls-remote", "--exit-code", "https://github.com/example/private-probe.git", "HEAD"],
                    text=True, env=env,
                )
                self.assertEqual(f"{'a' * 40}\tHEAD", git_probe.strip())
                yield client, root / "stopped.sock"

            with patch.dict(os.environ, settings), patch.object(github_app, "configured", return_value=True), \
                    patch.object(profile_github, "app_config", return_value={}), \
                    patch.object(github_app, "deployment_tokens", side_effect=[
                        ("fixture-fresh-token", {}), ("fixture-resume-token", {}),
                    ]) as mint, \
                    patch.object(codex_runner, "worker_sandbox_policy", return_value=None), \
                    patch.object(codex_runner, "app_server", side_effect=app_server), \
                    patch.object(codex_runner, "wait_for_handoff", return_value=False), \
                    patch.object(codex_runner, "read_report", return_value={"status": "ready"}), \
                    patch.object(codex_runner, "finish", return_value={"status": "ready"}):
                directory = kanban.card_dir(args)
                with kanban.lock(directory / "run.lock") as lease:
                    codex_runner.run_codex(directory, 1, {"cwd": str(workspace), "target": "example/private-probe",
                                                          "repository": None, "initial_pr": None, "base_branch": "main",
                                                          "push_branch": "feature", "push_repository": None}, "Test", "model",
                                           directory / "app-server.log", lease)
                self.assertTrue(kanban.saved_thread(directory)["github_app_required"])
                self.assertFalse(config.exists())
                self.assertEqual(0, codex_runner.cmd_connect(args))
                self.assertEqual(2, mint.call_count)
            self.assertEqual(f"example/private-probe\n{'a' * 40}\tHEAD", probe_output.read_text().strip())
            resume_config = Path(config_output.read_text().strip())
            self.assertNotEqual(config, resume_config)
            self.assertFalse(resume_config.exists())

    def test_saved_app_thread_blocks_when_its_configuration_is_missing(self):
        cases = [({"github_app_required": True}, {}), ({}, {"use_github_app": True}),
                 ({}, {"host_publication": True, "components": [{"mode": "pr"}]})]
        for thread, work in cases:
            with self.subTest(thread=thread, work=work), tempfile.TemporaryDirectory() as area, \
                    redirect_stdout(StringIO()) as output:
                home = Path(area) / ".hermes-local"
                args = SimpleNamespace(card="t_a1", board="project")
                with patch.dict(os.environ, {"HERMES_KANBAN_HOME": str(home), "GH_TOKEN": "fixture-personal"}), \
                        patch.object(sys, "argv", ["codex_runner.py", "connect", args.card, "--board", args.board]), \
                        patch.object(codex_runner.subprocess, "run") as client:
                    directory = kanban.card_dir(args)
                    kanban.save(directory / "thread.json", {"thread_id": "thread", "cwd": area, **thread})
                    kanban.save(directory / "work.json", work)
                    self.assertEqual(1, codex_runner.main())
                    client.assert_not_called()
                result = json.loads(output.getvalue())
                self.assertEqual("blocked", result["status"])
                self.assertIn("requires configuration", result["reason"])


if __name__ == "__main__":
    unittest.main()
