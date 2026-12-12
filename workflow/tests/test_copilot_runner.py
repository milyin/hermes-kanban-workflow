import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import copilot_runner
import worker
from codex_session import WorkflowError
from worker_sandbox import DEFAULT_POLICY
from workprompts import WORKPROMPTS_ROOT_FILE


@unittest.skipUnless(sys.platform == "linux", "the managed Copilot adapter targets Linux")
class CopilotDispatchTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "runtime"
        self.checkout = self.root / "settings"
        self.workspace = self.root / "card"
        self.run_dir = self.root / "run"
        self.bin = self.root / "bin"
        for path in (self.home / "kanban-workflow", self.checkout / "developer", self.workspace,
                     self.run_dir, self.bin):
            path.mkdir(parents=True)
        (self.home / WORKPROMPTS_ROOT_FILE).write_text(f"{self.checkout}\n")
        (self.home / "kanban-workflow/default-codex-model").write_text("fixture-default\n")
        self.env = {"PATH": str(self.bin), "COPILOT_GITHUB_TOKEN": "synthetic-token"}
        self.policy = self.root / "managed-settings.json"
        self.policy.write_text(json.dumps({"sandbox": {
            "enabled": True, "failIfUnavailable": True, "allowBypass": False,
        }}))
        policy_path = patch.object(copilot_runner, "MANAGED_SETTINGS", self.policy)
        policy_path.start()
        self.addCleanup(policy_path.stop)
        lstat = Path.lstat

        def device_policy_metadata(path):
            entry = lstat(path)
            if path == self.policy or path in self.policy.parents:
                # The fixture stands in for the root-owned device policy in /etc.
                return SimpleNamespace(st_uid=0, st_mode=entry.st_mode & ~0o022)
            return entry

        ownership = patch.object(Path, "lstat", device_policy_metadata)
        ownership.start()
        self.addCleanup(ownership.stop)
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
assert sandbox["userPolicy"]["network"]["allowOutbound"] is False
prompt = sys.argv[sys.argv.index("--prompt") + 1]
assert "Synthetic preset" in prompt and "https://github.com/example/project/issues/1" in prompt
print(json.dumps({{"status": "blocked", "links": None, "reason": "Synthetic response"}}))
""")

    def executable(self, name, content):
        path = self.bin / name
        path.write_text(content)
        path.chmod(0o700)

    def test_project_preset_model_reaches_copilot_process(self):
        args = SimpleNamespace(worker="developer", run_id=1, card="t_1", board="default")
        links = {"repositories": [], "issues": ["https://github.com/example/project/issues/1"],
                 "pull_requests": [], "wiki_pages": []}
        with patch.object(worker, "hermes_home", return_value=self.home), \
                patch.object(worker, "configured", return_value=False), \
                patch.object(worker, "private_paths", return_value=()), \
                patch.object(worker, "worker_sandbox_policy", return_value=DEFAULT_POLICY), \
                patch.dict(os.environ, {**self.env, "HERMES_KANBAN_HOME": str(self.home),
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

    def test_explicit_host_mode_passes_environment_and_uses_structured_response(self):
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
settings = json.loads((Path(os.environ["COPILOT_HOME"]) / "settings.json").read_text())
assert settings["sandbox"]["enabled"] is False
if any(arg.startswith("--resume=") for arg in sys.argv):
    assert "HERMES_FIXTURE" not in os.environ
    assert "--deny-tool=shell" in sys.argv and "--allow-all-paths" not in sys.argv
    prompt = sys.argv[sys.argv.index("--prompt") + 1]
    assert "Re-emit only the corrected JSON object" in prompt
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
            self.policy.write_text('{"sandbox":{"enabled":true,"allowBypass":false}}')
            with self.assertRaisesRegex(WorkflowError, "requires sandboxing"):
                copilot_runner.run_copilot(self.workspace, "", "model", self.run_dir, lease, **arguments)

    def run_copilot(self):
        with (self.run_dir / "lease").open("w") as lease:
            return copilot_runner.run_copilot(
                self.workspace, "Original task", "model", self.run_dir, lease, policy=DEFAULT_POLICY,
                private_paths=(), environment=self.env, token=self.env.get("COPILOT_GITHUB_TOKEN", ""), role="developer",
            )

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
session = Path(os.environ["COPILOT_HOME"]) / "synthetic-session"
prompt = sys.argv[sys.argv.index("--prompt") + 1]
result = {{"status": "blocked", "links": None, "reason": "Synthetic blocker" + chr(10) + "Second line"}}
resume = next((arg.removeprefix("--resume=") for arg in sys.argv if arg.startswith("--resume=")), None)
if resume:
    assert session.read_text() == resume
    assert "--deny-tool=shell" in sys.argv and "--allow-tool=shell" not in sys.argv
    assert "--available-tools=bash" in sys.argv
    assert "GH_TOKEN" not in os.environ
    assert "Invalid control character" in prompt and "Expected schema:" in prompt
    assert "Original task" not in prompt and "Synthetic blocker" not in prompt
    print(json.dumps(result))
else:
    assert "Original task" in prompt and "--allow-tool=shell" in sys.argv
    assert not session.exists()
    session.write_text(next(arg.removeprefix("--session-id=") for arg in sys.argv if arg.startswith("--session-id=")))
    with Path({str(publication)!r}).open("x") as marker:
        marker.write("one synthetic publication")
    print(json.dumps(result).replace(r"\\n", chr(10)))
""")
        result, _ = self.run_copilot()
        self.assertEqual({"status": "blocked", "links": None, "reason": "Synthetic blocker\nSecond line"}, result)
        self.assertEqual("one synthetic publication", publication.read_text())

    def test_missing_cli_and_missing_token_fail_before_running_a_prompt(self):
        token = self.env.pop("COPILOT_GITHUB_TOKEN")
        with self.assertRaisesRegex(WorkflowError, "Configure COPILOT_GITHUB_TOKEN"):
            self.run_copilot()
        self.env["COPILOT_GITHUB_TOKEN"] = token
        (self.bin / "copilot").unlink()
        with self.assertRaisesRegex(WorkflowError, "Install GitHub Copilot CLI"):
            self.run_copilot()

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

    def test_refuses_to_launch_without_a_valid_device_policy(self):
        for contents in (None, "[]", '{"sandbox":{"enabled":true,"allowBypass":false}}',
                         '{"sandbox":{"enabled":true,"failIfUnavailable":"true","allowBypass":false}}',
                         '{"sandbox":{"enabled":true,"failIfUnavailable":true,"allowBypass":true}}',
                         '{"sandbox":{"enabled":true,"failIfUnavailable":true,"allowBypass":false},'
                         '"invalid":NaN}'):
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
