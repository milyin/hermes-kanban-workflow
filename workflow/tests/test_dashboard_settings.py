"""Check the workflow dashboard against an installed layout and committed project prompts."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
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

    def test_cards_preserve_worker_reason_and_require_explicit_role_approval(self):
        home, _ = self.install("cards")
        (home / "kanban-workflow/default-codex-model").write_text("fixture-default\n")
        with closing(sqlite3.connect(home / "kanban.db")) as db, db:
            db.executescript("""
                CREATE TABLE tasks (id, title, status, assignee, body, claim_lock, current_run_id,
                                    last_failure_error, priority, created_at);
                CREATE TABLE task_events (id, task_id, run_id, kind, payload, created_at);
                CREATE TABLE task_runs (id, task_id, summary, error, outcome);
                INSERT INTO tasks VALUES ('t_1', 'NEEDS YOU: Fixture', 'blocked', 'developer', NULL,
                                          NULL, NULL, NULL, 0, 0);
                INSERT INTO tasks VALUES ('t_2', 'Completed fixture', 'done', 'developer', NULL,
                                          NULL, NULL, NULL, 0, 0);
                INSERT INTO task_runs VALUES (3, 't_1', 'Abbreviated', NULL, 'blocked');
            """)
            exact = "  Worker blocker on line one.\n" + "detail " * 310 + "\nLine two has punctuation [42].  "
            clipped = exact.strip()[:2000]
            db.execute("INSERT INTO task_events VALUES (1, 't_1', 3, 'blocked', ?, 0)",
                       (json.dumps({"reason": clipped}),))
            db.execute("UPDATE tasks SET body = ? WHERE id = 't_1'",
                       ("## Worker links\n\n- Issue: [Synthetic](https://github.com/example/project/issues/42)",))
        saved = home / "kanban-workflow/cards/default/t_1/runs/3"
        saved.mkdir(parents=True)
        (saved / "worker-result.json").write_text(json.dumps({"status": "blocked", "links": None, "reason": exact}))

        def cards(*args, fields=None):
            return json.loads(subprocess.check_output(
                [sys.executable, "-B", str(home / "kanban-workflow/code/dashboard_cards.py"), *args],
                input=json.dumps(fields).encode(),
            ))

        card, = cards()["cards"]
        self.assertEqual("t_1", card["id"])
        self.assertTrue(card["needs_you"])
        self.assertTrue(card["can_relaunch"])
        self.assertEqual(exact, card["reason"])
        self.assertEqual(["https://github.com/example/project/issues/42"], card["links"]["issues"])

        updates = {"developer": {"agent": "copilot", "model": "fixture", "effort": "max", "unsafe": True},
                   "reviewer": {"effort": "high"}}
        fields = {"board": "default", "configuration": updates, "expected": {}}
        self.assertEqual(400, cards("save", "t_1", fields=fields)["status_code"])
        fields["approve_unsafe"] = True
        self.assertEqual(updates, cards("save", "t_1", fields=fields)["configuration"])
        self.assertEqual(409, cards("save", "t_1", fields=fields)["status_code"])
        configured, = cards()["cards"]
        self.assertEqual(updates, configured["configuration"])
        self.assertEqual({"profile": "developer", "agent": "copilot", "model": "fixture"},
                         configured["effective"]["developer"])
        self.assertEqual({"profile": "developer", "agent": "codex", "model": "fixture-default"},
                         configured["defaults"]["developer"])

        with closing(sqlite3.connect(home / "kanban.db")) as db, db:
            db.execute("INSERT INTO task_runs VALUES (4, 't_1', 'A later attempt', NULL, 'blocked')")
            db.execute("INSERT INTO task_events VALUES (2, 't_1', 4, 'blocked', ?, 1)",
                       (json.dumps({"reason": "A later blocker"}),))
        self.assertEqual("A later blocker", cards()["cards"][0]["reason"])
