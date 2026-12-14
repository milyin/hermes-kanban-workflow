"""Exercise project worker settings at the native app-server boundary."""
# Copyright (c) 2026

from contextlib import nullcontext
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import codex_runner
import workprompts
from codex_session import WorkflowError, server_command
from worker_sandbox import DEFAULT_POLICY, launch_configuration, toml_table, validate_policy


@patch("codex_runner.admit_startup", lambda: nullcontext(lambda: None))
class WorkerSandboxTest(unittest.TestCase):
    def test_dot_git_write_rule_applies_only_to_writable_workspace_root(self):
        with TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            workspace = home / "card"
            _, overrides = launch_configuration(DEFAULT_POLICY, home, workspace)
            self.assertIn(f'"{workspace / ".git"}" = "write"', "\n".join(overrides))

            for policy, inspect_only in (({**DEFAULT_POLICY, "filesystem": "read-only"}, False),
                                         (DEFAULT_POLICY, True)):
                with self.subTest(filesystem=policy["filesystem"], inspect_only=inspect_only):
                    _, overrides = launch_configuration(policy, home, workspace, inspect_only=inspect_only)
                    self.assertNotIn(str(workspace / ".git"), "\n".join(overrides))

    def test_loopback_defaults_to_allowed_but_honors_explicit_false(self):
        with TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            network = {"enabled": True, "domains": {"github.com": "allow"}}
            for setting, rendered in (({}, "true"), ({"allow_local_binding": False}, "false")):
                with self.subTest(setting=setting):
                    policy = {**DEFAULT_POLICY, "network": {**network, **setting}}
                    _, options = launch_configuration(policy, home, home / "card")
                    self.assertIn(f'"allow_local_binding" = {rendered}', "\n".join(options))
                    self.assertIn("features.network_proxy=true", options)

    def test_domain_and_mode_changes_render_only_validated_permissions(self):
        with TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            workspace = home / "card"
            policy = {**DEFAULT_POLICY, "filesystem": "read-only", "network": {
                "enabled": True, "allow_local_binding": True,
                "domains": {"Github.com": "allow", "*.blocked.example": "deny"},
            }}
            baseline, _ = launch_configuration(DEFAULT_POLICY, home, workspace)
            profile, overrides = launch_configuration(policy, home, workspace)
            text = "\n".join(overrides)
            self.assertNotEqual(baseline, profile)
            self.assertIn('"extends" = ":read-only"', text)
            self.assertIn('"github.com" = "allow"', text)
            self.assertIn('"*.blocked.example" = "deny"', text)
            self.assertIn('"mode" = "full"', text)
            self.assertIn('"allow_upstream_proxy" = false', text)
            self.assertIn(f'"{home / "kanban-workflow"}" = "deny"', text)
            self.assertIn('"trust_level" = "untrusted"', text)
            self.assertIn("features.network_proxy=true", overrides)
            self.assertIn("-c", server_command(Path("/private/app.sock"), "inherit", overrides))

    def test_proxy_keeps_all_host_rules_when_resuming_a_saved_profile(self):
        with TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            project = home / "project"
            domains = {"github.com": "allow", "api.github.com": "allow", "index.crates.io": "allow",
                       "plugins.gradle.org": "allow", "custom.example.com": "allow", "example.com": "deny"}
            network = {"enabled": True, "allow_local_binding": False, "domains": domains}
            policy = {**DEFAULT_POLICY, "network": network}
            old_profile = "hermes_kanban_" + "0" * 20
            profile, overrides = launch_configuration(policy, home, project, previous_profile=old_profile)
            self.assertIn("features.network_proxy=true", overrides)
            settings = next(value.partition("=")[2] for value in overrides if value.startswith(f"permissions.{profile}="))
            expected_network = {**network, "domains": dict(sorted(domains.items())),
                                "mode": "full", "allow_upstream_proxy": False,
                                "dangerously_allow_all_unix_sockets": True}
            self.assertIn(f'"network" = {toml_table(expected_network)}', settings)
            self.assertIn(f"permissions.{old_profile}={settings}", overrides)
            for purpose in ({"inspect_only": True}, {"evidence_paths": [project / "pinned"]}):
                _, restricted = launch_configuration(policy, home, project, **purpose)
                self.assertIn('"enabled" = false', "\n".join(restricted))
                self.assertIn("features.network_proxy=false", restricted)
                self.assertNotIn('"dangerously_allow_all_unix_sockets"', "\n".join(restricted))

    def test_network_disabled_does_not_grant_unix_sockets(self):
        with TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            _, overrides = launch_configuration(DEFAULT_POLICY, home, home / "card")
            self.assertNotIn('"dangerously_allow_all_unix_sockets"', "\n".join(overrides))

    def test_rejects_executable_fields_and_non_hosts(self):
        for policy in ({**DEFAULT_POLICY, "hooks": {}},
                       {**DEFAULT_POLICY, "filesystem": "danger-full-access"},
                       {**DEFAULT_POLICY, "network": {**DEFAULT_POLICY["network"], "direct": "true"}},
                       {**DEFAULT_POLICY, "network": {**DEFAULT_POLICY["network"], "proxy_url": "http://host"}},
                       {**DEFAULT_POLICY, "network": {**DEFAULT_POLICY["network"], "domains": {
                           "https://example.com/path": "allow"}}},
                       {**DEFAULT_POLICY, "network": {**DEFAULT_POLICY["network"], "enabled": True}}):
            with self.subTest(policy=policy):
                with self.assertRaises(ValueError):
                    validate_policy(policy)

    def test_rejects_the_removed_network_mode_setting(self):
        network = {"enabled": False, "allow_local_binding": False, "domains": {}}
        for mode in ("limited", "full", "direct"):
            policy = {**DEFAULT_POLICY, "network": {**network, "mode": mode}}
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, r"network\.mode is unsupported"):
                validate_policy(policy)

    def test_worker_rereads_settings_without_a_commit_and_defaults_when_absent(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            home = root / ".hermes-local"
            with patch.object(codex_runner, "hermes_home", return_value=home):
                self.assertIsNone(codex_runner.worker_sandbox_policy())
                checkout = workprompts.initialize(root / ".hermes-kanban-project-workflow")
                workprompts.register(home, checkout)
                self.assertEqual(DEFAULT_POLICY, codex_runner.worker_sandbox_policy())

                path = checkout / "codex-sandbox.yaml"
                custom = {**DEFAULT_POLICY, "filesystem": "read-only"}
                path.write_text(json.dumps(custom))
                self.assertEqual(custom, codex_runner.worker_sandbox_policy())
                path.write_text(json.dumps({**custom, "filesystem": "unsupported"}))
                with self.assertRaisesRegex(ValueError, "codex-sandbox.yaml"):
                    codex_runner.worker_sandbox_policy()
                path.unlink()
                self.assertEqual(DEFAULT_POLICY, codex_runner.worker_sandbox_policy())

    def test_unbound_runtime_with_app_key_uses_explicit_safe_default(self):
        with TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            key = home / "kanban-workflow/credentials/github-app.pem"
            key.parent.mkdir(parents=True)
            key.write_bytes(b"non-secret fixture")
            with patch.object(codex_runner, "hermes_home", return_value=home):
                self.assertEqual(DEFAULT_POLICY, codex_runner.worker_sandbox_policy())

    def test_worker_refuses_different_effective_profile_before_starting_a_turn(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"GH_TOKEN": "fixture"}):
            home = Path(folder).resolve()
            workspace = home / "card"
            expected, overrides = launch_configuration(DEFAULT_POLICY, home, workspace)
            lease = Mock()
            client = Mock(permission_profile="previous-profile")
            with patch.object(codex_runner, "hermes_home", return_value=home), \
                    patch.object(codex_runner, "app_server", return_value=nullcontext((client, None))) as server:
                with self.assertRaisesRegex(WorkflowError, "configured sandbox profile"):
                    codex_runner.run_codex(home, 1, {"cwd": str(workspace)}, "instruction", "model", home / "log", lease,
                                    sandbox=DEFAULT_POLICY)
                self.assertEqual(overrides, server.call_args.kwargs["config_overrides"])
                self.assertNotIn("GH_TOKEN", server.call_args.args[1])
                self.assertNotEqual(expected, client.permission_profile)
                client.start_turn.assert_not_called()

    def test_direct_project_mode_enables_networking_without_requiring_an_allowlist(self):
        with TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            network = {"enabled": True, "allow_local_binding": False, "domains": {}}
            policy = {**DEFAULT_POLICY, "network": {**network, "direct": True}}
            _, overrides = launch_configuration(policy, home, home, evidence_paths=[home / "pinned"])
            config = "\n".join(overrides)
            self.assertIn('"network" = {"enabled" = true}', config)
            self.assertIn(f'"{home / "config.yaml"}" = "deny"', config)
            self.assertIn("features.network_proxy=false", overrides)
            _, inspect = launch_configuration(policy, home, home, inspect_only=True)
            self.assertIn('"network" = {"enabled" = false}', "\n".join(inspect))
            self.assertIsNone(codex_runner.allowlist_block(
                home / "log", "Could not resolve host: github.com", sandbox=policy))

    def test_native_pending_domain_reports_the_live_policy_path(self):
        denied = '{"status":"blocked","host":"example.org","reason":"not_allowed","decision":"deny"}'
        with TemporaryDirectory() as folder:
            repo = Path(folder).resolve()
            with patch.object(codex_runner, "workprompt_repository", return_value=repo):
                block = codex_runner.allowlist_block(repo / "app.log", denied, sandbox=DEFAULT_POLICY)
            self.assertEqual(["example.org"], block["allowlist_hosts"])
            self.assertIn(str(repo / "codex-sandbox.yaml"), block["reason"])
            self.assertIn("commit the change", block["reason"])

    def test_completed_blocked_worker_report_explains_network_allowlist_and_keeps_other_failures(self):
        for error in (
                "Git could not resolve host: github.com and gh could not connect to `api.github.com`.",
                "The managed shell could not reach GitHub."):
            with self.subTest(error=error), TemporaryDirectory() as folder:
                home = Path(folder).resolve()
                _, overrides = launch_configuration(DEFAULT_POLICY, home, home)
                profile = json.loads(overrides[0].partition("=")[2])
                report = {"status": "blocked", "summary": error + " Git could not create index.lock.",
                          "verification": "", "pr_url": None, "verification_checkout": None,
                          "pull_requests": [], "artifacts": []}
                client = Mock(permission_profile=profile, completed={"turn": {"status": "completed"}},
                              messages={"turn": json.dumps(report)})
                client.open_thread.return_value = "thread"
                client.start_turn.return_value = "turn"
                with patch.object(codex_runner, "app_server", return_value=nullcontext((client, None))), \
                        patch.object(codex_runner, "hermes_home", return_value=home), \
                        patch.object(codex_runner, "workprompt_repository", return_value=home), \
                        patch.object(codex_runner, "wait_for_handoff", return_value=False):
                    block = codex_runner.run_codex(home, 1, {"cwd": str(home)}, "instruction", "model",
                                                   home / "log", Mock(), sandbox=DEFAULT_POLICY)
                self.assertEqual("blocked", block["status"])
                self.assertEqual(["api.github.com", "github.com"], block["allowlist_hosts"])
                for detail in ("codex-sandbox.yaml", "allowlist", "network.enabled to true",
                               "network.domains", report["summary"]):
                    self.assertIn(detail, block["reason"])

    def test_blocked_worker_report_preserves_the_original_http_error(self):
        for error in ('POST /graphql: Method not allowed in limited mode (403)',
                      'POST /graphql: {"reason":"method_not_allowed"}\nHTTP 403',
                      'git push: RPC failed; HTTP 403'):
            with self.subTest(error=error), TemporaryDirectory() as folder:
                home = Path(folder).resolve()
                report = {"status": "blocked", "summary": error, "verification": "",
                          "pr_url": None, "artifacts": []}
                client = Mock(completed={"turn": {"status": "completed"}}, messages={"turn": json.dumps(report)})
                client.open_thread.return_value = "thread"
                client.start_turn.return_value = "turn"
                with patch.object(codex_runner, "app_server", return_value=nullcontext((client, None))), \
                        patch.object(codex_runner, "hermes_home", return_value=home), \
                        patch.object(codex_runner, "wait_for_handoff", return_value=False):
                    with self.assertRaises(WorkflowError) as failure:
                        codex_runner.run_codex(home, 1, {"cwd": str(home)}, "instruction", "model", home / "log", Mock())
                self.assertEqual(error, str(failure.exception))

    def test_an_outage_on_an_allowed_host_does_not_suggest_an_allowlist_change(self):
        policy = {**DEFAULT_POLICY, "network": {**DEFAULT_POLICY["network"],
                  "enabled": True, "domains": {"github.com": "allow"}}}
        self.assertIsNone(codex_runner.allowlist_block(
            Path("/unused"), "Could not resolve host: github.com", sandbox=policy))
