import json
import sqlite3
import unittest

from review_contracts import migrate_contracts


class ReviewContractsTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript('''
            CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, completion_contract TEXT, current_run_id INTEGER, body TEXT);
            CREATE TABLE task_events (task_id TEXT, kind TEXT, payload TEXT, created_at INTEGER);
            INSERT INTO tasks VALUES ('t_a', 'triage', 'example/service', NULL, 'linked draft');
            INSERT INTO tasks VALUES ('t_b', 'blocked', 'https://github.com/example/service/pull/42', NULL, 'evidence');
            INSERT INTO tasks VALUES ('t_c', 'running', 'example/service', 7, 'active');
        ''')

    def test_explicit_migration_preserves_card_and_audits_previous_contract(self):
        self.assertEqual({'t_a': 'example/service'}, migrate_contracts(self.db, ['t_a']))
        self.assertEqual(('triage', 'local-only', 'linked draft'), self.db.execute(
            "SELECT status,completion_contract,body FROM tasks WHERE id='t_a'").fetchone())
        self.assertEqual('example/service', json.loads(self.db.execute('SELECT payload FROM task_events').fetchone()[0])['previous'])
        self.assertEqual({}, migrate_contracts(self.db, ['t_a']))
        self.assertEqual(1, self.db.execute('SELECT count(*) FROM task_events').fetchone()[0])

    def test_live_run_refuses_entire_batch(self):
        with self.assertRaisesRegex(ValueError, 'active'):
            migrate_contracts(self.db, ['t_b', 't_c'])
        self.assertEqual('https://github.com/example/service/pull/42', self.db.execute(
            "SELECT completion_contract FROM tasks WHERE id='t_b'").fetchone()[0])
        self.assertEqual(0, self.db.execute('SELECT count(*) FROM task_events').fetchone()[0])
