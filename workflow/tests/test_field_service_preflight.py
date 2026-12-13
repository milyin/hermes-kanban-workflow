# Copyright (c) 2026

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import role_evidence as evidence
from codex_session import WorkflowError


@unittest.skipUnless(os.environ.get("TEST_HERMES_PROJECT_CLI") == "1", "requires native Hermes")
class ArchivedFieldServiceTest(unittest.TestCase):
    issue = "https://github.com/example/project/issues/42"

    def setUp(self):
        from hermes_cli import kanban_db as board, kanban_db_connect

        self.board = board
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HERMES_HOME": str(self.home)}))
        self.database = self.home / "kanban.db"
        self.db = self.enterContext(kanban_db_connect.connect_closing(db_path=self.database))
        self.enterContext(patch.object(evidence, "policy", return_value={"board": "default"}))
        self.enterContext(patch.object(evidence, "references_db", return_value=self.database))
        self.enterContext(patch.object(evidence, "hermes_home", return_value=self.home))

        self.replay = self.home / "replay"
        self.replay.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        base = self.commit("base")
        self.old = self.commit("first upstream")
        self.new = self.commit("changed upstream")
        self.clean = self.commit("base")
        self.git("switch", "--detach", base)
        self.local = self.commit("installed edit")
        self.git("switch", "--detach", base)
        self.unrelated = self.commit("unrelated line of development")
        parent = board.create_task(self.db, title="Prerequisite")
        board.complete_task(self.db, parent, summary="Satisfied", fire_lifecycle_hook=False)
        self.card, self.review = self.archive(parents=[parent])
        board.create_task(self.db, title="Dependent", parents=[self.card])
        self.artifact = self.home / "candidate.bundle"
        self.artifact.write_bytes(b"synthetic reviewed artifact\n")
        self.digest, size = evidence.fingerprint(self.artifact)
        self.attachment = board.add_attachment(self.db, self.card, filename=self.artifact.name,
                                               stored_path=str(self.artifact), size=size)

    def git(self, *args):
        return evidence.git(self.replay, *args)

    def commit(self, contents):
        (self.replay / "workflow.txt").write_text(contents + "\n")
        self.git("add", "workflow.txt")
        self.git("commit", "-m", contents)
        return self.git("rev-parse", "HEAD")

    def archive(self, *, parents=(), metadata=None, author="field_service"):
        board, db = self.board, self.db
        card = board.create_task(
            db, title="Original incident", body=f"## Worker links\n\n- Issue: [Issue #42]({self.issue})",
            assignee="original-developer", created_by=author, workspace_kind="scratch",
            completion_contract="local-only", idempotency_key=f"field-service-merge:{self.local}:{self.old}",
            parents=parents,
        )
        implementation = board.claim_task(db, card).current_run_id
        self.assertTrue(board.request_review(db, card, reviewer="independent-reviewer",
                                             expected_run_id=implementation, summary="Local handoff",
                                             metadata=metadata))
        review = board.claim_review_task(db, card).current_run_id
        self.assertTrue(board.complete_task(db, card, summary="Approved local artifact",
                                            force=True, fire_lifecycle_hook=False))
        self.assertTrue(board.archive_task(db, card))
        return card, review

    def arguments(self, **overrides):
        args = evidence.parser().parse_args([
            "field-service-preflight", self.card, self.issue, str(self.review), self.local, self.new,
            str(self.replay), "--evidence", str(self.attachment), self.digest,
        ])
        vars(args).update(overrides)
        return args

    def snapshot(self):
        board, db, card = self.board, self.db, self.card
        return (board.get_task(db, card), board.list_runs(db, card), board.list_events(db, card),
                board.list_comments(db, card), board.list_attachments(db, card),
                board.parent_ids(db, card), board.child_ids(db, card), self.artifact.read_bytes())

    def test_conflict_preflight_and_concurrent_retry_leave_native_history_intact(self):
        before = self.snapshot()
        self.assertEqual("archived", before[0].status)
        self.assertEqual("Approved local artifact", before[1][-1].summary)
        ok, reason = self.board.promote_task(self.db, self.card, actor="fixture", dry_run=True)
        self.assertFalse(ok)
        self.assertIn("is 'archived'; promote only applies to 'todo' or 'blocked'", reason)
        self.assertFalse(self.board.reopen_review_task(self.db, self.card))

        args = self.arguments()
        first = args.handler(args)
        self.assertEqual("blocked", first["status"])
        self.assertIn("guarded native Archived-to-implementation", first["reason"])
        self.assertEqual({
            "card": self.card, "issue": self.issue, "local": self.local, "previous_upstream": self.old,
            "upstream": self.new, "implementer": "original-developer", "reviewer": "independent-reviewer",
            "review_run": self.review, "evidence": {self.attachment: self.digest},
        }, first["preflight"])
        start = Barrier(2, timeout=10)

        def retry():
            start.wait()
            return args.handler(args)

        with ThreadPoolExecutor(max_workers=2) as executor:
            requests = [executor.submit(retry) for _ in range(2)]
            self.assertEqual([first, first], [request.result() for request in requests])
        self.assertEqual(before, self.snapshot())
        self.assertEqual("", self.git("status", "--porcelain"))

    def test_refuses_stale_unrelated_clean_and_ambiguous_evidence(self):
        before = self.snapshot()
        for overrides, message in (
            ({"review_run": self.review - 1}, "verdict is stale or ambiguous"),
            ({"upstream": self.old}, "changed upstream revision"),
            ({"local": self.old}, "original installed revision"),
            ({"upstream": self.unrelated}, "not a descendant"),
            ({"upstream": self.clean}, "No reproduced Field Service conflict"),
            ({"issue": self.issue.replace("42", "43")}, "original Field Service incident"),
            ({"evidence": [(self.attachment, "0" * 64)]}, "evidence is missing, changed, or ambiguous"),
            ({"evidence": [(self.attachment, self.digest)] * 2}, "evidence is missing, changed, or ambiguous"),
        ):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(WorkflowError, message):
                evidence.field_service_preflight(self.arguments(**overrides))
        self.assertEqual(before, self.snapshot())

    def test_refuses_active_held_ambiguous_owner_and_pr_release(self):
        board, db = self.board, self.db
        active = board.create_task(db, title="Active", assignee="original-developer")
        board.claim_task(db, active)
        with self.assertRaisesRegex(WorkflowError, "settled Archived"):
            evidence.field_service_preflight(self.arguments(card=active))
        # A separate archived incident with PR metadata is ineligible even
        # when its native completion contract is local-only.
        pr_card, pr_review = self.archive(metadata={"pr_url": "https://github.com/example/project/pull/42"})
        with self.assertRaisesRegex(WorkflowError, "PR release work"):
            evidence.field_service_preflight(self.arguments(card=pr_card, review_run=pr_review))
        unrelated, unrelated_review = self.archive(author="fixture-operator")
        with self.assertRaisesRegex(WorkflowError, "original Field Service incident"):
            evidence.field_service_preflight(self.arguments(card=unrelated, review_run=unrelated_review))
        with db:
            db.execute("UPDATE tasks SET assignee = ? WHERE id = ?", ("another-profile", self.card))
        with self.assertRaisesRegex(WorkflowError, "reviewer is ambiguous"):
            evidence.field_service_preflight(self.arguments())
        with db:
            db.execute("UPDATE tasks SET title = ? WHERE id = ?", ("NEEDS YOU: Wait for operator", self.card))
        with self.assertRaisesRegex(WorkflowError, "carries a hold"):
            evidence.field_service_preflight(self.arguments())
