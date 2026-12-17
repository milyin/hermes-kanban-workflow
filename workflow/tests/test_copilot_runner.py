from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import copilot_runner
import worker
from codex_session import WorkflowError
from host_admission import HostResourcePressure, admit_startup
from worker_sandbox import DEFAULT_POLICY
from worker_contract import WorkerBudget, WorkerDeadline
from workprompts import WORKPROMPTS_ROOT_FILE


@unittest.skipUnless(sys.platform == "linux", "the managed Copilot adapter targets Linux")
@patch("copilot_runner.admit_startup", lambda **_: nullcontext(lambda: None))
class CopilotDispatchTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "runtime"
        self.checkout = self.root / "settings"
        self.workspace = self.root / "card"
        self.run_dir = self.root / "run"
        self.bin = self.root / "bin"
        (self.home / "kanban-workflow").mkdir(mode=0o700, parents=True)
        self.enterContext(patch("kanban.hermes_home", return_value=self.home))
        for path in (self.checkout / "developer", self.workspace, self.run_dir, self.bin):
            path.mkdir(parents=True)
        (self.home / WORKPROMPTS_ROOT_FILE).write_text(f"{self.checkout}\n")
        (self.home / "kanban-workflow/default-codex-model").write_text("fixture-default\n")
        self.env = {"PATH": str(self.bin), "COPILOT_GITHUB_TOKEN": "synthetic-token"}
        self.policy = self.root / "managed-settings.json"
        self.policy_root = self.root / "policies"
        self.policy.write_text(json.dumps({"sandbox": {
            "enabled": True, "failIfUnavailable": True, "allowBypass": False,
        }}))
        self.policy.chmod(0o644)
        self.enterContext(patch.object(copilot_runner, "MANAGED_SETTINGS", self.policy))
        lstat = Path.lstat

        def admin_policy_metadata(path):
            entry = lstat(path)
            if path in self.root.parents:
                # External ancestors such as /tmp stand in for protected system directories.
                return SimpleNamespace(st_uid=0, st_mode=entry.st_mode & ~0o022)
            if path in (self.root, self.policy) or path.is_relative_to(self.policy_root):
                return SimpleNamespace(st_uid=0, st_mode=entry.st_mode)
            return entry

        self.enterContext(patch.object(Path, "lstat", admin_policy_metadata))
        self.executable("bwrap", "#!/bin/sh\nexit 0\n")
        self.executable("copilot", f"""#!{sys.executable}
import json
import os
from pathlib import Path
import sys

assert sys.stdin.read() == ""
if "--version" in sys.argv:
    assert "COPILOT_GITHUB_TOKEN" not in os.environ
    print("GitHub Copilot CLI 1.0.124.")
    raise SystemExit(0)
assert sys.argv[sys.argv.index("--model") + 1] == "fixture-copilot"
assert "--sandbox" in sys.argv
assert "--available-tools=bash" in sys.argv
assert "--secret-env-vars=COPILOT_GITHUB_TOKEN" in sys.argv
assert os.environ["COPILOT_GITHUB_TOKEN"] == "synthetic-token"
assert "GITHUB_TOKEN" not in os.environ and "COPILOT_ALLOW_ALL" not in os.environ
device = json.loads(Path({str(self.policy)!r}).read_text())["sandbox"]
assert device == {{"enabled": True, "failIfUnavailable": True, "allowBypass": False}}
assert Path.cwd() != Path({str(self.workspace)!r})
settings = json.loads((Path(os.environ["COPILOT_HOME"]) / "settings.json").read_text())
sandbox = settings["sandbox"]
assert sandbox["allowBypass"] is False
assert sandbox["userPolicy"]["filesystem"]["readwritePaths"] == [{str(self.workspace)!r}]
assert {str(self.home / 'kanban-workflow')!r} in sandbox["userPolicy"]["filesystem"]["deniedPaths"]
assert sandbox["userPolicy"]["network"]["allowOutbound"] is False
prompt = sys.argv[sys.argv.index("--prompt") + 1]
assert "Synthetic preset" in prompt and "https://github.com/example/project/issues/1" in prompt
print(json.dumps({{"status": "blocked", "links": None, "reason": "Synthetic response"}}))
""")

    def executable(self, name, content):
        path = self.bin / name
        path.write_text(content)
        path.chmod(0o700)

    def test_retained_history_redacts_credentials_from_nested_event_values(self):
        session_id = "3b18d03b-2291-42b7-89dc-009519cd0878"
        config = self.run_dir / "copilot"
        events = copilot_runner.session_events(config, session_id)
        events.parent.mkdir(parents=True)
        other_token = "ghp_" + "Z9" * 18
        original = [
            {"type": "session.start", "data": {"sessionId": session_id}},
            {"type": "user.message", "data": {"content": f'Remember "café"\n{other_token}'}},
            {"type": "user.message", "data": {
                "content": 'fixture --token opaque-cli-value --api-key "synthetic key value" --token-count 7',
            }},
            {"type": "tool.execution_complete", "data": {"result": {
                "auth": {"access_token": "opaque-nested-value", "clientSecret": "opaque-camel-case-value",
                         "token_count": 7, "name": "synthetic account"},
                "parts": ["Authorization: Bearer synthetic-opaque-value",
                          "https://example.test/t?access_token=synthetic-query-value&line=2",
                          'password="synthetic multiword value"', self.env["COPILOT_GITHUB_TOKEN"], 7, None],
            }}},
        ]
        events.write_text("".join(json.dumps(event) + "\n" for event in original), encoding="utf-8")
        history = self.run_dir / "history.jsonl"

        copilot_runner.retain_history(config, session_id, history, self.env)
        retained = copilot_runner.read_history(history, session_id)

        self.assertEqual(original[0], retained[0])
        self.assertEqual('Remember "café"\n[redacted]', retained[1]["data"]["content"])
        self.assertEqual('fixture --token [redacted] --api-key "[redacted]" --token-count 7',
                         retained[2]["data"]["content"])
        result = retained[3]["data"]["result"]
        self.assertEqual({"access_token": "[redacted]", "clientSecret": "[redacted]",
                          "token_count": 7, "name": "synthetic account"}, result["auth"])
        self.assertEqual(["Authorization: Bearer [redacted]", "https://example.test/t?access_token=[redacted]&line=2",
                          'password="[redacted]"', "[redacted]", 7, None],
                         result["parts"])

    def test_resume_rebuilds_managed_settings_and_retains_only_redacted_events(self):
        _, root = self.bind_policies()
        self.policy.unlink()
        session_id = "3b18d03b-2291-42b7-89dc-009519cd0878"
        history = self.run_dir / "history.jsonl"
        events = [
            {"type": "session.start", "data": {"sessionId": session_id}},
            {"type": "user.message", "data": {"content": "Synthetic dispatch"}},
        ]
        history.write_text("".join(json.dumps(event) + "\n" for event in events))
        self.executable("copilot", f"""#!{sys.executable}
import json
import os
from pathlib import Path
import sys

if "--version" in sys.argv:
    print("GitHub Copilot CLI 1.0.124.")
    raise SystemExit(0)
assert "--resume={session_id}" in sys.argv
assert "--prompt" not in sys.argv and "--allow-all" not in sys.argv
assert "--sync-session=off" in sys.argv and "--sandbox" in sys.argv
config = Path(os.environ["COPILOT_HOME"])
assert json.loads((config / "config.json").read_text())["remoteExport"] is False
sandbox = json.loads((config / "settings.json").read_text())["sandbox"]
assert sandbox["allowBypass"] is False
assert sandbox["userPolicy"]["filesystem"]["readwritePaths"] == [{str(self.workspace)!r}]
assert not sandbox["userPolicy"]["network"]["allowOutbound"]
events = config / "session-state/{session_id}/events.jsonl"
assert "Synthetic dispatch" in events.read_text()
with events.open("a") as log:
    log.write(json.dumps({{"type": "assistant.message", "data": {{
        "content": os.environ["COPILOT_GITHUB_TOKEN"] + " " + os.environ["GH_TOKEN"]
    }}}}) + chr(10))
(config / "credentials.json").write_text(os.environ["COPILOT_GITHUB_TOKEN"])
""")
        environment = {**self.env, "GH_TOKEN": "synthetic-publication-token"}
        joins = []
        with (self.run_dir / "lease").open("w") as lease, \
                patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(sys.stdout, "isatty", return_value=True), \
                patch.object(copilot_runner, "admit_startup", admit_startup), \
                patch("host_admission.startup_lock_path", return_value=self.root / "startup.lock"), \
                patch("host_admission.memory_metrics", return_value=(0, 100)) as pressure, \
                patch.object(copilot_runner, "sandbox_policy_command", side_effect=lambda command, *_: command) as mount:
            result = copilot_runner.resume_copilot(
                self.workspace, "model", self.run_dir, lease, policy=DEFAULT_POLICY, private_paths=(),
                environment=environment, token=self.env["COPILOT_GITHUB_TOKEN"], host_mode=False,
                effort=None, session_id=session_id, history=history, on_join=lambda: joins.append(True), force=True,
            )
        pressure.assert_not_called()
        self.assertTrue((self.root / "startup.json").is_file())
        mount.assert_called_once()
        self.assertEqual(root / "sandbox", mount.call_args.args[2])
        self.assertEqual(0, result)
        self.assertEqual([True], joins)
        self.assertIn("[redacted] [redacted]", history.read_text())
        self.assertEqual({"lease", "history.jsonl"}, {path.name for path in self.run_dir.iterdir()})

    def test_deferred_correction_preserves_the_session_and_then_creates_takeover_history(self):
        history = self.run_dir / "history.jsonl"
        checkpoints = []
        self.executable("copilot", f"""#!{sys.executable}
import json
import os
from pathlib import Path
import sys

if "--version" in sys.argv:
    print("GitHub Copilot CLI 1.0.124.")
    raise SystemExit(0)
config = Path(os.environ["COPILOT_HOME"])
resume = next((arg.split("=", 1)[1] for arg in sys.argv if arg.startswith("--resume=")), None)
if resume:
    assert "--deny-tool=shell" in sys.argv
    assert "GH_TOKEN" not in os.environ
    events = config / "session-state" / resume / "events.jsonl"
    assert "[redacted] [redacted]" in events.read_text()
    print(json.dumps({{"status": "blocked", "links": None, "reason": "Corrected synthetic result"}}))
else:
    session = next(arg.split("=", 1)[1] for arg in sys.argv if arg.startswith("--session-id="))
    events = config / "session-state" / session / "events.jsonl"
    events.parent.mkdir(parents=True)
    records = [
        {{"type": "session.start", "data": {{"sessionId": session}}}},
        {{"type": "user.message", "data": {{"content": "Synthetic dispatch"}}}},
        {{"type": "assistant.message", "data": {{"content": os.environ["COPILOT_GITHUB_TOKEN"] + " " + os.environ["GH_TOKEN"]}}}},
    ]
    events.write_text("".join(json.dumps(record) + chr(10) for record in records))
    print("Malformed synthetic result")
""")
        environment = {**self.env, "GH_TOKEN": "synthetic-publication-token"}
        with (self.run_dir / "lease").open("w") as lease:
            options = dict(policy=DEFAULT_POLICY, private_paths=(), environment=environment,
                           token=self.env["COPILOT_GITHUB_TOKEN"], role="developer", history=history,
                           save_correction=checkpoints.append)
            pressure = HostResourcePressure({"metric": "fixture"}, {})
            with patch.object(copilot_runner, "admit_startup",
                              side_effect=[nullcontext(), pressure]), self.assertRaises(HostResourcePressure):
                copilot_runner.run_copilot(self.workspace, "synthetic", "model", self.run_dir, lease, **options)
            self.assertFalse(history.exists())
            self.assertEqual(1, len(checkpoints))
            (checkpoint,) = checkpoints
            private = copilot_runner.copilot_session_path(copilot_runner.UUID(checkpoint["session_id"]), False,
                                                           self.run_dir)
            self.assertTrue(private.is_dir())
            result, _ = copilot_runner.run_copilot(self.workspace, "synthetic", "model", self.run_dir, lease,
                                                   continuation=checkpoint, **options)
        self.assertEqual("Corrected synthetic result", result["reason"])
        self.assertIn("[redacted] [redacted]", history.read_text())
        self.assertFalse(private.exists())

    def bind_policies(self):
        root = self.policy_root
        root.mkdir(mode=0o755)
        for mode, contents in (
                ("host", '{"sandbox":{"enabled":false}}'),
                ("sandbox", self.policy.read_text())):
            directory = root / mode
            directory.mkdir(mode=0o755)
            settings = directory / self.policy.name
            settings.write_text(contents)
            settings.chmod(0o644)
        binding = self.home / "kanban-workflow" / "copilot-policy-root"
        binding.write_text(f"{root}\n")
        binding.chmod(0o600)
        return binding, root

    def test_native_launch_uses_selected_policy_when_device_policy_is_absent(self):
        _, root = self.bind_policies()
        self.policy.unlink()
        selected = root / "sandbox"
        self.executable("copilot", """#!/bin/sh
if [ "$2" = "--version" ]; then
    echo 'GitHub Copilot CLI 1.0.125.'
    exit 0
fi
for arg in "$@"; do
    case "$arg" in
        --resume=*)
            echo '{"status":"ready","links":null,"reason":null}'
            exit 0
            ;;
    esac
done
echo 'synthetic malformed response'
""")
        sandbox_command = copilot_runner.sandbox_policy_command

        def launch(command, env, directory):
            self.assertEqual(selected, directory)
            self.assertIn("--sandbox", command)
            with patch.object(copilot_runner.os, "getuid", return_value=1000):
                wrapped = sandbox_command(command, env, directory)
            self.assertIn("private", wrapped)
            self.assertIn('--reuid "$SUDO_UID"', wrapped[10])
            self.assertIn("--no-new-privs", wrapped[10])
            self.assertEqual([str(selected), str(self.policy.parent)], wrapped[12:14])
            return command

        with patch.object(copilot_runner, "sandbox_policy_command", side_effect=launch) as wrapper:
            self.assertEqual("ready", self.run_copilot()[0]["status"])
            self.assertEqual(2, wrapper.call_count)
            correction, _, _ = wrapper.call_args.args
            self.assertIn("--deny-tool=shell", correction)
            settings = selected / self.policy.name
            settings.write_text('{"sandbox":{"enabled":false,"failIfUnavailable":true,"allowBypass":false}}')
            wrapper.reset_mock()
            with self.assertRaisesRegex(WorkflowError, "requires an administrator policy"):
                self.run_copilot()
            wrapper.assert_not_called()
            settings.write_text('{"sandbox":{"enabled":true,"failIfUnavailable":true,"allowBypass":false}}')
            self.executable("bwrap", "#!/bin/sh\necho 'fixture kernel refused namespaces' >&2\nexit 1\n")
            with self.assertRaisesRegex(WorkflowError, "isolation is unavailable: fixture kernel refused namespaces"):
                self.run_copilot()
            wrapper.assert_not_called()

    def test_bound_host_policy_keeps_private_paths_in_the_launch(self):
        _, root = self.bind_policies()
        selected = copilot_runner.project_policy_directory(host_mode=True)
        self.assertEqual(root / "host", selected)
        self.policy.unlink()
        with patch.object(copilot_runner.os, "getuid", return_value=1000):
            wrapped = copilot_runner.host_copilot_command(
                ["/bin/true"], self.env, (self.home, self.home / "kanban-workflow"),
                policy_directory=selected)
        self.assertIn("private", wrapped)
        self.assertEqual([str(selected), str(self.policy.parent), str(self.home), "--", "/bin/true"], wrapped[-5:])

    def test_host_preflight_requires_the_target_deployments_binding(self):
        binding, root = self.bind_policies()
        second_home = self.root / "other-runtime"
        second_binding = second_home / copilot_runner.POLICY_BINDING
        second_binding.parent.mkdir(parents=True)
        binding.rename(second_binding)
        original_policy = self.policy.read_bytes()
        original_other_binding = second_binding.read_bytes()
        options = {
            "policy": DEFAULT_POLICY, "private_paths": (self.home,), "host_mode": True, "require_policy_binding": True,
            "environment": {**self.env, "HERMES_KANBAN_HOME": str(self.home)}, "token": "synthetic-token",
        }
        with patch("kanban.hermes_home", return_value=second_home), self.assertRaisesRegex(
                WorkflowError, "Configure the deployment Copilot policy binding"):
            copilot_runner.preflight_copilot("auto", **options)

        host_command = copilot_runner.host_copilot_command

        def complete_turn(command, env, private_paths, *, policy_directory):
            self.assertEqual(root / "host", policy_directory)
            self.assertEqual((self.home,), private_paths)
            self.assertIn("--secret-env-vars=COPILOT_GITHUB_TOKEN", command)
            self.assertNotIn("--sandbox", command)
            self.assertEqual("synthetic-token", env["COPILOT_GITHUB_TOKEN"])
            with patch.object(copilot_runner.os, "getuid", return_value=1000):
                wrapped = host_command(command, env, private_paths, policy_directory=policy_directory)
            self.assertIn("private", wrapped)
            self.assertIn(str(self.home), wrapped)
            return command

        self.executable("copilot", f"""#!{sys.executable}
import json
from pathlib import Path
import re
import sys

if "--version" in sys.argv:
    print("GitHub Copilot CLI 1.0.124.")
    raise SystemExit(0)
prompt = sys.argv[sys.argv.index("--prompt") + 1]
workspace = Path(re.search(r"Use (.+) as the shell working directory", prompt)[1])
assert not workspace.is_relative_to(Path({str(self.home)!r}))
challenge = (workspace / "challenge").read_text()
print(json.dumps({{"type": "assistant.message", "data": {{"content": json.dumps({{"challenge": challenge}})}}}}))
""")

        binding.write_text(f"{root}\n")
        for global_present in (True, False):
            with self.subTest(global_present=global_present):
                if not global_present:
                    self.policy.unlink()
                with patch.object(copilot_runner, "host_copilot_command", side_effect=complete_turn) as launch:
                    with (patch("kanban.hermes_home", return_value=second_home),
                          patch.object(tempfile, "tempdir", str(self.home))):
                        copilot_runner.preflight_copilot("auto", **options)
                    launch.assert_called_once()
                self.assertEqual(f"{root}\n", binding.read_text())
                self.assertEqual(original_other_binding, second_binding.read_bytes())
                if global_present:
                    self.assertEqual(original_policy, self.policy.read_bytes())
                else:
                    self.assertFalse(self.policy.exists())

    def test_writable_binding_fails_closed(self):
        binding, _ = self.bind_policies()
        binding.chmod(0o620)
        with self.assertRaisesRegex(WorkflowError, "protected regular file"):
            copilot_runner.project_policy_directory(host_mode=False)

    def test_malformed_binding_fails_closed(self):
        binding, _ = self.bind_policies()
        binding.write_text("relative-policy-root\n")
        with self.assertRaisesRegex(WorkflowError, "Copilot policy root must be a canonical absolute path"):
            copilot_runner.project_policy_directory(host_mode=False)

    def test_selected_policy_directory_with_extra_file_fails_closed(self):
        _, root = self.bind_policies()
        (root / "sandbox" / "extra.json").touch(mode=0o600)
        with self.assertRaisesRegex(WorkflowError, "Expected only managed-settings.json"):
            copilot_runner.project_policy_directory(host_mode=False)

    def test_writable_selected_policy_directory_fails_closed(self):
        _, root = self.bind_policies()
        (root / "sandbox").chmod(0o775)
        with self.assertRaisesRegex(
                WorkflowError, "Expected a root-owned policy path protected from group and other writes"):
            copilot_runner.project_policy_directory(host_mode=False)

    def test_symlink_binding_fails_closed(self):
        binding, _ = self.bind_policies()
        target = binding.rename(binding.with_name("selector-target"))
        binding.symlink_to(target)
        with self.assertRaisesRegex(WorkflowError, "Invalid deployment Copilot policy binding"):
            copilot_runner.project_policy_directory(host_mode=False)

    def test_project_preset_model_reaches_copilot_process(self):
        args = SimpleNamespace(worker="developer", run_id=1, card="t_1", board="default")
        links = {"repositories": [], "issues": ["https://github.com/example/project/issues/1"],
                 "pull_requests": [], "wiki_pages": []}
        credential = self.home / copilot_runner.TOKEN_PATH
        credential.parent.mkdir(mode=0o700)
        credential.write_text("synthetic-token\n")
        credential.chmod(0o600)
        with patch.object(worker, "hermes_home", return_value=self.home), \
                patch.object(worker, "configured", return_value=False), \
                patch.object(worker, "private_paths", return_value=()), \
                patch.object(worker, "worker_sandbox_policy", return_value=DEFAULT_POLICY), \
                patch.dict(os.environ, {"PATH": f"{self.bin}{os.pathsep}{os.defpath}", "HERMES_KANBAN_HOME": str(self.home),
                                        "COPILOT_ALLOW_ALL": "true", "GITHUB_TOKEN": "ambient"}, clear=True):
            self.assertEqual(("codex", "fixture-default"), worker.worker_preset(args, "developer")[:2])
            (self.checkout / "developer/worker.yaml").write_text(
                "agent: copilot\nmodel: fixture-copilot\nprompt: Synthetic preset\n")
            with (self.run_dir / "lease").open("w") as lease:
                result, metadata = worker.execute(args, "developer", self.run_dir, self.run_dir,
                                                  self.workspace, links, lease)
        self.assertEqual("Synthetic response", result["reason"])
        self.assertEqual({}, metadata)
        self.assertEqual(result, json.loads((self.run_dir / "worker-response.json").read_text()))

    def test_card_unsafe_mode_passes_environment_and_uses_structured_response(self):
        device_policy = self.policy.read_text()
        self.policy.unlink()
        self.executable("copilot", f"""#!{sys.executable}
import json
import os
from pathlib import Path
import sys

if "--version" in sys.argv:
    print("GitHub Copilot CLI 1.0.124.")
    raise SystemExit(0)
assert "--sandbox" not in sys.argv
assert sys.argv[sys.argv.index("--reasoning-effort") + 1] == "max"
assert "--output-format=json" in sys.argv
config = Path(os.environ["COPILOT_HOME"])
assert json.loads((config / "config.json").read_text()) == {{"trustedFolders": [str(Path.cwd())], "remoteExport": False, "memory": False}}
assert "--trust-folder" not in sys.argv
settings = json.loads((config / "settings.json").read_text())
assert settings["sandbox"]["enabled"] is False
if any(arg.startswith("--resume=") for arg in sys.argv):
    assert "HERMES_FIXTURE" not in os.environ
    assert "--deny-tool=shell" in sys.argv and "--allow-all-paths" not in sys.argv
    prompt = sys.argv[sys.argv.index("--prompt") + 1]
    assert "Return only the corrected JSON object" in prompt
    result = {{"status": "blocked", "links": None, "reason": "  Line one\\nLine two.  "}}
    content = json.dumps(result)
else:
    assert "--allow-all-paths" in sys.argv
    assert os.environ["HERMES_FIXTURE"] == "synthetic-value"
    content = "Extra text before the result"
print(json.dumps({{"type": "assistant.message", "data": {{"content": "ignored", "toolRequests": [{{}}]}}}}))
print(json.dumps({{"type": "assistant.message", "data": {{"content": content}}}}))
""")
        (self.bin / "bwrap").unlink()
        with (self.run_dir / "lease").open("w") as lease:
            arguments = dict(policy=None, private_paths=(), token="synthetic-token", role="developer",
                             environment={**self.env, "HERMES_FIXTURE": "synthetic-value"}, effort="max")
            result, raw = copilot_runner.run_copilot(
                self.workspace, "", "model", self.run_dir, lease, **arguments)
            self.assertEqual("  Line one\nLine two.  ", result["reason"])
            self.assertEqual(result, json.loads(raw))
            self.policy.write_text(device_policy)
            self.policy.chmod(0o644)
            with self.assertRaisesRegex(WorkflowError, "requires sandboxing"):
                copilot_runner.run_copilot(self.workspace, "", "model", self.run_dir, lease, **arguments)

    def run_copilot(self, *, host_mode=False):
        with (self.run_dir / "lease").open("w") as lease:
            return copilot_runner.run_copilot(
                self.workspace, "Original task", "model", self.run_dir, lease, policy=DEFAULT_POLICY,
                private_paths=(), environment=self.env, token=self.env.get("COPILOT_GITHUB_TOKEN", ""), role="developer",
                host_mode=host_mode,
            )

    def test_idle_deadline_stops_the_cli_and_resumes_saved_events(self):
        edited = self.workspace / "edit.txt"
        stopped = self.workspace / "stopped"
        session_id = uuid4()
        history = self.run_dir / "history.jsonl"
        self.executable("copilot", f"""#!{sys.executable}
import json
import os
from pathlib import Path
import signal
import sys

if "--version" in sys.argv:
    print("GitHub Copilot CLI 1.0.124.")
    raise SystemExit(0)
session = {str(session_id)!r}
events = Path(os.environ["COPILOT_HOME"]) / "session-state" / session / "events.jsonl"
if "--resume=" + session in sys.argv:
    assert "--allow-tool=shell" in sys.argv
    assert Path({str(edited)!r}).read_text() == "saved edit"
    assert "synthetic-token" not in events.read_text()
    assert "[redacted]" in events.read_text()
    print(json.dumps({{"status": "blocked", "links": None, "reason": "Resumed"}}))
    raise SystemExit(0)
assert "--session-id=" + session in sys.argv
def terminate(_signum, _frame):
    Path({str(stopped)!r}).write_text("terminated")
    raise SystemExit(0)
signal.signal(signal.SIGTERM, terminate)
Path({str(edited)!r}).write_text("saved edit")
events.parent.mkdir(parents=True)
events.write_text(json.dumps({{"type": "session.start", "data": {{"sessionId": session}}}}) + "\\n"
                  + json.dumps({{"type": "user.message", "data": {{"content": "synthetic-token"}}}}) + "\\n")
while True:
    signal.pause()
""")
        with (self.run_dir / "lease").open("w") as lease:
            options = dict(policy=DEFAULT_POLICY, private_paths=(), environment=self.env, token="synthetic-token",
                           role="developer", session_id=session_id, history=history)
            with self.assertRaisesRegex(WorkerDeadline, "idle deadline"):
                copilot_runner.run_copilot(self.workspace, "task", "model", self.run_dir, lease,
                                           budget=WorkerBudget(4, 0.1), **options)
            self.assertEqual("terminated", stopped.read_text())
            result, _ = copilot_runner.run_copilot(self.workspace, "resume", "model", self.run_dir, lease,
                                                   budget=WorkerBudget(4, 2), resume_saved=True, **options)
            self.assertEqual("Resumed", result["reason"])
            self.assertEqual([], list(self.run_dir.glob("copilot-*")))

    def test_format_correction_continues_the_isolated_session_without_shell_permission(self):
        publication = self.workspace / "published"
        self.env["GH_TOKEN"] = "synthetic-publication-token"
        self.executable("copilot", f"""#!{sys.executable}
import json
import os
from pathlib import Path
import sys

if "--version" in sys.argv:
    print("GitHub Copilot CLI 1.0.124.")
    raise SystemExit(0)
config = Path(os.environ["COPILOT_HOME"])
assert json.loads((config / "config.json").read_text()) == {{"trustedFolders": [str(Path.cwd())], "remoteExport": False, "memory": False}}
assert Path.cwd() == config.parent / "launch"
assert "--trust-folder" not in sys.argv
session = config / "synthetic-session"
prompt = sys.argv[sys.argv.index("--prompt") + 1]
result = {{"status": "blocked", "links": None, "reason": "Synthetic blocker" + chr(10) + "Second line"}}

def emit(response):
    if "--output-format=json" in sys.argv:
        response = json.dumps({{"type": "assistant.message", "data": {{"content": response}}}})
    print(response)

resume = next((arg.removeprefix("--resume=") for arg in sys.argv if arg.startswith("--resume=")), None)
if resume:
    assert session.read_text() == resume
    assert not any(arg.startswith("--session-id=") for arg in sys.argv)
    assert "--deny-tool=shell" in sys.argv and "--allow-tool=shell" not in sys.argv
    assert "--available-tools=bash" in sys.argv
    assert "GH_TOKEN" not in os.environ
    assert "Invalid control character" in prompt and "Expected schema:" in prompt
    assert "Original task" not in prompt and "Synthetic blocker" not in prompt
    emit(json.dumps(result))
else:
    assert "Original task" in prompt and "--allow-tool=shell" in sys.argv
    assert not session.exists()
    session.write_text(next(arg.removeprefix("--session-id=") for arg in sys.argv if arg.startswith("--session-id=")))
    with Path({str(publication)!r}).open("x") as marker:
        marker.write("one synthetic publication")
    emit(json.dumps(result).replace(r"\\n", chr(10)))
""")
        for host_mode in (False, True):
            with self.subTest(host_mode=host_mode), patch.object(
                    copilot_runner, "host_copilot_command", side_effect=lambda command, *_: command) as launch:
                result, _ = self.run_copilot(host_mode=host_mode)
                self.assertEqual({"status": "blocked", "links": None, "reason": "Synthetic blocker\nSecond line"}, result)
                self.assertEqual("one synthetic publication", publication.read_text())
                publication.unlink()
                if host_mode:
                    self.assertEqual(2, launch.call_count)
                    self.assertNotIn("GH_TOKEN", launch.call_args.args[1])
                else:
                    launch.assert_not_called()

    def test_missing_cli_and_missing_token_fail_before_running_a_prompt(self):
        token = self.env.pop("COPILOT_GITHUB_TOKEN")
        with self.assertRaisesRegex(WorkflowError, "Configure COPILOT_GITHUB_TOKEN"):
            self.run_copilot()
        self.env["COPILOT_GITHUB_TOKEN"] = token
        (self.bin / "copilot").unlink()
        with self.assertRaisesRegex(WorkflowError, "Install GitHub Copilot CLI"):
            self.run_copilot()

    def test_host_review_uses_deployment_credential_under_assignee_home(self):
        credential = self.home / copilot_runner.TOKEN_PATH
        credential.parent.mkdir(mode=0o700)
        credential.write_text("synthetic-token\n")
        credential.chmod(0o600)
        profile = self.checkout / "review-local"
        profile.mkdir()
        (profile / "worker.yaml").write_text("agent: copilot\nhost_mode: true\n")
        runtime = self.home / "kanban-workflow/code"
        links = {"repositories": [], "issues": [], "pull_requests": [], "wiki_pages": []}
        args = SimpleNamespace(worker="review-local", run_id=1, card="t_1", board="default")
        raw = '{"status":"blocked","links":null,"reason":"fixture"}'
        with patch("kanban.SOURCE", runtime), \
                patch.dict(os.environ, {"HERMES_HOME": str(self.home / "profiles/review-local"),
                                        "PATH": os.defpath}, clear=True), \
                patch.object(worker, "configured", return_value=False), \
                patch.object(worker, "private_paths", return_value=()), \
                patch.object(worker, "worker_sandbox_policy", return_value=DEFAULT_POLICY), \
                patch.object(worker, "read_card_settings", return_value={"reviewer": {"effort": "high"}}), \
                patch.object(worker, "run_copilot", return_value=(json.loads(raw), raw)) as launch:
            with (self.run_dir / "lease").open("w") as lease:
                worker.execute(args, "reviewer", self.run_dir, self.run_dir, self.workspace, links, lease)
        self.assertEqual("auto", launch.call_args.args[2])
        self.assertTrue(launch.call_args.kwargs["host_mode"])
        self.assertEqual("high", launch.call_args.kwargs["effort"])
        self.assertEqual("synthetic-token", launch.call_args.kwargs["token"])
        self.assertNotIn("COPILOT_GITHUB_TOKEN", launch.call_args.kwargs["environment"])

    def test_host_cli_home_is_outside_the_masked_runtime(self):
        runtime = self.home / "kanban-workflow"
        run_dir = runtime / "runs/1"
        run_dir.mkdir(parents=True)
        self.executable("copilot", """#!/bin/sh
if [ "$2" = "--version" ]; then
    echo 'GitHub Copilot CLI 1.0.125.'
    exit 0
fi
echo '{"type":"assistant.message","data":{"content":"working","toolRequests":[{}]}}'
echo '{"type":"tool.execution_complete","data":{"result":"ignored"}}'
echo '{"type":"assistant.message","data":{"content":"{\\"status\\":\\"ready\\",\\"links\\":null,\\"reason\\":null}","toolRequests":[]}}'
""")

        def host_command(command, env, private_paths):
            self.assertEqual((runtime,), private_paths)
            self.assertFalse(Path(env["COPILOT_HOME"]).is_relative_to(runtime))
            self.assertIn("--secret-env-vars=COPILOT_GITHUB_TOKEN", command)
            self.assertIn("--output-format=json", command)
            self.assertNotIn("--sandbox", command)
            return command

        with patch.object(copilot_runner.tempfile, "tempdir", str(runtime)), \
                patch.object(copilot_runner, "host_copilot_command", side_effect=host_command):
            with (run_dir / "lease").open("w") as lease:
                result, _ = copilot_runner.run_copilot(
                    self.workspace, "", "auto", run_dir, lease, policy=DEFAULT_POLICY, private_paths=(runtime,),
                    environment=self.env, token="synthetic-token", role="developer", host_mode=True,
                )
                self.assertEqual({"status": "ready", "links": None, "reason": None}, result)

    @patch.object(copilot_runner.os, "getuid", return_value=1000)
    def test_host_command_uses_private_mount_and_unprivileged_exec(self, _uid):
        alternate = self.policy.with_name("host-settings.json")
        alternate.write_text('{"sandbox":{"enabled":false}}')
        with patch.object(copilot_runner, "HOST_SETTINGS", alternate), \
                patch.object(copilot_runner, "admin_settings",
                             side_effect=[{}, {"sandbox": {"enabled": False}}]):
            command = copilot_runner.host_copilot_command(["/bin/true"], self.env)
        self.assertEqual(["/usr/bin/sudo", "-n"], command[:2])
        self.assertIn("--propagation", command)
        self.assertIn("private", command)
        self.assertIn('--reuid "$SUDO_UID"', copilot_runner.HOST_LAUNCH)
        self.assertIn("--no-new-privs", copilot_runner.HOST_LAUNCH)
        self.assertIn("/proc", copilot_runner.HOST_LAUNCH)
        self.assertNotIn("synthetic-token", " ".join(command))

    @patch.object(copilot_runner.os, "getuid", return_value=1000)
    def test_host_command_refuses_invalid_alternate_policy(self, _uid):
        with patch.object(copilot_runner, "admin_settings",
                          side_effect=[{}, {"sandbox": {"enabled": 0}}]):
            with self.assertRaisesRegex(WorkflowError, "administrator's alternate policy"):
                copilot_runner.host_copilot_command(["/bin/true"], self.env)

    def test_bad_credential_file_does_not_fall_back_to_the_environment(self):
        credential = self.home / copilot_runner.TOKEN_PATH
        credential.parent.mkdir(mode=0o700)
        credential.write_text("synthetic-insecure-token\n")
        credential.chmod(0o644)
        with self.assertRaisesRegex(WorkflowError, "gateway user with mode 0600") as failure:
            copilot_runner.copilot_token(self.home, self.env)
        self.assertNotIn("synthetic-insecure-token", str(failure.exception))

    def test_refuses_a_credential_file_in_a_git_checkout(self):
        credential = self.home / copilot_runner.TOKEN_PATH
        credential.parent.mkdir(mode=0o700)
        credential.write_text("synthetic-token\n")
        credential.chmod(0o600)
        subprocess.run(["git", "init", "-q", str(self.home)], check=True)
        with self.assertRaisesRegex(ValueError, "Store the Copilot credential outside Git repositories"):
            copilot_runner.copilot_token(self.home, self.env)

    def test_refuses_unsupported_cli_without_a_tty(self):
        self.executable("copilot", "#!/bin/sh\nread var && exit 99\necho 'GitHub Copilot CLI 1.0.123.'\n")
        with self.assertRaisesRegex(WorkflowError, "requires GitHub Copilot CLI 1.0.124 or later"):
            self.run_copilot()
        self.assertFalse((self.run_dir / "copilot.log").exists())

    def test_preflight_handles_version_probe_initializing_the_copilot_home(self):
        self.executable("copilot", f"""#!{sys.executable}
import json
import os
from pathlib import Path
import subprocess
import sys

assert sys.stdin.read() == ""
config = Path(os.environ["COPILOT_HOME"])
if "--version" in sys.argv:
    config.mkdir(parents=True, exist_ok=True)
    (config / "initialized").touch()
    print("GitHub Copilot CLI 1.0.124.")
    raise SystemExit(0)
model = sys.argv[sys.argv.index("--model") + 1]
if model == "auto":
    assert "--fusion-tier" not in sys.argv and "--reasoning-effort" not in sys.argv
elif model == "fusion":
    assert "--reasoning-effort" not in sys.argv
    assert sys.argv[sys.argv.index("--fusion-tier") + 1] == "max"
else:
    assert model == "fixture-concrete" and "--fusion-tier" not in sys.argv
    assert sys.argv[sys.argv.index("--reasoning-effort") + 1] == "high"
session = next((arg.split("=", 1)[1] for arg in sys.argv if arg.startswith("--session-id=")), None)
if session:
    events = config / "session-state" / session / "events.jsonl"
    events.parent.mkdir(parents=True)
    data = {{"sessionId": session, "selectedModel": model}}
    if model == "fusion":
        data.update(selectedModel="auto", autoTier="hydrafusion-max")
    else:
        data["reasoningEffort"] = "high"
    events.write_text(json.dumps({{"type": "session.start", "data": data}}) + "\\n"
                      + json.dumps({{"type": "user.message"}}) + "\\n")
assert "--sandbox" in sys.argv
assert "GH_TOKEN" not in os.environ
assert os.environ["COPILOT_GITHUB_TOKEN"] == "synthetic-token"
assert (config / "initialized").is_file()
assert config.stat().st_mode & 0o777 == 0o700
settings = json.loads((config / "settings.json").read_text())
workspace, = settings["sandbox"]["userPolicy"]["filesystem"]["readwritePaths"]
prompt = sys.argv[sys.argv.index("--prompt") + 1]
command = prompt.split("Use the shell tool to run exactly this command: ", 1)[1].splitlines()[0]
assert workspace != str(Path.cwd())
tool_env = dict(os.environ)
tool_env["PATH"] = os.defpath
del tool_env[next(arg.split("=")[1] for arg in sys.argv if arg.startswith("--secret-env-vars="))]
raw = subprocess.check_output(["/bin/sh", "-c", command], env=tool_env, text=True)
print(json.dumps({{"challenge": raw}}))
""")
        for model, effort in (("auto", None), ("fixture-concrete", "high"), ("fusion", "max")):
            with self.subTest(model=model, effort=effort):
                copilot_runner.preflight_copilot(model, policy=DEFAULT_POLICY, private_paths=(), effort=effort,
                    environment={**self.env, "GH_TOKEN": "synthetic-app-token"}, token="synthetic-token")

    def test_copilot_output_and_diagnostics_are_redacted(self):
        other_token = "github_pat_" + "Z9" * 20
        self.executable("copilot", f"""#!{sys.executable}
import json
import os
import sys

if "--version" in sys.argv:
    print("GitHub Copilot CLI 1.0.124.")
    raise SystemExit(0)
token = os.environ["COPILOT_GITHUB_TOKEN"]
print(json.dumps({{"status": "blocked", "links": None, "reason": token + chr(10) + "Bearer synthetic-opaque-value"}}))
print(token, {other_token!r}, "Authorization: Basic c3ludGhldGljCg==",
      'fixture --token "opaque diagnostic value"', sep=chr(10), file=sys.stderr)
""")
        with (self.run_dir / "lease").open("w") as lease:
            result, raw = copilot_runner.run_copilot(
                self.workspace, "", "auto", self.run_dir, lease, policy=DEFAULT_POLICY,
                private_paths=(), environment=self.env, token=self.env["COPILOT_GITHUB_TOKEN"], role="developer",
            )
        self.assertEqual("[redacted]\nBearer [redacted]", result["reason"])
        self.assertNotIn(b"synthetic-token", raw)
        self.assertEqual('[redacted]\n[redacted]\nAuthorization: Basic [redacted]\nfixture --token "[redacted]"\n',
                         (self.run_dir / "copilot.log").read_text())

    def test_quoted_credentials_in_host_output_do_not_break_results(self):
        reason = 'Denied with token: "quoted fixture value", retry later.'
        response = json.dumps({"status": "blocked", "links": None, "reason": reason})
        self.executable("copilot", f"""#!{sys.executable}
import json
import sys

if "--version" in sys.argv:
    print("GitHub Copilot CLI 1.0.124.")
    raise SystemExit(0)
assert not any(arg.startswith("--resume=") for arg in sys.argv)
print(json.dumps({{"type": "assistant.message", "data": {{"content": {response!r}}}}}))
""")
        expected = 'Denied with token: "[redacted]", retry later.'
        with patch.object(copilot_runner, "host_copilot_command", side_effect=lambda command, *_: command) as launch:
            result, raw = self.run_copilot(host_mode=True)
        launch.assert_called_once()
        self.assertEqual(expected, result["reason"])
        self.assertEqual(result, json.loads(raw))
        self.assertIsInstance(raw, str)

        self.policy.unlink()
        with (self.run_dir / "lease").open("w") as lease:
            result, raw = copilot_runner.run_copilot(
                self.workspace, "", "auto", self.run_dir, lease, policy=None, private_paths=(),
                environment=self.env, token=self.env["COPILOT_GITHUB_TOKEN"], role="developer",
            )
        self.assertEqual(expected, result["reason"])
        self.assertEqual(result, json.loads(raw))

    def test_network_enabled_requires_sandbox_dependencies(self):
        policy = {**DEFAULT_POLICY, "network": {"enabled": True, "direct": True, "domains": {}}}
        with self.assertRaisesRegex(WorkflowError, "outbound networking requires slirp4netns"):
            copilot_runner.preflight_copilot("auto", policy=policy, private_paths=(), environment=self.env, token="synthetic-token")

    def test_failed_sandbox_probe_does_not_run_the_prompt(self):
        self.executable("bwrap", "#!/bin/sh\nread var && exit 99\necho 'fixture kernel refused namespaces' >&2\nexit 1\n")
        with self.assertRaisesRegex(WorkflowError, "isolation is unavailable: fixture kernel refused namespaces"):
            self.run_copilot()
        self.assertFalse((self.run_dir / "copilot.log").exists())

    def test_authentication_error_from_the_cli_blocks_the_turn(self):
        self.executable("copilot", """#!/bin/sh
if [ "$2" = "--version" ]; then
    echo 'GitHub Copilot CLI 1.0.124.'
    exit 0
fi
read var && exit 99
echo 'Authentication failed: fixture token rejected' >&2
exit 1
""")
        with self.assertRaisesRegex(WorkflowError, "authentication failed. Check COPILOT_GITHUB_TOKEN"):
            self.run_copilot()
        self.assertIn("Authentication failed: fixture token rejected", (self.run_dir / "copilot.log").read_text())

    def test_refuses_to_launch_without_a_valid_device_policy(self):
        for contents in ("[]", '{"sandbox":{"enabled":true,"allowBypass":false}}',
                         '{"sandbox":{"enabled":true,"failIfUnavailable":"true","allowBypass":false}}',
                         '{"sandbox":{"enabled":true,"failIfUnavailable":true,"allowBypass":true}}',
                         '{"sandbox":{"enabled":true,"failIfUnavailable":true,"allowBypass":false},'
                         '"invalid":NaN}', None):
            with self.subTest(contents=contents):
                if contents is None:
                    self.policy.unlink()
                else:
                    self.policy.write_text(contents)
                with self.assertRaisesRegex(WorkflowError, "requires an administrator policy"):
                    self.run_copilot()
                self.assertFalse((self.run_dir / "copilot.log").exists())

    def test_refuses_symlink_for_device_policy(self):
        target = self.policy.with_suffix(".original.json")
        self.policy.rename(target)
        self.policy.symlink_to(target)
        with self.assertRaisesRegex(WorkflowError, "requires an administrator policy"):
            self.run_copilot()
        self.assertFalse((self.run_dir / "copilot.log").exists())

    def test_required_native_sandbox_blocks_tools_after_namespace_probe_passes(self):
        probe_marker = self.root / "probe-succeeded"
        tool_marker = self.workspace / "tool-ran"
        self.executable("bwrap", f"#!/bin/sh\nread var && exit 99\n: > '{probe_marker}'\n")
        self.executable("copilot", f"""#!{sys.executable}
import json
from pathlib import Path
import sys

assert sys.stdin.read() == ""
if "--version" in sys.argv:
    print("GitHub Copilot CLI 1.0.124.")
    raise SystemExit(0)
assert Path({str(probe_marker)!r}).exists()
sandbox = json.loads(Path({str(self.policy)!r}).read_text())["sandbox"]
# Emulate the documented native policy response to a failed sandbox compilation.
if sandbox.get("enabled") and sandbox.get("failIfUnavailable"):
    print("sandbox unavailable: synthetic network backend failure", file=sys.stderr)
    raise SystemExit(1)
Path({str(tool_marker)!r}).touch()
""")
        with self.assertRaisesRegex(WorkflowError, "could not establish managed isolation"):
            self.run_copilot()
        self.assertTrue(probe_marker.exists())
        self.assertIn("synthetic network backend failure", (self.run_dir / "copilot.log").read_text())
        self.assertFalse(tool_marker.exists())
