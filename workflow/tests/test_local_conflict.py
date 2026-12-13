# Copyright (c) 2026

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import local_conflict
import project_policy
import role_evidence
from codex_session import WorkflowError
from template_update import INSTALLED_REF, UPSTREAM_KEY, git, revision
from worker_contract import card_links


@unittest.skipUnless(os.environ.get("TEST_HERMES_PROJECT_CLI") == "1", "requires native Hermes")
class LocalConflictTest(unittest.TestCase):
    def setUp(self):
        from hermes_cli import kanban_db, kanban_db_connect

        self.board = kanban_db
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = self.home / "kanban.db"
        self.source = self.home / "kanban-workflow/source"
        self.source.mkdir(parents=True)
        self.remote = self.home / "upstream"
        self.remote.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HERMES_HOME": str(self.home), "HERMES_KANBAN_HOME": str(self.home),
            "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{self.remote.as_uri()}.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://github.com/example/workflow.git",
        }))
        self.db = self.enterContext(kanban_db_connect.connect_closing(db_path=self.database))
        self.enterContext(patch.object(local_conflict, "references_db", return_value=self.database))
        self.enterContext(patch.object(role_evidence, "gh_api", side_effect=self.github))
        settings = self.home / "project"
        settings.mkdir()
        self.policy_file = settings / "repositories.yaml"
        self.policy_file.write_text("operator: fixture-operator\n")
        self.enterContext(patch.object(project_policy, "recorded_repository", return_value=settings))
        for profile in ("developer", "reviewer"):
            directory = self.home / "profiles" / profile
            directory.mkdir(parents=True)
            (directory / "config.yaml").write_text("{}\n")
        git(self.remote, "init", "--bare", "--template=")
        git(self.source, "init", "-b", "main", "--template=")
        self.commit("base")
        git(self.source, "branch", "installed")
        self.earlier = self.commit("earlier upstream")
        self.upstream = self.commit("later upstream")
        git(self.source, "remote", "add", "origin", "https://github.com/example/workflow.git")
        git(self.source, "push", "origin", "main")
        git(self.source, "switch", "installed")
        self.local = self.commit("installed")
        git(self.source, "config", "--local", UPSTREAM_KEY, json.dumps({"source": "refs/heads/main", "remote": "origin"}))
        git(self.source, "update-ref", INSTALLED_REF, self.local)
        git(self.source, "switch", "-c", "reviewed")
        git(self.source, "merge", "--no-commit", self.earlier, check=False)
        self.candidate = self.commit("reviewed reconciliation")
        self.bundle = self.home / "reviewed.bundle"
        git(self.source, "bundle", "create", str(self.bundle), "reviewed")
        git(self.source, "switch", "installed")

        self.incident = "https://github.com/example/project/issues/42"
        self.body = f"## Worker links\n\n- Issue: [Incident]({self.incident})"
        self.parent = self.board.create_task(self.db, title="Prerequisite")
        self.assertTrue(self.board.complete_task(self.db, self.parent, force=True, summary="Precondition satisfied"))
        self.card = self.board.create_task(
            self.db, title="Original handoff", body=self.body, assignee="developer",
            workspace_kind="scratch", completion_contract="local-only", parents=[self.parent],
        )
        self.attachment = self.board.add_attachment(
            self.db, self.card, filename=self.bundle.name, stored_path=str(self.bundle), size=self.bundle.stat().st_size,
        )
        self.checksum = role_evidence.fingerprint(self.bundle)[0]
        self.review_receipt = {"attachment_id": self.attachment, "sha256": self.checksum, "candidate": self.candidate}
        build = self.board.claim_task(self.db, self.card).current_run_id
        self.assertTrue(self.board.request_review(
            self.db, self.card, reviewer="reviewer", summary="Prior candidate", metadata={"pull_requests": []},
            expected_run_id=build,
        ))
        self.review = self.board.claim_review_task(self.db, self.card).current_run_id
        self.assertTrue(self.board.complete_task(
            self.db, self.card, summary="Original independent verdict",
            metadata={"approved_prs": {}, "field_service_local_review": self.review_receipt},
            expected_run_id=self.review,
        ))
        self.log = self.home / "verification.log"
        self.log.write_text("Historical verification\n")
        self.board.add_attachment(
            self.db, self.card, filename=self.log.name, stored_path=str(self.log), size=self.log.stat().st_size,
        )
        self.board.add_comment(self.db, self.card, "reviewer", "Original review evidence")
        self.assertTrue(self.board.archive_task(self.db, self.card))
        self.child = self.board.create_task(
            self.db, title="Explicit downstream hold", assignee="developer", parents=[self.card],
            initial_status="blocked",
        )
        self.assertTrue(self.board.block_task(self.db, self.child, kind="needs_input", reason="Keep the hold"))
        self.alert = self.board.create_task(
            self.db, title="NEEDS YOU: Resolve a Field Service workflow merge", triage=True,
            body=f"Local commit `{self.local}` and incoming commit `{self.upstream}` conflict.",
            created_by="field_service", idempotency_key=f"field-service-merge:{self.local}:{self.upstream}",
            completion_contract="local-only",
        )
        self.issue = {"state": "open", "html_url": self.incident}
        self.comments = [{"id": 73, "user": {"login": "Fixture-Operator", "type": "User"}, "body": (
            f"Continue the existing local attempt.\n\n<!-- hermes-field-service-continue {self.card} {self.alert} "
            f"{self.review} {self.attachment} {self.checksum} {self.candidate} {self.local} {self.upstream} -->"
        )}]
        self.issue_comments = self.comments
        self.followup = "https://github.com/example/project/issues/43"
        self.followup_issue = {"state": "open", "html_url": self.followup, "body": "Recovery gap from #42, priority 3."}
        self.arguments = [
            "continue-local-conflict", self.card, self.alert, "--review-run", str(self.review),
            "--decision", "73", "--bundle", str(self.attachment), "--bundle-sha256", self.checksum,
            "--candidate", self.candidate,
        ]

    def commit(self, content):
        (self.source / "fixture.txt").write_text(content + "\n")
        git(self.source, "add", "fixture.txt")
        git(self.source, "-c", "commit.gpgsign=false", "commit", "-m", content)
        return revision(self.source)

    def github(self, endpoint, *, paginate=False):
        if endpoint == "repos/example/project/issues/42" and not paginate:
            return self.issue
        if endpoint == "repos/example/project/issues/42/comments" and paginate:
            return self.issue_comments
        if endpoint == "repos/example/project/issues/43" and not paginate:
            return self.followup_issue
        if endpoint == "repos/example/project/issues/43/comments" and paginate:
            return self.comments
        self.fail(f"Unexpected GitHub request {endpoint}")

    def authorize_on_followup(self):
        self.issue["state"] = "closed"
        self.issue_comments = [{"id": 58, "body": (
            "The original handoff is settled. The separate archived-continuation defect now has its own scope in #43. "
            "#44 remains deferred."
        )}]
        self.arguments.extend(["--decision-issue", "43"])

    def invoke(self, *, apply=True):
        args = role_evidence.parser().parse_args(self.arguments + (["--apply"] if apply else []))
        return args.handler(args)

    def snapshot(self):
        return {table: [tuple(row) for row in self.db.execute(f"SELECT * FROM {table} ORDER BY rowid")] for table in (
            "tasks", "task_links", "task_runs", "task_events", "task_comments", "task_attachments",
        )}

    def refusal(self, diagnostic):
        before = self.snapshot()
        with self.assertRaisesRegex(WorkflowError, diagnostic):
            self.invoke()
        self.assertEqual(before, self.snapshot())

    def test_concurrent_retry_preserves_evidence_and_dispatches_fresh_independent_review(self):
        from hermes_cli.kanban import kanban_command
        from hermes_cli.kanban_parser import build_parser
        import argparse

        self.authorize_on_followup()
        cli = argparse.ArgumentParser()
        build_parser(cli.add_subparsers())
        before = self.snapshot()
        output = StringIO()
        with redirect_stdout(output):
            result = kanban_command(cli.parse_args(["kanban", "promote", self.card, "--dry-run", "--json"]))
        self.assertNotEqual(0, result)
        self.assertIn("is 'archived'; promote only applies to 'todo' or 'blocked'", json.loads(output.getvalue())["error"])
        self.assertIsNone(self.board.claim_task(self.db, self.card))
        preview = self.invoke(apply=False)
        self.assertEqual("verified", preview["status"])
        self.assertEqual(self.incident, preview["incident_issue"])
        self.assertEqual(self.followup, preview["decision_issue"])
        self.assertEqual(before, self.snapshot())

        barrier = Barrier(2, timeout=15)
        replay = local_conflict.replay

        def replay_together(*args):
            value = replay(*args)
            barrier.wait()
            return value

        def attempt():
            try:
                return self.invoke()["status"]
            except WorkflowError as error:
                return str(error)

        with patch.object(local_conflict, "replay", side_effect=replay_together), \
                patch.object(local_conflict, "board_write", wraps=local_conflict.board_write) as write:
            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(lambda _: attempt(), range(2)))
            write.assert_called_once_with(self.database)
        self.assertCountEqual(outcomes, [
            "ready", "This conflict pair already has a continuation on the original card",
        ])
        self.refusal("already has a continuation")
        after = self.snapshot()
        for table in ("task_links", "task_runs", "task_comments", "task_attachments"):
            self.assertEqual(before[table], after[table], table)
        self.assertEqual(before["task_events"], after["task_events"][:-2])
        self.assertEqual([local_conflict.EVENT, "review_reopened"], [
            event.kind for event in self.board.list_events(self.db, self.card)[-2:]
        ])
        self.assertEqual(self.checksum, role_evidence.fingerprint(self.bundle)[0])
        self.assertEqual("Historical verification\n", self.log.read_text())
        tasks_before = {row[0]: row for row in before["tasks"]}
        tasks_after = {row[0]: row for row in after["tasks"]}
        self.assertEqual(tasks_before.keys(), tasks_after.keys())
        for other in (self.parent, self.child, self.alert):
            self.assertEqual(tasks_before[other], tasks_after[other])
        self.assertEqual("ready", self.board.get_task(self.db, self.card).status)
        self.assertEqual("developer", self.board.get_task(self.db, self.card).assignee)
        self.assertEqual([self.incident, self.followup], card_links(self.board.get_task(self.db, self.card).body)["issues"])
        event = self.board.list_events(self.db, self.card)[-2]
        self.assertEqual(self.incident, event.payload["incident_issue"])
        self.assertEqual(self.followup, event.payload["decision_issue"])
        self.assertEqual("fixture-operator", event.payload["decision_operator"])

        build = self.board.claim_task(self.db, self.card)
        self.assertEqual("developer", build.assignee)
        self.assertGreater(build.current_run_id, self.review)
        self.assertTrue(self.board.request_review(
            self.db, self.card, reviewer="reviewer", summary="Refreshed handoff", expected_run_id=build.current_run_id,
        ))
        fresh = self.board.claim_review_task(self.db, self.card)
        self.assertEqual("reviewer", fresh.assignee)
        self.assertGreater(fresh.current_run_id, build.current_run_id)
        self.assertTrue(self.board.complete_task(self.db, self.card, summary="Fresh verdict", expected_run_id=fresh.current_run_id))
        self.assertEqual("blocked", self.board.get_task(self.db, self.child).status)
        self.assertEqual(before["task_runs"], self.snapshot()["task_runs"][:-2])

    def test_waits_for_incoming_dependency(self):
        parent = self.board.create_task(self.db, title="New prerequisite", initial_status="blocked")
        self.board.link_tasks(self.db, parent, self.card)
        self.assertEqual("todo", self.invoke()["status"])
        self.assertIsNone(self.board.claim_task(self.db, self.card))
        self.assertCountEqual([self.parent, parent], self.board.parent_ids(self.db, self.card))

    def test_refuses_stale_or_settled_disposition(self):
        self.comments.append({"id": 74, "body": "The original handoff remains settled."})
        self.refusal("latest incident disposition")
        self.comments.pop()
        self.issue["state"] = "closed"
        self.refusal("latest incident disposition")

    def test_refuses_unrelated_or_ambiguous_decision_issue(self):
        self.authorize_on_followup()
        self.arguments[-1] = "44"
        self.refusal("closed incident's latest disposition must designate")
        self.arguments[-1] = "43"
        self.issue_comments[0]["body"] += "\n<!-- hermes-field-service-continuation-issue #44 -->"
        self.refusal("closed incident's latest disposition must designate")
        self.issue_comments[0]["body"] = "<!-- hermes-field-service-continuation-issue #43 -->"
        self.followup_issue["body"] = "Follow-up from #142."
        self.refusal("link back to the original incident")

    def test_refuses_an_exact_marker_without_operator_authority(self):
        self.authorize_on_followup()
        comment = self.comments[0]
        for author in ({"login": "another-maintainer", "type": "User"}, {"login": "fixture-operator", "type": "Bot"}):
            with self.subTest(author=author):
                comment["user"] = author
                self.refusal("authorization must come from the configured project operator")
        comment["user"] = {"login": "fixture-operator", "type": "User"}
        comment["performed_via_github_app"] = {"slug": "automation"}
        self.refusal("authorization must come from the configured project operator")
        del comment["performed_via_github_app"]
        self.policy_file.write_text("repositories: {}\n")
        self.refusal("Configure the project's GitHub operator")

    def replace_review_receipt(self, receipt):
        self.db.execute("UPDATE task_runs SET metadata = ? WHERE id = ?", (
            json.dumps({"approved_prs": {}, "field_service_local_review": receipt}), self.review,
        ))

    def test_refuses_unbound_or_mismatched_review_evidence(self):
        self.replace_review_receipt(None)
        self.refusal("independent review receipt must bind")
        for key, value in (("candidate", self.local), ("sha256", "0" * 64), ("attachment_id", self.attachment + 1)):
            with self.subTest(field=key):
                self.replace_review_receipt({**self.review_receipt, key: value})
                self.refusal("independent review receipt must bind")

    def test_refuses_a_bundle_attached_after_the_verdict(self):
        late = self.board.add_attachment(
            self.db, self.card, filename="late.bundle", stored_path=str(self.bundle), size=self.bundle.stat().st_size,
        )
        self.replace_review_receipt({**self.review_receipt, "attachment_id": late})
        self.arguments[self.arguments.index("--bundle") + 1] = str(late)
        self.refusal("attachment event before the verdict")

    def test_refuses_a_followup_superseded_during_replay(self):
        self.authorize_on_followup()
        replay = local_conflict.replay

        def replay_then_supersede(*args):
            previous = replay(*args)
            self.issue_comments.append({"id": 74, "body": "The original incident is settled."})
            return previous

        with patch.object(local_conflict, "replay", side_effect=replay_then_supersede):
            self.refusal("closed incident's latest disposition must designate")

    def test_refuses_stale_source_or_upstream(self):
        git(self.source, "update-ref", INSTALLED_REF, self.candidate)
        self.refusal("current installed source")
        git(self.source, "update-ref", INSTALLED_REF, self.local)
        git(self.source, "push", "--force", "origin", f"{self.earlier}:refs/heads/main")
        self.refusal("current upstream branch")

    def test_refuses_a_current_pair_that_merges_cleanly(self):
        git(self.source, "switch", "main")
        clean = self.commit("installed")
        git(self.source, "push", "origin", "main")
        git(self.source, "switch", "installed")
        self.db.execute(
            "UPDATE tasks SET idempotency_key = ?, body = replace(body, ?, ?) WHERE id = ?",
            (f"field-service-merge:{self.local}:{clean}", self.upstream, clean, self.alert),
        )
        self.comments[0]["body"] = self.comments[0]["body"].replace(self.upstream, clean)
        self.refusal("must still conflict")

    def test_refuses_changed_bundle_and_bad_review_run(self):
        arguments = self.arguments[:]
        self.arguments[self.arguments.index("--review-run") + 1] = str(self.review + 1)
        self.refusal("independent local verdict")
        self.arguments = arguments
        self.bundle.write_bytes(b"synthetic replacement")
        self.refusal("bundle attachment is unavailable or has changed")

    def test_refuses_unrelated_alert_and_pr_release(self):
        self.db.execute("UPDATE tasks SET created_by = 'someone-else' WHERE id = ?", (self.alert,))
        self.refusal("Field Service alert")
        self.db.execute("UPDATE tasks SET created_by = 'field_service' WHERE id = ?", (self.alert,))
        self.board.edit_task(self.db, self.card, body=self.body + (
            "\n- Pull request: [Candidate](https://github.com/example/project/pull/12)"
        ))
        self.refusal("without PR delivery")

    def test_refuses_active_card_and_explicit_hold(self):
        self.db.execute("UPDATE tasks SET claim_lock = 'active' WHERE id = ?", (self.card,))
        self.refusal("without an active claim")
        self.db.execute("UPDATE tasks SET claim_lock = NULL WHERE id = ?", (self.card,))
        self.board.edit_task(self.db, self.card, title="NEEDS YOU: Explicit hold")
        self.refusal("hold or schedule")

    def test_refuses_released_dependent(self):
        self.board.create_task(
            self.db, title="Released downstream work", assignee="developer", parents=[self.card],
        )
        self.board.recompute_ready(self.db)
        self.refusal("retract an already released dependent")
