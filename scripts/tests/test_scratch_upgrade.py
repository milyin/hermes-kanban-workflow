"""Exercise the scratch-only upgrade against an existing board database."""
# Copyright (c) 2026

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from deployment import prepare_board


class ScratchUpgradeTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        home = self.root / ".hermes-local"
        self.metadata = home / "kanban" / "boards" / "default" / "board.json"
        self.metadata.parent.mkdir(parents=True)
        self.before = {
            "archived": False, "name": "Existing board",
            "project_id": "p_local", "default_workdir": str(self.root / "source"),
        }
        self.metadata.write_text(json.dumps(self.before))
        self.database = home / "kanban.db"
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""
                CREATE TABLE tasks (id TEXT, workspace_path TEXT, workspace_kind TEXT, project_id TEXT,
                                    branch_name TEXT, status TEXT, claim_lock TEXT)
            """)
        native = patch("deployment.read_board", side_effect=lambda *args: json.loads(self.metadata.read_text()))
        native.start()
        self.addCleanup(native.stop)

    def card(self, card, status, path=None, claim=None):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO tasks VALUES (?, ?, 'worktree', 'p_local', 'local-branch', ?, ?)",
                       (card, str(path) if path else None, status, claim))

    def test_pending_cards_convert_and_history_is_preserved(self):
        self.card("t_1", "ready", self.root / "source" / ".worktrees" / "t_1")
        self.card("t_2", "done")
        self.assertEqual("default", prepare_board(self.root))
        self.assertEqual("default", prepare_board(self.root))
        with closing(sqlite3.connect(self.database)) as db:
            rows = db.execute("SELECT id, workspace_kind, workspace_path, project_id, branch_name FROM tasks").fetchall()
        self.assertEqual([("t_1", "scratch", None, None, None), ("t_2", "worktree", None, "p_local", "local-branch")], rows)
        self.assertEqual({"archived": False, "name": "Existing board"}, json.loads(self.metadata.read_text()))

    def test_materialized_worktree_blocks_before_any_changes(self):
        checkout = self.root / "source"
        checkout.mkdir()
        (checkout / "in-progress.txt").write_text("preserve")
        self.card("t_1", "ready")
        self.card("t_2", "blocked", checkout)
        with self.assertRaisesRegex(ValueError, "t_2"):
            prepare_board(self.root)
        self.assertEqual(self.before, json.loads(self.metadata.read_text()))
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual([("worktree",), ("worktree",)], db.execute("SELECT workspace_kind FROM tasks").fetchall())
        self.assertEqual("preserve", (checkout / "in-progress.txt").read_text())

    def test_running_card_blocks_conversion(self):
        self.card("t_1", "running", claim="active")
        with self.assertRaisesRegex(ValueError, "active Kanban runs"):
            prepare_board(self.root)
        self.assertEqual(self.before, json.loads(self.metadata.read_text()))
