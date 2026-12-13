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

    def helper(self, home, *args, data=None, other=None):
        return json.loads(subprocess.check_output(
            [sys.executable, "-B", str(home / "kanban-workflow/code/dashboard_settings.py"), *args],
            input=json.dumps(data).encode(), env={"HERMES_HOME": str(other), "HERMES_KANBAN_HOME": str(other)},
        ))

    def test_inventory_and_review_override_remain_project_scoped(self):
        home, repo = self.install("first")
        other, other_repo = self.install("second")
        (home / "profiles/coordinator").mkdir(parents=True)
        (home / "profiles/coordinator/config.yaml").write_text("api_key: SYNTHETIC_CREDENTIAL_SENTINEL\n")
        (other_repo / "board.yaml").write_text("board: second-deployment\nreview_profile: second-reviewer\n")
        (repo / "board.yaml").write_text("model_override_comment_authors: [private-author]\n")
        (repo / "coordinator/worker.yaml").write_text("prompt: SYNTHETIC_CREDENTIAL_SENTINEL\n")
        original = self.helper(home, other=other)
        self.assertEqual("reviewer", original["routing"]["effective"])
        self.assertFalse(original["routing"]["override"])
        paths = {path for row in original["inventory"] for path in row["sources"]}
        self.assertTrue(any("repositories.yaml" in path for path in paths))
        self.assertTrue(any("codex-sandbox.yaml" in path for path in paths))
        for private in ("SYNTHETIC_CREDENTIAL_SENTINEL", "second-deployment", "second-reviewer", "private-author"):
            self.assertNotIn(private, json.dumps(original))

        data = {"setting": "review", "profile": None, "value": "coordinator",
                "version": original["routing"]["version"]}
        self.assertEqual(409, self.helper(other, "save", data=data)["status_code"])
        self.assertEqual(400, self.helper(home, "save", data={**data, "value": "developer"})["status_code"])
        changed = self.helper(home, "save", data=data)
        self.assertEqual("coordinator", changed["effective"])
        self.assertTrue(changed["override"])
        self.assertEqual(409, self.helper(home, "save", data=data)["status_code"])
        restored = self.helper(home, "save", data={**data, "value": None, "version": changed["version"]})
        self.assertEqual("reviewer", restored["effective"])
        self.assertEqual("model_override_comment_authors:\n- private-author\n", (repo / "board.yaml").read_text())

    def test_model_and_prompt_have_distinct_persistence(self):
        home, repo = self.install("write")
        (home / "kanban-workflow/default-codex-model").write_text("fixture-default\n")
        initial = self.helper(home)
        profile = next(row for row in initial["profiles"] if row["profile"] == "developer")
        model = {"setting": "model", "profile": "developer", "value": "new-model",
                 "version": profile["model"]["version"]}
        changed = self.helper(home, "save", data=model)
        self.assertEqual("new-model", changed["effective"])
        self.assertEqual(initial["revision"], self.helper(home)["revision"])
        self.assertEqual("fixture-default", self.helper(home, "save", data={
            **model, "value": None, "version": changed["version"],
        })["effective"])
        self.assertFalse((repo / "developer/worker.yaml").exists())

        prompt = {"setting": "prompt", "profile": "developer", "value": "Synthetic replacement\n",
                  "version": profile["prompt"]["version"]}
        working = repo / "developer/prompt.md"
        baseline = working.read_bytes()
        working.write_text("Working change")
        self.assertEqual(400, self.helper(home, "save", data=prompt)["status_code"])
        self.assertEqual("Working change", working.read_text())
        working.write_bytes(baseline)
        result = self.helper(home, "save", data=prompt)
        self.assertNotEqual(initial["revision"], result["revision"])
        self.assertEqual(409, self.helper(home, "save", data=prompt)["status_code"])
        self.assertEqual("Synthetic replacement\n", subprocess.check_output(
            ["git", "-C", str(repo), "show", "HEAD:developer/prompt.md"], text=True))
        self.assertNotIn("Synthetic replacement", json.dumps(self.helper(home)))

    def test_missing_and_invalid_sources_are_isolated(self):
        home, repo = self.install("missing")
        (repo / "board.yaml").write_text("review_profile: [invalid]\n")
        result = self.helper(home)
        self.assertIsNone(result["routing"])
        self.assertTrue(result["profiles"])
        (home / "kanban-workflow/workprompts-root").unlink()
        result = self.helper(home)
        self.assertFalse(result["bound"])
        self.assertIsNone(result["routing"]["version"])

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
