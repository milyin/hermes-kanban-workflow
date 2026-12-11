"""Check the workflow dashboard against an installed layout and committed project prompts."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from runtime_packages import deploy, prepare
from workprompts import initialize, register


ROOT = Path(__file__).resolve().parents[2]


class DashboardSettingsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def install(self, name):
        home = self.root / name / ".hermes-local"
        repo = initialize(home.parent / "project-workflow")
        register(home, repo)
        deploy(prepare(ROOT, home))
        (home / "config.yaml").write_text("api_key: SYNTHETIC_CREDENTIAL_SENTINEL\n")
        return home, repo

    def snapshot(self, home, other):
        return json.loads(subprocess.check_output(
            [sys.executable, "-B", str(home / "kanban-workflow/code/dashboard_settings.py")],
            env={"HERMES_HOME": str(other), "HERMES_KANBAN_HOME": str(other)},
        ))

    def test_default_and_override_sources_are_project_scoped(self):
        home, repo = self.install("first")
        other, other_repo = self.install("second")
        (other_repo / "board.yaml").write_text("board: second-deployment\nreview_profile: second-reviewer\n")
        default = self.snapshot(home, other)
        self.assertEqual(default["board"], "default")
        self.assertEqual([row["profile"] for row in default["assignments"]], ["developer", "reviewer"])
        default_plan = next(row for row in default["schedules"] if row["name"] == "strategic / plan")
        self.assertEqual(default_plan["profile"], "architect")
        self.assertEqual(default_plan["prompts"], [{"kind": "Core", "path": "cron-prompts/plan.md"}])

        (repo / "board.yaml").write_text("review_profile: coordinator\n")
        (repo / "cron.yaml").write_text(
            "jobs:\n  strategic:\n    elements:\n      plan:\n"
            "        profile: coordinator\n        append_prompts: [local-plan.md]\n"
        )
        (repo / "local-plan.md").write_text("SYNTHETIC_CREDENTIAL_SENTINEL")
        (repo / "coordinator/worker.yaml").write_text("prompt: SYNTHETIC_CREDENTIAL_SENTINEL\n")
        (repo / "developer/prompt.md").unlink()
        (repo / "coordinator/prompt.md").write_text("SYNTHETIC_CREDENTIAL_SENTINEL")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                        "commit", "-qm", "Synthetic project override"], check=True)
        (repo / "developer/prompt.md").write_text("Uncommitted prompt")
        override = self.snapshot(home, other)

        self.assertEqual(override["assignments"][1]["profile"], "coordinator")
        plan = next(row for row in override["schedules"] if row["name"] == "strategic / plan")
        self.assertEqual(plan["profile"], "coordinator")
        self.assertEqual(plan["prompts"], [*default_plan["prompts"], {"kind": "Project", "path": "local-plan.md"}])
        profiles = {row["profile"]: row for row in override["profiles"]}
        self.assertEqual(profiles["coordinator"]["project"], "coordinator/prompt.md")
        self.assertEqual(profiles["coordinator"]["worker"], "coordinator/worker.yaml")
        self.assertIsNone(profiles["developer"]["project"])
        self.assertNotEqual(default["revision"], override["revision"])
        (repo / "cron.yaml").write_text(
            "jobs:\n  strategic:\n    elements:\n      plan:\n"
            "        profile: coordinator\n        prompts: [local-plan.md]\n"
        )
        replacement = self.snapshot(home, other)
        plan = next(row for row in replacement["schedules"] if row["name"] == "strategic / plan")
        self.assertEqual(plan["prompts"], [{"kind": "Project", "path": "local-plan.md"}])
        self.assertEqual(plan["profile"], "coordinator")
        for excluded in ("SYNTHETIC_CREDENTIAL_SENTINEL", "second-deployment", "second-reviewer"):
            self.assertNotIn(excluded, json.dumps([default, override, replacement]))
