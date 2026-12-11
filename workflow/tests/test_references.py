import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import kanban
from codex_session import WorkflowError
from references import add_references, reference_url, remove_legacy_pr_entries, write_references


URL = "https://github.com/example/project/pull/42"
CARD = "t_a1"


class ReferenceWritebackTest(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.directory = Path(area.name)
        self.database = self.directory / "board.db"
        self.db = sqlite3.connect(self.database)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE tasks (id TEXT PRIMARY KEY, body TEXT, status TEXT, assignee TEXT, current_run_id INTEGER);
            CREATE TABLE task_events (task_id TEXT, kind TEXT, payload TEXT, created_at INTEGER, run_id INTEGER);
            CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, status TEXT, profile TEXT);
            INSERT INTO tasks VALUES ('t_a1', 'Task text', 'running', 'builder', 42);
            INSERT INTO tasks VALUES ('t_a2', 'Other task', 'running', 'builder', 42);
            INSERT INTO task_runs VALUES (42, 't_a1', 'running', 'builder');
        """)
        self.args = SimpleNamespace(card=CARD, board="project", run_id=42)
        self.handoff = {"status": "ready", "metadata": {
            "pr_url": URL, "head_sha": "a" * 40, "published_head_sha": "a" * 40,
        }}

    def body(self, card=CARD):
        return self.db.execute("SELECT body FROM tasks WHERE id = ?", (card,)).fetchone()[0]

    def test_creates_references_even_if_generic_worker_edit_is_denied(self):
        with patch.object(kanban, "references_db", return_value=self.database), \
                patch.object(kanban, "command", side_effect=WorkflowError("Generic edit denied")) as generic:
            result = kanban.writeback_references(self.args, self.handoff, initial=True)
        self.assertEqual(result["references_writeback"]["status"], "verified")
        self.assertEqual(self.body(), f"Task text\n\n## References\n\n- <{URL}>\n")
        self.assertEqual(self.body("t_a2"), "Other task")
        generic.assert_not_called()

    def test_a_review_claim_cannot_write_back_implementation_links(self):
        self.db.execute("INSERT INTO task_events VALUES (?, 'claimed', ?, 1, 42)",
                        (CARD, json.dumps({"source_status": "review"})))
        self.db.commit()
        with self.assertRaisesRegex(WorkflowError, "active card run is a review"):
            write_references(self.database, CARD, [URL], running_run_id=42)
        self.assertEqual("Task text", self.body())

    def test_existing_references_and_retry_preserve_concurrent_edits(self):
        existing = "Task text\nmodel: gpt-test\n\n## References\n\n- `./workflow/session.sh t_a1`\n\n## Follow-up\n"
        self.db.execute("UPDATE tasks SET body = ? WHERE id = ?", (existing, CARD))
        self.db.commit()
        write_references(self.database, CARD, [URL], running_run_id=42)
        operator_edit = self.body().replace("Task text", "Updated by operator") + "\nNew note"
        self.db.execute("UPDATE tasks SET body = ?, status = 'done' WHERE id = ?", (operator_edit, CARD))
        self.db.commit()
        write_references(self.database, CARD, [URL])
        self.assertEqual(self.body(), operator_edit)
        self.assertEqual(self.body().count(URL), 1)
        self.assertIn("./workflow/session.sh t_a1", self.body())
        self.assertLess(self.body().index(URL), self.body().index("## Follow-up"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM task_events").fetchone()[0], 1)

    def test_failed_writeback_is_durable_and_retry_needs_no_codex_or_repository(self):
        path = self.directory / "runs" / "42" / "result.json"
        with patch.object(kanban, "references_db", return_value=self.directory / "missing.db"):
            result = kanban.writeback_references(self.args, self.handoff, initial=True)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["metadata"], self.handoff["metadata"])
        self.assertEqual(result["references_writeback"]["status"], "failed")
        self.assertIn("references t_a1 42 --board project", result["references_writeback"]["retry_command"])
        kanban.save(path, result)
        output = io.StringIO()
        with patch.object(kanban, "card_dir", return_value=self.directory), \
                patch.object(kanban, "references_db", return_value=self.database), \
                contextlib.redirect_stdout(output):
            kanban.cmd_references(self.args)
        retried = json.loads(output.getvalue())
        self.assertEqual(retried, kanban.load(path))
        self.assertEqual(retried["references_writeback"]["status"], "verified")

    def test_speculative_pr_and_stale_run_cannot_write(self):
        blocked = {**self.handoff, "status": "blocked"}
        self.assertEqual(kanban.writeback_references(self.args, blocked, initial=True), blocked)
        self.handoff["metadata"]["head_sha"] = "b" * 40
        self.assertNotIn("references_writeback", kanban.writeback_references(self.args, self.handoff, initial=True))
        with self.assertRaisesRegex(WorkflowError, "different Kanban run"):
            write_references(self.database, CARD, [URL], running_run_id=43)
        self.assertEqual(self.body(), "Task text")

    def test_active_writeback_requires_the_run_to_belong_to_the_current_assignee(self):
        self.db.execute("UPDATE tasks SET assignee = 'unrelated-worker' WHERE id = ?", (CARD,))
        self.db.commit()
        with self.assertRaisesRegex(WorkflowError, "different Kanban run"):
            write_references(self.database, CARD, [URL], running_run_id=42)
        self.assertEqual(self.body(), "Task text")

    def test_link_comparison_normalizes_existing_links_and_ignores_code(self):
        body = "## rEfErEnCeS\r\n\r\n- [PR](https://github.com/Example/Project/pull/42/)\r\n"
        self.assertEqual(add_references(body, [URL]), body)
        self.assertEqual(reference_url("https://github.com/Example/Project/pull/42/"), URL)
        code = f"## References\n\n```\n- <{URL}>\n```\n"
        self.assertIn(f"- <{URL}>\n\n```", add_references(code, [URL]))

    def test_unclosed_fence_does_not_hide_or_duplicate_new_references(self):
        original = "Task text\n\n```\nunfinished example"
        result = add_references(original, [URL])
        self.assertLess(result.index(URL), result.index("```"))
        self.assertEqual(add_references(result, [URL]), result)

    def test_removal_only_touches_managed_bullets_under_references(self):
        body = (
            f"## References\r\n\r\n- <{URL}>\r\n- [Operator note]({URL})\r\n"
            f"```\r\n- <{URL}>\r\n```\r\n\r\n## Notes\r\n- <{URL}>\r\n"
        )
        self.assertEqual(remove_legacy_pr_entries(body, {URL}), body.replace(f"- <{URL}>\r\n", "", 1))


if __name__ == "__main__":
    unittest.main()
