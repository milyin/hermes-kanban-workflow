"""Worker catalog discovery, cache isolation, and launch contract regressions."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import unittest

from codex_session import WorkflowError
from copilot_runner import copilot_command, verify_copilot_selection
from model_choices import discover_models, validate_effort, worker_catalog


TOOL = r"""#!{python}
import json
import os
from pathlib import Path
import sys
tool = Path(sys.argv[0]).name
state = Path(sys.argv[0]).parent
def read(name, default):
    path = state / name
    return path.read_text().strip() if path.exists() else default

if "--version" in sys.argv:
    print(tool + " " + read("version", "1.0.127"))
    raise SystemExit(0)

with (state / "calls").open("a") as sink:
    sink.write(tool + "\n")
if read("fail", "no") == "yes":
    raise SystemExit(1)

if tool == "codex":
    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message:
            continue
        model = {{"model": "listed-codex", "supportedReasoningEfforts": [{{"reasoningEffort": "high"}}],
                 "defaultReasoningEffort": "high", "isDefault": True}}
        result = {{"data": [model]}} if message["method"] == "model/list" else {{}}
        print(json.dumps({{"id": message["id"], "result": result}}), flush=True)
else:
    header = sys.stdin.buffer.readline()
    sys.stdin.buffer.readline()
    message = json.loads(sys.stdin.buffer.read(int(header.split(b":")[1])))
    assert message["method"] == "models.list"
    suffix = "first" if os.environ["COPILOT_GITHUB_TOKEN"] == "synthetic-account-a" else "second"
    result = {{"models": [{{"id": "listed-" + suffix, "supportedReasoningEfforts": ["high"]}}],
              "auto": {{"tiers": [{{"fusionTier": "max", "status": {{"enabled": True}}}},
                                 {{"fusionTier": "standard", "status": {{"enabled": False}}}}]}}}}
    data = json.dumps({{"id": message["id"], "result": result}}).encode()
    sys.stdout.buffer.write(("Content-Length: %d\r\n\r\n" % len(data)).encode() + data)
    sys.stdout.buffer.flush()
"""


class ModelChoicesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.bin = self.home / "bin"
        self.bin.mkdir()
        import sys

        for tool in ("codex", "copilot"):
            target = self.bin / tool
            target.write_text(TOOL.format(python=sys.executable))
            target.chmod(0o700)
        self.env = {"PATH": str(self.bin), "COPILOT_GITHUB_TOKEN": "synthetic-account-a"}

    def test_cache_hit_and_single_concurrent_version_refresh(self):
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(lambda _: discover_models(self.home, "codex", self.env), range(5)))
        self.assertEqual(results, [results[0]] * 5)
        self.assertEqual("listed-codex", results[0]["models"][0]["id"])
        self.assertEqual(["codex"], (self.bin / "calls").read_text().splitlines())
        (self.bin / "version").write_text("1.0.128")
        self.assertEqual(results[0], discover_models(self.home, "codex", self.env))
        self.assertEqual(["codex", "codex"], (self.bin / "calls").read_text().splitlines())

    def test_account_tool_version_and_executable_do_not_share_catalogs(self):
        a = worker_catalog(self.home, "copilot", self.env)
        b = worker_catalog(self.home, "copilot", {**self.env, "COPILOT_GITHUB_TOKEN": "synthetic-account-b"})
        self.assertEqual("listed-first", a["models"][0]["id"])
        self.assertEqual("listed-second", b["models"][0]["id"])
        self.assertEqual(["max"], a["fusion_tiers"])
        with self.assertRaisesRegex(ValueError, "tier is disabled"):
            validate_effort("copilot", "fusion", "standard", a)
        self.assertEqual("listed-codex", discover_models(self.home, "codex", self.env)["models"][0]["id"])
        (self.bin / "fail").write_text("yes")
        alternate = self.home / "alternate"
        alternate.mkdir()
        (alternate / "fail").write_text("yes")
        (alternate / "copilot").symlink_to(self.bin / "copilot")
        fresh = discover_models(self.home, "copilot", {**self.env, "PATH": str(alternate)})
        self.assertEqual("unavailable", fresh["status"])
        for path in (self.home / "kanban-workflow/model-catalogs").iterdir():
            self.assertNotIn(b"synthetic-account", path.read_bytes())
            self.assertNotIn("synthetic-account", path.name)

    def test_failed_refresh_retains_only_scope_matched_stale_suggestions(self):
        current = discover_models(self.home, "codex", self.env)
        path, = (self.home / "kanban-workflow/model-catalogs").glob("*.json")
        payload = json.loads(path.read_text())
        payload["attempted"] = 0
        path.write_text(json.dumps(payload))
        (self.bin / "fail").write_text("yes")
        stale = discover_models(self.home, "codex", self.env)
        self.assertEqual({"status": "stale", "models": current["models"], "effort_syntax": []}, stale)
        validate_effort("codex", "listed-codex", "manual-effort", stale)
        validate_effort("codex", "new-model", "manual-effort", current)
        with self.assertRaisesRegex(ValueError, "supported level"):
            validate_effort("codex", "listed-codex", "manual-effort", current)
        (self.bin / "version").write_text("1.0.128")
        self.assertEqual("unavailable", discover_models(self.home, "codex", self.env)["status"])

    def test_copilot_model_and_effort_are_distinct_from_auto_and_fusion(self):
        for model, effort, tail in [
            ("auto", None, []),
            ("fusion", None, []),
            ("fusion", "max", ["--fusion-tier", "max"]),
            ("custom-model", "max", ["--reasoning-effort", "max"]),
        ]:
            with self.subTest(model=model, effort=effort):
                command = copilot_command(model, effort, False)
                self.assertEqual(["--model", model], command[:2])
                flags = [value for value in command if value in ("--fusion-tier", "--reasoning-effort")]
                self.assertEqual(tail[:1], flags)
                if tail:
                    self.assertEqual(tail, command[-2:])
        with self.assertRaisesRegex(WorkflowError, "Auto requires"):
            copilot_command("auto", "max", False)
        with self.assertRaisesRegex(WorkflowError, "requires standard"):
            copilot_command("fusion", "medium", False)
        verify_copilot_selection([{"data": {"selectedModel": "custom-model", "reasoningEffort": "max"}}],
                                 "custom-model", "max")
        for receipt in (
            {"autoTier": "hydrafusion-max"},
            {"autoTierIdCompat": "hydrafusion-max"},
            {"autoTier": "hydrafusion-max", "autoTierIdCompat": "hydrafusion-max"},
        ):
            with self.subTest(receipt=receipt):
                verify_copilot_selection([{"data": {"selectedModel": "auto", **receipt}}], "fusion", "max")
        for receipt in (
            {},
            {"autoTierIdCompat": "hydrafusion"},
            {"autoTier": "hydrafusion-max", "autoTierIdCompat": "hydrafusion"},
            {"autoTier": "hydrafusion", "autoTierIdCompat": "hydrafusion-max"},
        ):
            with self.subTest(receipt=receipt), self.assertRaisesRegex(WorkflowError, "could not verify"):
                verify_copilot_selection([{"data": {"selectedModel": "auto", **receipt}}], "fusion", "max")
