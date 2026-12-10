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
from worker_contract import result_schema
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
assert "GITHUB_TOKEN" not in os.environ and "COPILOT_ALLOW_ALL" not in os.environ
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
        args = SimpleNamespace(worker="developer", run_id=1)
        links = {"repositories": [], "issues": ["https://github.com/example/project/issues/1"],
                 "pull_requests": [], "wiki_pages": []}
        with patch.object(worker, "hermes_home", return_value=self.home), \
                patch.object(worker, "configured", return_value=False), \
                patch.object(worker, "private_paths", return_value=()), \
                patch.object(worker, "worker_sandbox_policy", return_value=DEFAULT_POLICY), \
                patch.dict(os.environ, {**self.env, "COPILOT_ALLOW_ALL": "true", "GITHUB_TOKEN": "ambient"}, clear=True):
            self.assertEqual(("codex", "fixture-default"), worker.worker_preset(args, "developer")[:2])
            (self.checkout / "developer/worker.yaml").write_text(
                "agent: copilot\nmodel: fixture-copilot\nprompt: Synthetic preset\n")
            with (self.run_dir / "lease").open("w") as lease:
                result, metadata = worker.execute(args, "developer", self.run_dir, self.run_dir,
                                                  self.workspace, links, lease)
        self.assertEqual("Synthetic response", result["reason"])
        self.assertEqual({}, metadata)
        self.assertEqual(result, json.loads((self.run_dir / "worker-response.json").read_text()))

    def run_copilot(self):
        with (self.run_dir / "lease").open("w") as lease:
            copilot_runner.run_copilot(self.workspace, "", "model", self.run_dir, lease, policy=DEFAULT_POLICY,
                                       private_paths=(), environment=self.env,
                                       token=self.env.get("COPILOT_GITHUB_TOKEN", ""), schema=result_schema("developer"))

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
