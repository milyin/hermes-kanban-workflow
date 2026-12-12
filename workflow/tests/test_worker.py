import json
import os
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import worker
import kanban
from codex_session import WorkflowError
from worker_contract import card_links, parse_result, replace_card_links


ISSUE = "https://github.com/example/service/issues/1"
PR = "https://github.com/example/service/pull/2"
BODY = f'Administrative note\n\n## Worker links\n\n- Issue: [example/service#1](<{ISSUE}>)\n\n## Notes\n\nAnother note.\n'


class WorkerContractTest(unittest.TestCase):
    def test_card_reads_clickable_markdown_and_ignores_urls_in_purpose(self):
        body = (f"## Purpose\n\nResolve the linked defect (not {PR}).\n\n## Worker links\n\n"
                f"- Issue: [example/service#1](<{ISSUE}>)\n")
        self.assertEqual([ISSUE], card_links(body)["issues"])
        self.assertEqual([], card_links(body)["pull_requests"])
        with self.assertRaises(WorkflowError):
            card_links(body.replace(ISSUE, PR))

    def test_legacy_json_card_links_are_rejected(self):
        legacy = f'## Worker links\n\n```json\n{{"issues": ["{ISSUE}"]}}\n```\n'
        with self.assertRaisesRegex(WorkflowError, "typed Markdown"):
            card_links(legacy)

    def test_only_named_links_are_used_and_replaced(self):
        links = card_links(BODY)
        self.assertEqual([ISSUE], links["issues"])
        updated = {**links, "pull_requests": [PR]}
        body = replace_card_links(BODY, links, updated)
        self.assertEqual(updated, card_links(body))
        self.assertTrue(body.startswith("Administrative note"))
        self.assertTrue(body.endswith("## Notes\n\nAnother note.\n"))
        with self.assertRaisesRegex(WorkflowError, "changed while"):
            replace_card_links(body, links, links)

    def test_result_links_require_complete_replacements_for_both_roles(self):
        complete = {"repositories": [], "issues": [ISSUE], "pull_requests": [PR], "wiki_pages": []}
        for role, status in (("developer", "ready"), ("reviewer", "approved")):
            with self.subTest(role=role):
                result = {"status": status, "links": None, "reason": None}
                self.assertEqual(result, parse_result(json.dumps(result), role))
                result["links"] = complete
                self.assertEqual(result, parse_result(json.dumps(result), role))

                for missing in complete:
                    links = {name: urls for name, urls in complete.items() if name != missing}
                    with self.subTest(missing=missing), self.assertRaisesRegex(WorkflowError, "exactly these arrays"):
                        parse_result(json.dumps({**result, "links": links}), role)

                for links in ([], {**complete, "scope": []}, {**complete, "issues": ISSUE},
                              {**complete, "pull_requests": [2]}, {**complete, "issues": ["https://example.com"]},
                              dict.fromkeys(complete, [])):
                    with self.subTest(links=links), self.assertRaises(WorkflowError):
                        parse_result(json.dumps({**result, "links": links}), role)

    def test_result_fields_and_blocked_rules(self):
        result = {"status": "blocked", "links": None, "reason": "Synthetic blocker"}
        for role, status in (("developer", "ready"), ("reviewer", "approved")):
            with self.subTest(role=role):
                self.assertEqual(result, parse_result(json.dumps(result), role))
                for missing in result:
                    malformed = {name: value for name, value in result.items() if name != missing}
                    with self.subTest(missing=missing), self.assertRaises(WorkflowError):
                        parse_result(json.dumps(malformed), role)
                for malformed in ({**result, "scope": "extra"}, {**result, "status": []},
                                  {**result, "status": status, "reason": "Unexpected reason"},
                                  {**result, "reason": 1}, {**result, "reason": " "},
                                  {**result, "links": card_links(BODY)}):
                    with self.subTest(malformed=malformed), self.assertRaises(WorkflowError):
                        parse_result(json.dumps(malformed), role)
        with self.assertRaises(WorkflowError):
            parse_result('{"status":"approved","links":null,"reason":null}', "developer")


class WorkerRunTest(unittest.TestCase):
    def test_live_operator_attachment_discards_the_earlier_worker_result(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = SimpleNamespace(card="t_1", board="project", worker="reviewer", run_id=3)
            client = Mock(permission_profile="profile", completed={"initial": {"status": "completed"}})
            client.start_turn.return_value = "initial"
            client.open_thread.return_value = "thread"
            client.messages = {"initial": json.dumps({"status": "approved", "links": None, "reason": None})}
            with patch.dict(os.environ, {"COPILOT_GITHUB_TOKEN": "synthetic-copilot-token"}), \
                    patch.object(worker, "worker_preset", return_value=("codex", "model", "Review policy")), \
                    patch.object(worker, "configured", return_value=False), \
                    patch.object(worker, "private_paths", return_value=()), \
                    patch.object(worker, "worker_sandbox_policy", return_value=None), \
                    patch.object(worker, "launch_configuration", return_value=("profile", ())), \
                    patch.object(worker, "codex_environment",
                                 side_effect=lambda environment, *_args, **_kwargs: nullcontext(environment)), \
                    patch.object(worker, "app_server", return_value=nullcontext((client, root / "socket"))) as server, \
                    patch.object(worker, "wait_for_handoff", return_value=True):
                result, metadata = worker.execute(args, "reviewer", root, root, root, card_links(BODY), Mock())
            self.assertNotIn("COPILOT_GITHUB_TOKEN", server.call_args.args[1])
            self.assertEqual("operator_intervened", result["status"])
            self.assertEqual({}, metadata)
            prompt = client.start_turn.call_args.args[2]
            self.assertIn(ISSUE, prompt)
            self.assertNotIn("Administrative note", prompt)
            self.assertNotIn("Another note", prompt)
            self.assertFalse((root / "worker-response.json").exists())

    def test_card_settings_choose_worker_model_effort_and_unsafe_per_role(self):
        with TemporaryDirectory() as temporary:
            home = Path(temporary).resolve()
            args = SimpleNamespace(card="t_1", board="project", worker="developer", run_id=3)
            settings = {
                "developer": {"agent": "copilot", "model": "fixture-dev", "effort": "max", "unsafe": True},
                "reviewer": {"agent": "codex", "model": "fixture-review", "effort": "high"},
            }
            response = json.dumps({"status": "blocked", "links": None, "reason": "Synthetic"})
            with patch.object(kanban, "hermes_home", return_value=home), \
                    patch.object(worker, "hermes_home", return_value=home), \
                    patch.object(worker, "configured", return_value=False), \
                    patch.object(worker, "private_paths", return_value=()), \
                    patch.object(worker, "worker_sandbox_policy", return_value=None), \
                    patch.object(worker, "codex_environment",
                                 side_effect=lambda env, *_args, **_kwargs: nullcontext(env)), \
                    patch.dict(os.environ, {"HERMES_FIXTURE": "synthetic-host-environment"}), \
                    patch.object(worker, "run_copilot", return_value=response) as copilot, \
                    patch.object(worker, "codex_turn", return_value=(response, False)) as codex:
                card = kanban.card_dir(args)
                kanban.save(card / "worker-settings.json", settings)
                worker.execute(args, "developer", card, card, card, card_links(BODY), Mock())
                worker.execute(args, "reviewer", card, card, card, card_links(BODY), Mock())
            self.assertEqual(copilot.call_args.args[2], "fixture-dev")
            self.assertEqual(copilot.call_args.kwargs["effort"], "max")
            self.assertIsNone(copilot.call_args.kwargs["policy"])
            self.assertEqual(copilot.call_args.kwargs["environment"]["HERMES_FIXTURE"], "synthetic-host-environment")
            self.assertEqual(codex.call_args.args[6], "fixture-review")
            self.assertEqual(codex.call_args.kwargs["effort"], "high")
            self.assertEqual(codex.call_args.args[9], worker.DEFAULT_POLICY)

    def test_done_restores_the_developer_only_for_this_review_run(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "board.sqlite"
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript("""
                    CREATE TABLE tasks (id TEXT, status TEXT, assignee TEXT, current_run_id INTEGER);
                    CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id TEXT, run_id INTEGER,
                                              kind TEXT, payload TEXT, created_at INTEGER);
                    INSERT INTO tasks VALUES ('t_1', 'done', 'reviewer', NULL);
                    INSERT INTO task_events VALUES (1, 't_1', 3, 'completed', NULL, 0);
                """)
            args = SimpleNamespace(card="t_1", worker="reviewer", run_id=2)
            with patch.object(worker, "references_db", return_value=path):
                with self.assertRaisesRegex(WorkflowError, "changed"):
                    worker.restore_implementer(args, "developer", completed=True)
                args.run_id = 3
                worker.restore_implementer(args, "developer", completed=True)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(("done", "developer"), db.execute("SELECT status, assignee FROM tasks").fetchone())
                self.assertEqual(("completed", 3), db.execute(
                    "SELECT kind, run_id FROM task_events ORDER BY id LIMIT 1").fetchone())
