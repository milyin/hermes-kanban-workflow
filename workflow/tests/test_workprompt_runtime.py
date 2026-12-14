# Copyright (c) 2026

from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

WORKFLOW = Path(__file__).resolve().parents[1]
SCRIPTS = WORKFLOW.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(WORKFLOW))

import role_evidence
import role_plugin
import roles
import kanban
from evidence_only import REQUEST_FILE
from codex_session import WorkflowError
from runtime_packages import deploy, prepare
import workprompts


@unittest.skipUnless(os.environ.get("TEST_HERMES_PROJECT_CLI") == "1", "requires native Hermes")
class KanbanConflictReopenTest(unittest.TestCase):
    def test_project_alert_reaches_coordinator_without_changing_the_card(self):
        from gateway.kanban_watchers_notifier import TERMINAL_KINDS
        from hermes_cli import kanban_db as board, kanban_db_connect

        def action(*arguments):
            return roles.perform(roles.parser().parse_args(arguments))

        with tempfile.TemporaryDirectory() as area:
            home = Path(area)
            path = home / "kanban.db"
            with kanban_db_connect.connect_closing(db_path=path) as connection, \
                    patch.object(roles, "hermes_home", return_value=home), \
                    patch.object(roles, "policy", return_value={"board": "default"}), \
                    patch.object(roles, "references_db", return_value=path):
                card = board.create_task(connection, title="Synthetic review retry", assignee="release-audit")
                self.assertTrue(board.block_task(connection, card, reason="Synthetic recovery needed"))
                for _ in range(2):
                    action("--profile", "release-audit", "alert", card, "Route the review retry")
                alert, = action("attention")["alerts"]
                self.assertEqual((card, "blocked", "release-audit", "COORDINATOR ATTENTION: Route the review retry"),
                                 (alert["card"], alert["lane"], alert["actor"], alert["message"]))
                note, = board.list_comments(connection, card)
                self.assertEqual(alert["message"], note.body)
                events = board.list_events(connection, card)
                self.assertNotIn("coordinator_attention", TERMINAL_KINDS)
                self.assertEqual(1, sum(event.kind == "blocked" for event in events))
                task = board.get_task(connection, card)
                self.assertEqual(("Synthetic review retry", "blocked", "release-audit"),
                                 (task.title, task.status, task.assignee))

                action("--profile", "flow-owner", "acknowledge-attention", card, str(alert["event_id"]))
                self.assertEqual([], action("attention")["alerts"])
                self.assertEqual("blocked", board.get_task(connection, card).status)
                action("--profile", "flow-owner", "escalate", card, "Approve the fixture access",
                       "The project has no access to the fixture", "Resume the independent review")
                task = board.get_task(connection, card)
                self.assertEqual((roles.MARKER + "Synthetic review retry", "blocked"), (task.title, task.status))
                self.assertIn("Resume the independent review", board.list_comments(connection, card)[-1].body)

    def test_repeated_card_creation_keeps_one_card_and_preserves_its_hold(self):
        import argparse
        from contextlib import redirect_stdout
        from io import StringIO

        from gateway.kanban_watchers_dispatcher import _KanbanDispatcher, _resolve_dispatcher_settings
        from hermes_cli import kanban_db as board, kanban_db_connect, kanban_db_dispatch as native
        from hermes_cli.kanban import kanban_command
        from hermes_cli.kanban_parser import build_parser

        cli = argparse.ArgumentParser()
        build_parser(cli.add_subparsers())

        def native_command(*arguments):
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(0, kanban_command(cli.parse_args(["kanban", "--board", "default", *arguments])))
            return output.getvalue()

        with tempfile.TemporaryDirectory() as area, patch.dict(os.environ, {"HERMES_HOME": area}):
            db_path = Path(area) / "kanban.db"
            body = "## Worker links\n\n- Issue: [Issue #42](https://github.com/example/project/issues/42)"
            args = roles.parser().parse_args(["--profile", "coordinator", "create", "Fixture issue",
                                             "--key", "example/project#42", "--body", body])
            with kanban_db_connect.connect_closing(db_path=db_path) as connection, \
                    patch.object(roles, "policy", return_value={"board": "default"}), \
                    patch.object(roles, "kanban", side_effect=native_command), \
                    patch.object(roles, "hermes_home", return_value=Path(area)), \
                    patch.object(roles, "references_db", return_value=db_path):
                card = roles.create(args)["id"]
                escalation = roles.parser().parse_args(["--profile", "coordinator", "escalate", card,
                                                       "Confirm fixture scope", "Keep the card", "Resume after reply"])
                self.assertTrue(roles.escalate(escalation)["held"])
                args.title = "Renamed fixture issue"
                gateway = _KanbanDispatcher(board, _resolve_dispatcher_settings({}, board))
                with patch.object(native, "_profile_exists_fn", return_value=lambda _: True), \
                        patch.object(native, "_default_spawn", return_value=None) as launch:
                    for _ in range(2):
                        retried = roles.create(args)
                        self.assertEqual(card, retried["id"])
                        self.assertEqual("blocked", retried["status"])
                        self.assertTrue(retried["title"].startswith(roles.MARKER))
                        gateway.tick_once_for_board("default")
                    launch.assert_not_called()
                self.assertEqual(1, connection.execute(
                    "SELECT count(*) FROM tasks WHERE idempotency_key = ?", (args.key,),
                ).fetchone()[0])

    def test_upgrade_preserves_legacy_escalations_before_enabling_dispatch(self):
        import install
        from gateway.kanban_watchers_dispatcher import _KanbanDispatcher, _resolve_dispatcher_settings
        from hermes_cli import kanban_db as board, kanban_db_connect, kanban_db_dispatch as native

        with tempfile.TemporaryDirectory() as area, patch.dict(os.environ, {"HERMES_HOME": area}):
            home = Path(area)
            path = home / "kanban.db"
            gateway = _KanbanDispatcher(board, _resolve_dispatcher_settings({}, board))
            board.create_board("other")
            with kanban_db_connect.connect_closing(db_path=path) as connection, \
                    kanban_db_connect.connect_closing(board="other") as other:
                parent = board.create_task(connection, title="Prerequisite", initial_status="blocked")
                self.assertTrue(board.block_task(connection, parent, kind="needs_input"))
                legacy = board.create_task(connection, title="Legacy issue", assignee="developer", parents=[parent])
                other_parent = board.create_task(other, title="Other prerequisite", initial_status="blocked")
                self.assertTrue(board.block_task(other, other_parent, kind="needs_input"))
                other_legacy = board.create_task(other, title="Other legacy issue", assignee="developer",
                                                 parents=[other_parent])
                review = board.create_task(connection, title="Legacy review", assignee="developer")
                self.assertTrue(board.request_review(connection, review, reviewer="reviewer", summary="Synthetic"))
                triage = board.create_task(connection, title="Triage hold", assignee="developer", triage=True)
                sticky = board.create_task(connection, title="Existing native hold", assignee="developer")
                self.assertTrue(board.block_task(connection, sticky, kind="needs_input", reason="Existing question"))
                # The old escalation command added a title marker and comment in these lanes.
                message = "NEEDS YOU: Confirm the fixture choice\n\nRecommendation: Keep the draft\n\nAfter your reply: Resume"
                for card in (legacy, review, triage, sticky):
                    task = board.get_task(connection, card)
                    self.assertTrue(board.edit_task(connection, card, title=roles.MARKER + task.title))
                    board.add_comment(connection, card, "coordinator", message)
                self.assertTrue(board.edit_task(other, other_legacy, title=roles.MARKER + "Other legacy issue"))
                board.add_comment(other, other_legacy, "coordinator", message)
                self.assertEqual("todo", board.get_task(connection, legacy).status)
                self.assertEqual("todo", board.get_task(other, other_legacy).status)
                states = {"kanban.auto_decompose": "true", "kanban.review_dispatch": "false",
                          "kanban.dispatch_in_gateway": "false"}

                def probe(_, *command):
                    if command == ("hermes", "-p", "default", "kanban", "boards", "list", "--json"):
                        return json.dumps(board.list_boards(include_archived=False))
                    action, key, value = command[-3:]
                    if action == "get":
                        return states[key]
                    if key == "kanban.dispatch_in_gateway":
                        self.assertEqual("blocked", board.get_task(connection, legacy).status)
                        self.assertEqual("blocked", board.get_task(connection, review).status)
                        self.assertEqual("blocked", board.get_task(other, other_legacy).status)
                    states[key] = value

                def block_events(card, db=connection):
                    return db.execute(
                        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'blocked' ORDER BY id", (card,),
                    ).fetchall()

                previous_sticky = block_events(sticky)
                with patch.object(install, "probe", side_effect=probe):
                    install.configure_native_dispatch({}, home)
                    first = block_events(legacy)
                    other_first = block_events(other_legacy, other)
                    self.assertEqual(1, len(first))
                    self.assertEqual(1, len(other_first))
                    install.configure_native_dispatch({}, home)
                    self.assertEqual(first, block_events(legacy))
                    self.assertEqual(other_first, block_events(other_legacy, other))
                self.assertEqual(previous_sticky, block_events(sticky))
                self.assertEqual("triage", board.get_task(connection, triage).status)
                self.assertEqual(message, connection.execute(
                    "SELECT body FROM task_comments WHERE task_id = ?", (legacy,),
                ).fetchone()[0])
                self.assertTrue(board.complete_task(connection, parent, force=True, summary="Prerequisite satisfied"))
                self.assertTrue(board.complete_task(other, other_parent, force=True, summary="Prerequisite satisfied"))
                with patch.object(native, "_profile_exists_fn", return_value=lambda _: True), \
                        patch.object(native, "_default_spawn", return_value=None) as launch:
                    gateway.tick_once()
                    gateway.tick_once()
                    launch.assert_not_called()
                    self.assertTrue(board.unblock_task(connection, legacy))
                    self.assertTrue(board.unblock_task(connection, review))
                    self.assertTrue(board.unblock_task(other, other_legacy))
                    gateway.tick_once()
                    gateway.tick_once()
                    self.assertCountEqual(
                        [(legacy, "developer"), (review, "reviewer"), (other_legacy, "developer")],
                        [(call.args[0].id, call.args[0].assignee) for call in launch.call_args_list],
                    )

    def test_upgrade_reports_active_legacy_holds_without_enabling_dispatch(self):
        import install
        from hermes_cli import kanban_db as board, kanban_db_connect

        with tempfile.TemporaryDirectory() as area, patch.dict(os.environ, {"HERMES_HOME": area}):
            home = Path(area)
            board.create_board("other")
            with kanban_db_connect.connect_closing(board="other") as connection:
                ready = board.create_task(connection, title="NEEDS YOU: Settled card", assignee="developer")
                active = board.create_task(connection, title="NEEDS YOU: Active card", assignee="developer")
                self.assertIsNotNone(board.claim_task(connection, active))
                listed = json.dumps(board.list_boards(include_archived=False))
                with patch.object(install, "probe", side_effect=["false"] * 3 + [listed]) as probe:
                    with self.assertRaisesRegex(ValueError, "board 'other'.*settle the active runs.*" + active):
                        install.configure_native_dispatch({}, home)
                self.assertEqual(["get"] * 3 + ["boards"], [call.args[-3] for call in probe.call_args_list])
                self.assertEqual("ready", board.get_task(connection, ready).status)
                self.assertEqual("running", board.get_task(connection, active).status)

    def test_escalation_holds_each_dispatchable_lane_until_explicit_release(self):
        from gateway.kanban_watchers_dispatcher import _KanbanDispatcher, _resolve_dispatcher_settings
        from hermes_cli import kanban_db as board, kanban_db_connect, kanban_db_dispatch as native

        with tempfile.TemporaryDirectory() as area, patch.dict(os.environ, {"HERMES_HOME": area}):
            path = Path(area) / "kanban.db"
            gateway = _KanbanDispatcher(board, _resolve_dispatcher_settings({}, board))
            with kanban_db_connect.connect_closing(db_path=path) as connection:
                parent = board.create_task(connection, title="Prerequisite", initial_status="blocked")
                self.assertTrue(board.block_task(connection, parent, kind="needs_input"))
                cards = {
                    "todo": board.create_task(connection, title="Dependent", assignee="developer", parents=[parent]),
                    "ready": board.create_task(connection, title="Ready", assignee="developer"),
                    "scheduled": board.create_task(connection, title="Scheduled", assignee="developer"),
                    "review": board.create_task(connection, title="Review", assignee="developer"),
                    "triage": board.create_task(connection, title="Triage", assignee="developer", triage=True),
                }
                self.assertTrue(board.schedule_task(connection, cards["scheduled"], until="2020-01-01T00:00:00Z"))
                self.assertTrue(board.request_review(connection, cards["review"], reviewer="reviewer", summary="Synthetic"))
                spawned = []

                def launch(task, *_):
                    spawned.append((task.id, task.assignee))

                with patch.object(roles, "policy", return_value={"board": "default"}), \
                        patch.object(roles, "references_db", return_value=path), \
                        patch.object(native, "_profile_exists_fn", return_value=lambda _: True), \
                        patch.object(native, "_default_spawn", side_effect=launch):
                    for lane, card in cards.items():
                        self.assertEqual(lane, board.get_task(connection, card).status)
                        args = SimpleNamespace(action="escalate", card=card, profile="coordinator",
                                               question="Confirm the plan", recommendation="Keep the draft",
                                               after_reply="Resume the existing work")
                        self.assertTrue(roles.escalate(args)["held"])
                        roles.escalate(args)
                        updated = board.get_task(connection, card)
                        self.assertTrue(updated.title.startswith(roles.MARKER))
                        self.assertEqual("triage" if lane == "triage" else "blocked", updated.status)
                        self.assertEqual(1, connection.execute(
                            "SELECT count(*) FROM task_comments WHERE task_id = ?", (card,),
                        ).fetchone()[0])
                    self.assertTrue(board.complete_task(connection, parent, force=True, summary="Prerequisite satisfied"))
                    for _ in range(2):
                        gateway.tick_once_for_board("default")
                    self.assertEqual([], spawned)

                    for lane in ["todo", "ready", "scheduled", "review"]:
                        self.assertTrue(board.unblock_task(connection, cards[lane]))
                    gateway.tick_once_for_board("default")
                    self.assertCountEqual(
                        [(cards[lane], "reviewer" if lane == "review" else "developer")
                         for lane in ("todo", "ready", "scheduled", "review")], spawned,
                    )
                    self.assertEqual("triage", board.get_task(connection, cards["triage"]).status)

    def test_stack_recovery_exposes_only_the_developer_queue_to_gateway_ticks(self):
        from gateway.kanban_watchers_dispatcher import _KanbanDispatcher, _resolve_dispatcher_settings
        from hermes_cli import kanban_db as board, kanban_db_connect, kanban_db_dispatch as native

        with tempfile.TemporaryDirectory() as area, patch.dict(os.environ, {"HERMES_HOME": area}):
            path = Path(area) / "kanban.db"
            gateway = _KanbanDispatcher(board, _resolve_dispatcher_settings({}, board))
            with kanban_db_connect.connect_closing(db_path=path) as connection:
                card = board.create_task(connection, title="Stacked draft", assignee="developer")
                run = board.claim_task(connection, card).current_run_id
                metadata = {"pull_requests": [{"stack_parent": "t_a", "target": "main"}]}
                self.assertTrue(board.request_review(connection, card, reviewer="reviewer",
                                                     expected_run_id=run, metadata=metadata))
                review = board.claim_review_task(connection, card).current_run_id
                self.assertTrue(board.block_task(connection, card, expected_run_id=review,
                                                 reason=role_evidence.STACK_REVIEW_ACCEPTED))
                snapshot = {"task": {"status": "blocked", "assignee": "reviewer"}, "events": [],
                            "runs": [{"id": run, "outcome": "review_requested", "profile": "developer",
                                      "metadata": metadata},
                                     {"id": review, "outcome": "blocked", "profile": "reviewer",
                                      "summary": role_evidence.STACK_REVIEW_ACCEPTED}]}
                launched = []

                def launch(task, *_):
                    launched.append(task.assignee)

                @contextmanager
                def tick_at_boundary(database):
                    gateway.tick_once_for_board("default")
                    self.assertEqual([], launched)
                    with kanban.board_write(database) as db:
                        yield db
                        # A separate native connection reads the old parked state until commit.
                        self.assertEqual("blocked", board.get_task(connection, card).status)
                    gateway.tick_once_for_board("default")

                def tick_after_legacy_unblock(*_):
                    board.unblock_task(connection, card)
                    gateway.tick_once_for_board("default")

                with patch.object(role_evidence, "policy", return_value={"board": "default"}), \
                        patch.object(role_evidence, "show", return_value=snapshot), \
                        patch.object(role_evidence, "references_db", return_value=path), \
                        patch.object(role_evidence, "board_write", tick_at_boundary), \
                        patch.object(role_evidence, "kanban", side_effect=tick_after_legacy_unblock) as legacy, \
                        patch.object(kanban, "verified_stack_base"), \
                        patch.object(native, "_profile_exists_fn", return_value=lambda _: True), \
                        patch.object(native, "_default_spawn", side_effect=launch):
                    connection.execute("UPDATE tasks SET title = ? WHERE id = ?", (roles.MARKER + "Fixture hold", card))
                    with self.assertRaisesRegex(roles.WorkflowError, "explicitly held"):
                        role_evidence.resume_stack(SimpleNamespace(card=card))
                    connection.execute("UPDATE tasks SET title = 'Stacked draft' WHERE id = ?", (card,))
                    result = role_evidence.resume_stack(SimpleNamespace(card=card))
                legacy.assert_not_called()
                self.assertEqual(("ready", "developer"), (result["status"], result["assignee"]))
                self.assertEqual(["developer"], launched)
                self.assertEqual("developer", board.latest_run(connection, card).profile)

    def test_native_dispatch_keeps_active_pr_guard_with_evidence_request(self):
        from hermes_cli import kanban_db as board, kanban_db_connect
        from hermes_cli import kanban_db_dispatch as dispatcher

        with tempfile.TemporaryDirectory() as area, patch.dict(os.environ, {"HERMES_HOME": area}):
            home = Path(area)
            with kanban_db_connect.connect_closing(db_path=home / "kanban.db") as connection:
                workspace = str(home / "card-worktree")
                card = board.create_task(connection, title="Test a draft", assignee="build-local",
                                         workspace_kind="scratch", workspace_path=workspace)
                run = board.claim_task(connection, card).current_run_id
                self.assertTrue(board.block_task(connection, card, kind="capability", expected_run_id=run))
                board.add_comment(connection, card, "operator", "https://github.com/example/project/pull/42")
                self.assertTrue(board.unblock_task(connection, card))
                workspace = board.get_task(connection, card).workspace_path
                self.assertEqual("active_pr", dispatcher.check_respawn_guard(connection, card))
                receipt = home / "kanban-workflow" / "cards" / "default" / card / REQUEST_FILE
                data = {"card": card, "board": "default", "after_run": run, "workspace": workspace,
                        "url": "https://github.com/example/project/pull/42", "head": "a" * 40,
                        "components": [{"mode": "read_only"}]}
                kanban.save(receipt, data)
                with patch.object(dispatcher, "_profile_exists_fn", return_value=lambda _: True):
                    ordinary = dispatcher.dispatch_once(connection, dry_run=True, max_spawn=1, board="default")
                    self.assertEqual([(card, "active_pr")], ordinary.respawn_guarded)
                    self.assertFalse(ordinary.spawned)

    def test_requeues_session_restart_without_editing_the_original_specification(self):
        from hermes_cli import kanban_db as board, kanban_db_connect

        with tempfile.TemporaryDirectory() as area, patch.dict(os.environ, {"HERMES_HOME": area}):
            path = Path(area) / "kanban.db"
            with kanban_db_connect.connect_closing(db_path=path) as connection:
                for lane in ("blocked", "triage"):
                    with self.subTest(lane=lane):
                        card = board.create_task(connection, title="Preserve title", body="Preserve specification",
                                                 assignee="build-local")
                        run = board.claim_task(connection, card).current_run_id
                        self.assertTrue(board.block_task(connection, card, kind="capability", expected_run_id=run))
                        if lane == "triage":
                            connection.execute("UPDATE tasks SET status = 'triage' WHERE id = ?", (card,))
                            board.add_comment(connection, card, "operator", "https://github.com/example/project/pull/42")
                        args = {"card": card, "run_id": run, "thread_id": "old", "database": str(path),
                                "profile": "build-local", "outcome": "blocked", "first_request": True, "reason": "Saved conversation is unreadable."}
                        result = role_plugin.requeue_session_restart(args)
                        self.assertEqual("restart", result["codex_session"])
                        self.assertIn(result["status"], {"ready", "todo"})
                        self.assertEqual("active_pr" if lane == "triage" else None, result.get("dispatch_hold"))
                        task = board.get_task(connection, card)
                        self.assertEqual(("Preserve title", "Preserve specification", "build-local"),
                                         (task.title, task.body, task.assignee))
                        self.assertEqual("blocked", board.latest_run(connection, card).outcome)

    def test_completed_review_returns_to_implementer_and_invalidates_dependents(self):
        from hermes_cli import kanban_db as board, kanban_db_connect

        with tempfile.TemporaryDirectory() as area:
            environment = patch.dict(os.environ, {"HERMES_HOME": area, "HERMES_ENABLE_PROJECT_PLUGINS": "0"})
            environment.start()
            self.addCleanup(environment.stop)
            path = Path(area) / "kanban.db"
            with kanban_db_connect.connect_closing(db_path=path) as connection:
                parent = board.create_task(connection, title="Generator change", assignee="build-local")
                self.assertTrue(board.request_review(connection, parent, reviewer="review-local", summary="Draft tested"))
                review_run = board.claim_review_task(connection, parent)
                self.assertEqual((True, "build-local"), board.request_changes(
                    connection, parent, reason="Cover the missing case", expected_run_id=review_run.current_run_id,
                ))
                self.assertEqual("build-local", board.get_task(connection, parent).assignee)
                self.assertTrue(board.request_review(connection, parent, reviewer="review-local", summary="Case added"))
                self.assertTrue(board.complete_task(connection, parent, result="Accepted"))
                completion = next(event for event in board.list_events(connection, parent) if event.kind == "completed")
                child = board.create_task(connection, title="Consumer change", parents=[parent])
                self.assertTrue(board.complete_task(connection, child, result="Accepted"))
                pin = {"pr": "example/project#42", "review_run_id": completion.run_id}
                board._append_event(connection, parent, "pr_rework_pending", pin)
                receipt = {"card": parent, "review_run_id": completion.run_id, "implementer": "build-local",
                           "database": str(path), "reason": "Resolve conflict in example/project#42",
                           "body": board.get_task(connection, parent).body, "pin": pin, "review_decision": None}

            self.assertEqual("ready", role_plugin.reopen_reviewed_card(receipt)["status"])
            with kanban_db_connect.connect_closing(db_path=path) as connection:
                task = board.get_task(connection, parent)
                self.assertEqual(("ready", "build-local", None), (task.status, task.assignee, task.completed_at))
                self.assertEqual("todo", board.get_task(connection, child).status)
                self.assertEqual(receipt["reason"], board.list_comments(connection, parent)[-1].body)
                self.assertIn("review_reopened", [event.kind for event in board.list_events(connection, parent)])
            with self.assertRaisesRegex(ValueError, "changed"):
                role_plugin.reopen_reviewed_card(receipt)

    def test_release_rework_fences_native_claim_and_requires_fresh_approval(self):
        from dataclasses import asdict

        from hermes_cli import kanban_db as board, kanban_db_connect
        from hermes_cli.kanban_db_dispatch import check_respawn_guard

        url = "https://github.com/example/project/pull/42"
        head, revised = "a" * 40, "b" * 40
        body = f"## Worker links\n\n- Pull request: [PR #42]({url})\n"
        manifest = {"board": "default", "operator": "maintainer", "repositories": [
            {"url": "example/project", "final_branch": "main", "approvers": ["maintainer"], "required_checks": []},
        ]}

        def approval(review_id, commit, login="maintainer"):
            return {"id": review_id, "commit_id": commit, "user": {"type": "User", "login": login},
                    "state": "APPROVED", "submitted_at": "2026-01-01T10:00:00Z"}

        for scenario in ("approved", "draft", "dismissed", "partial", "permission", "unverified", "concurrent", "stale decision"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as area, patch.dict(os.environ, {
                "HERMES_HOME": area, "HERMES_ENABLE_PROJECT_PLUGINS": "0",
            }), kanban_db_connect.connect_closing(db_path=Path(area) / "kanban.db") as conn:
                path = Path(area) / "kanban.db"
                (path.parent / "kanban-workflow").mkdir()
                card = board.create_task(conn, title="Fixture release", body=body, assignee="build-local",
                                         workspace_kind="scratch", completion_contract="local-only")

                def review_current(commit):
                    impl = board.claim_task(conn, card, expect_assignee="build-local")
                    self.assertIsNotNone(impl)
                    metadata = {"pull_requests": [{"pr_url": url, "head_sha": commit, "base_branch": "main"}]}
                    self.assertTrue(board.request_review(conn, card, reviewer="qa-local", metadata=metadata,
                                                         expected_run_id=impl.current_run_id))
                    reviewer = board.claim_review_task(conn, card, expect_assignee="qa-local")
                    self.assertIsNotNone(reviewer)
                    review_id = reviewer.current_run_id
                    self.assertTrue(board.complete_task(conn, card, summary="Fixture checked", expected_run_id=review_id,
                                                        metadata={"approved_prs": {url: commit}}))
                    return review_id

                original_review = review_current(head)
                pr = {"url": url, "headRefOid": head, "headRefName": "fixture", "baseRefName": "main", "state": "OPEN",
                      "isDraft": scenario == "draft", "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
                      "statusCheckRollup": [], "author": {"login": "fixture-app"}}
                reviews = [approval(1, head)]
                if scenario == "draft":
                    reviews.append(approval(2, head, login="another-reviewer"))
                if scenario == "dismissed":
                    reviews[0]["state"] = "DISMISSED"
                writes = []
                failure = scenario
                verifying_rework = True

                def show(_):
                    return {"task": asdict(board.get_task(conn, card)),
                            "events": [asdict(event) for event in board.list_events(conn, card)],
                            "runs": [asdict(run) for run in board.list_runs(conn, card)]}

                def before_dispatch():
                    if verifying_rework:
                        self.assertEqual("done", board.get_task(conn, card).status)
                        self.assertIsNone(board.claim_task(conn, card, expect_assignee="build-local"))

                def live(_):
                    before_dispatch()
                    approved = failure == "stale decision" or any(review["state"] == "APPROVED" for review in reviews)
                    decision = "APPROVED" if approved else None
                    return "example/project", "42", {**pr, "reviewDecision": decision}

                def list_reviews(endpoint, *, paginate):
                    before_dispatch()
                    self.assertEqual(("repos/example/project/pulls/42/reviews", True), (endpoint, paginate))
                    return [review.copy() for review in reviews]

                def write(argv, *, cwd, env):
                    before_dispatch()
                    if argv[1] == "api":
                        writes.append("dismiss")
                        self.assertIn("repos/example/project/pulls/42/reviews/1/dismissals", argv)
                        self.assertIn("PUT", argv)
                        self.assertTrue(any(value.startswith("message=") and card in value and head in value
                                            for value in argv))
                        if failure == "permission":
                            raise WorkflowError(f"gh: HTTP 403 at {url}")
                        if failure != "unverified":
                            reviews[0]["state"] = "DISMISSED"
                        if failure == "concurrent":
                            pr["headRefOid"] = revised
                            reviews.append(approval(2, revised))
                        return
                    self.assertEqual(["gh", "pr", "ready", "42", "--repo", "example/project", "--undo"], argv)
                    writes.append("draft")
                    if failure == "partial":
                        raise WorkflowError(f"gh: draft update timed out for {url}")
                    pr["isDraft"] = True

                args = SimpleNamespace(card=card, url=url, actor="release-coordinator", head=head, method="squash")
                with patch.object(role_evidence, "policy", return_value=manifest), \
                        patch.object(role_evidence, "show", side_effect=show), \
                        patch.object(role_evidence, "hermes_home", return_value=Path(area)), \
                        patch.object(role_evidence, "references_db", return_value=path), \
                        patch.object(role_evidence, "pull_request", side_effect=live), \
                        patch.object(role_evidence, "gh_api", side_effect=list_reviews), \
                        patch.object(role_evidence, "app_github", return_value=nullcontext({"GH_CONFIG_DIR": area})), \
                        patch.object(role_evidence, "command", side_effect=write), \
                        patch.object(role_evidence, "merge_pr") as merge:
                    if scenario in {"partial", "permission", "unverified", "concurrent", "stale decision"}:
                        with self.assertRaisesRegex(WorkflowError, "Retry the managed rework action"):
                            role_evidence.prepare_rework(args)
                        before_dispatch()
                        self.assertNotIn(url, board.list_comments(conn, card)[-1].body)
                        with self.assertRaisesRegex(WorkflowError, "pending PR rework"):
                            role_evidence.merge(args)
                        if scenario == "concurrent":
                            with self.assertRaisesRegex(WorkflowError, "independently accepted head"):
                                role_evidence.prepare_rework(args)
                            self.assertEqual(["dismiss"], writes)
                            self.assertEqual("APPROVED", reviews[1]["state"])
                            pr["headRefOid"] = head
                        failure = None
                    receipt = role_evidence.prepare_rework(args)
                    before_dispatch()
                    self.assertEqual("DISMISSED", reviews[0]["state"])
                    self.assertTrue(pr["isDraft"])
                    self.assertEqual({"approved": ["dismiss", "draft"], "draft": ["dismiss"], "dismissed": ["draft"],
                                      "partial": ["dismiss", "draft", "draft"], "permission": ["dismiss", "dismiss", "draft"],
                                      "unverified": ["dismiss", "draft", "dismiss"], "concurrent": ["dismiss", "draft"],
                                      "stale decision": ["dismiss", "draft"]}[scenario],
                                     writes)
                    self.assertEqual("APPROVED" if len(reviews) > 1 else None, receipt["review_decision"])
                    self.assertEqual("ready", role_plugin.reopen_reviewed_card(receipt)["status"])
                    self.assertIsNone(check_respawn_guard(conn, card))
                    self.assertFalse(role_evidence.pending_rework(show(card)))
                    with self.assertRaisesRegex(WorkflowError, "fresh independent reviewer completion"):
                        role_evidence.latest_review(show(card), require_done=False)
                    verifying_rework = False
                    pr["headRefOid"] = revised
                    self.assertGreater(review_current(revised), original_review)
                    self.assertEqual({url: (url, revised)}, role_evidence.all_reviewed_prs(show(card)))
                    history = {run["id"]: run["metadata"] for run in show(card)["runs"]}
                    self.assertEqual({url: head}, history[original_review]["approved_prs"])
                    self.assertEqual(body, board.get_task(conn, card).body)
                    self.assertEqual("fixture", pr["headRefName"])
                    pr["isDraft"] = False
                    # In this scenario GitHub already has a distinct approval for the revised head.
                    if scenario != "concurrent":
                        with self.assertRaisesRegex(WorkflowError, "current formal approval"):
                            role_evidence.merge(args)
                        reviews.append(approval(3, revised))
                    self.assertEqual(revised, role_evidence.inspect_release(manifest, url, revised, merged=False)[2]["headRefOid"])
                    merge.assert_not_called()


class PluginFixture:
    def __init__(self):
        self.tools = {}
        self.hooks = {}
        self.skills = {}

    def register_tool(self, **tool):
        self.tools[tool["name"]] = tool

    def register_skill(self, name, path, description, frontmatter):
        self.skills[name] = path

    def register_hook(self, name, callback):
        self.hooks[name] = callback


class WorkpromptRuntimeTest(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        root = Path(area.name).resolve()
        self.runtime = root / ".hermes-local"
        self.repo = root / "workprompts"
        self.initial = {role: f"Committed guidance for {role}.\n"
                        for role in (*workprompts.PROFILES, "qa-checker", "default")}
        workprompts.initialize(self.repo, templates=self.initial)
        workprompts.register(self.runtime, self.repo)
        deploy(prepare(WORKFLOW.parent, self.runtime))
        python = self.runtime / "workflow-venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
        python.chmod(0o700)

    def plugin(self, role):
        fixture = PluginFixture()
        home = self.runtime if role == "default" else self.runtime / "profiles" / role
        location = home / "plugins" / "hermes-kanban-role" / "__init__.py"
        with patch.object(role_plugin, "__file__", str(location)):
            role_plugin.register(fixture)
        return fixture

    def test_developer_records_pending_references_before_reviewing_its_card(self):
        before_review = self.plugin("developer").hooks["pre_tool_call"]
        result_path = self.runtime / "kanban-workflow/cards/default/t_a/runs/2/result.json"
        kanban.save(result_path, {"status": "ready", "references_writeback": {"status": "pending"}})
        worker = {"HERMES_KANBAN_TASK": "t_a", "HERMES_KANBAN_RUN_ID": "2", "HERMES_KANBAN_BOARD": "default"}
        with patch.dict(os.environ, worker), patch.object(role_plugin.subprocess, "run") as run:
            before_review(tool_name="terminal")
            before_review(tool_name="kanban_request_review", args={"task_id": "t_b"})
            run.assert_not_called()
            run.return_value.stdout = '{"references_writeback":{"status":"failed","reason":"Card moved"}}'
            blocked = before_review(tool_name="kanban_request_review", args={})
            self.assertEqual("block", blocked["action"])
            self.assertIn("Card moved", blocked["message"])
            run.return_value.stdout = '{"references_writeback":{"status":"verified"}}'
            self.assertIsNone(before_review(tool_name="kanban_request_review", args={}))
            self.assertEqual(["references", "t_a", "2", "--board", "default"], run.call_args.args[0][-5:])
            run.reset_mock()
            kanban.save(result_path, {"status": "ready", "references_writeback": {
                "status": "failed", "reason": "Card moved",
            }})
            self.assertIn("Card moved", before_review(tool_name="kanban_request_review", args={})["message"])
            kanban.save(result_path, {"status": "blocked", "reason": "git push: permission denied"})
            self.assertEqual({"action": "block", "message": "git push: permission denied"},
                             before_review(tool_name="kanban_request_review", args={}))
            run.assert_not_called()

    def test_evidence_handoff_requires_pinned_receipts_and_no_publication_metadata(self):
        before_review = self.plugin("developer").hooks["pre_tool_call"]
        path = self.runtime / "kanban-workflow/cards/default/t_a/runs/2/result.json"
        draft = {"url": "https://github.com/example/project/pull/42", "head": "a" * 40, "base": "main"}
        kanban.save(path, {"status": "ready", "metadata": {"evidence_draft": draft}})
        worker = {"HERMES_KANBAN_TASK": "t_a", "HERMES_KANBAN_RUN_ID": "2", "HERMES_KANBAN_BOARD": "default"}
        with patch.dict(os.environ, worker), patch.object(role_plugin.subprocess, "run") as run:
            data = {"evidence_draft": draft, "artifact_attachment_ids": ["attachment-1"]}
            rejected = before_review(tool_name="kanban_request_review", args={"metadata": {**data, "pr_url": draft["url"]}})
            self.assertEqual("block", rejected["action"])
            self.assertIsNone(before_review(tool_name="kanban_request_review", args={"metadata": data}))
            run.assert_not_called()

    @unittest.skipUnless(os.environ.get("TEST_HERMES_PROJECT_CLI") == "1", "requires native Hermes")
    def test_implementation_hook_writes_references_on_a_native_board(self):
        from hermes_cli import kanban_db as board, kanban_db_connect

        home = self.runtime
        database = home / "kanban.db"
        workspace = home / "fixture-workspace"
        workspace.mkdir()
        env = {"HERMES_HOME": str(home), "HERMES_KANBAN_HOME": str(home), "HERMES_ENABLE_PROJECT_PLUGINS": "0",
               "HERMES_KANBAN_BOARD": "default", "HERMES_KANBAN_DB": str(database)}
        with patch.dict(os.environ, env), kanban_db_connect.connect_closing(db_path=database) as connection:
            card = board.create_task(connection, title="Fixture development card", body="Keep this specification.",
                                     assignee="build-local", workspace_kind="scratch", workspace_path=str(workspace))
            run = board.claim_task(connection, card).current_run_id
            result_path = home / f"kanban-workflow/cards/default/{card}/runs/{run}/result.json"
            url = "https://github.com/example/project/pull/42"
            sha = "a" * 40
            kanban.save(result_path, {"status": "ready", "metadata": {
                "pull_requests": [{"pr_url": url, "head_sha": sha, "published_head_sha": sha}],
            }, "references_writeback": {"status": "pending", "urls": [url]}})
            before_review = self.plugin("build-local").hooks["pre_tool_call"]
            with patch.dict(os.environ, {"HERMES_KANBAN_TASK": card, "HERMES_KANBAN_RUN_ID": str(run)}):
                self.assertIsNone(before_review(tool_name="kanban_request_review", args={"reviewer": "review-local"}))
                self.assertEqual("verified", kanban.load(result_path)["references_writeback"]["status"])
                self.assertIn(f"Keep this specification.\n\n## References\n\n- <{url}>",
                              board.get_task(connection, card).body)
                self.assertTrue(board.request_review(connection, card, reviewer="review-local", summary="Fixture verified",
                                                     expected_run_id=run))
                self.assertEqual("review", board.get_task(connection, card).status)

    def test_all_profiles_get_current_committed_context_under_the_managed_rules(self):
        for role in self.initial:
            with self.subTest(role=role):
                plugin = self.plugin(role)
                self.assertNotIn("hermes_workprompt", plugin.tools)
                self.assertEqual({"project-memory"}, plugin.skills.keys())
                self.assertEqual((WORKFLOW / "code/skills/project-memory/SKILL.md").read_bytes(),
                                 plugin.skills["project-memory"].read_bytes())
                self.assertEqual({role_plugin.MEMORY}, {name for name, tool in plugin.tools.items()
                                                      if tool["toolset"] == role_plugin.MEMORY_TOOLSET})
                self.assertIn(self.initial[role].strip(), plugin.hooks["pre_llm_call"]()["context"])
                self.assertIn("managed workflow instructions and existing permissions",
                              plugin.hooks["pre_llm_call"]()["context"])
                self.assertIn("pre_tool_call", plugin.hooks)
                self.assertNotIn("kanban_task_completed", plugin.hooks)
                self.assertEqual({"hermes_restart_codex_session", "hermes_recover_worker_handoff",
                                  "hermes_supersede_worker_handoff", "hermes_merge_reviewed_pr",
                                  "hermes_return_pr_for_rework", "hermes_return_merge_conflict",
                                  "hermes_archive_delivered_card"},
                                 {name for name, tool in plugin.tools.items()
                                  if tool["toolset"] == role_plugin.DELIVERY_TOOLSET})
                self.assertNotIn("hermes_kanban_role", plugin.tools)

    def test_operator_prompt_commit_is_loaded_and_profiles_cannot_commit_prompts(self):
        plugin = self.plugin("coordinator")
        baseline = workprompts.prompt_commit(self.repo)
        local = self.repo / "coordinator/prompt.md"
        updated = "Updated project workflow\n"
        local.write_text(updated)
        hook = plugin.hooks["pre_llm_call"]
        self.assertNotIn(updated.strip(), hook()["context"])

        python = self.runtime / "workflow-venv/bin/python"
        result = subprocess.run([str(python), str(self.runtime / "kanban-workflow/roles.py"),
                                 "--role", "coordinator", "workprompt-commit"],
                                capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertEqual(baseline, workprompts.prompt_commit(self.repo))
        workprompts._git(self.repo, "add", "coordinator/prompt.md")
        workprompts._git(self.repo, "commit", "-m", "Update Coordinator instructions")
        self.assertIn(updated.strip(), hook()["context"])
        self.assertNotIn(self.initial["coordinator"].strip(), hook()["context"])

    def test_unconfigured_runtime_injects_review_target_and_publication_signature(self):
        (self.runtime / workprompts.WORKPROMPTS_ROOT_FILE).unlink()
        plugin = self.plugin("developer")
        with patch.dict(os.environ, {"HERMES_INSTALLATION_NAME": "fixture-installation"}):
            context = plugin.hooks["pre_llm_call"](model="runtime-model")["context"]
        self.assertIn("Default review target for new work: reviewer.", context)
        self.assertIn("— Hermes · Host: fixture-installation · Profile: developer · Model: runtime-model", context)
        self.assertIn("Sign every GitHub issue, pull request, comment", context)
        tool = plugin.tools[role_plugin.MEMORY]["handler"]
        self.assertEqual("unconfigured", json.loads(tool({"action": "read"}))["status"])

    def test_all_profiles_commit_and_load_only_their_own_memory(self):
        profiles = tuple(self.initial)
        initial = workprompts.prompt_commit(self.repo)
        for role in profiles:
            with self.subTest(role=role):
                plugin = self.plugin(role)
                handler = plugin.tools[role_plugin.MEMORY]["handler"]
                self.assertEqual({}, json.loads(handler({"action": "read"}))["facts"])
                fact = f"A verified fact for the {role}."
                updated = {"action": "commit", "facts": {"verified": fact + "\n"}, "escalations": {},
                           "expected_revision": initial}
                self.assertEqual("blocked", json.loads(handler({**updated, "profile": "operator"}))["status"])
                self.assertEqual("committed", json.loads(handler(updated))["status"])
                commit = workprompts.prompt_commit(self.repo)
                self.assertEqual(f"{role}/memory/verified.md", workprompts._git_text(self.repo, "diff", "--name-only", "HEAD^", commit))
                self.assertEqual("", workprompts._git_text(self.repo, "status", "--porcelain"))
                self.assertEqual("blocked", json.loads(handler({**updated, "facts": {"verified": "Outdated edit"}}))["status"])
                self.assertEqual(commit, workprompts.prompt_commit(self.repo))
                context = self.plugin(role).hooks["pre_llm_call"]()["context"]
                self.assertIn(fact, context)
                self.assertIn(self.initial[role].strip(), context)
                for other in set(profiles) - {role}:
                    self.assertNotIn(f"A verified fact for the {other}.", context)

    def test_profile_logs_distinct_occurrences_and_resolves_escalation_with_memory(self):
        plugin = self.plugin("coordinator")
        handler = plugin.tools[role_plugin.MEMORY]["handler"]

        def commit(revision, facts, escalations):
            return json.loads(handler({"action": "commit", "expected_revision": revision,
                                       "facts": facts, "escalations": escalations}))

        initial = workprompts.prompt_commit(self.repo)
        name = "missing-pr-link"
        self.assertEqual("blocked", commit(initial, {"../outside": "Invalid"}, {})["status"])
        first = commit(initial, {name: "Verify the PR link before review."}, {
            name: {"summary": "PR links are repeatedly missing.", "occurrences": {"t_a:1": "Restored PR link"}},
        })["revision"]
        self.assertEqual(3, len(workprompts._git_text(self.repo, "diff", "--name-only", initial, first).splitlines()))
        second = commit(first, {}, {name: {"occurrences": {"t_b:2": "Restored another link"}}})["revision"]
        self.assertEqual(second, commit(first, {}, {name: {"occurrences": {"t_b:2": "Repeated call"}}})["revision"])
        state = json.loads(handler({"action": "read"}))
        self.assertEqual(2, len(state["escalations"][name]["log"].splitlines()))
        context = plugin.hooks["pre_llm_call"]()["context"]
        self.assertIn("PR links are repeatedly missing.", context)
        self.assertNotIn("Restored another link", context)
        self.assertEqual("blocked", commit(first, {}, {name: None})["status"])
        resolved = commit(second, {name: "The new handoff inserts PR links."}, {name: None})["revision"]
        self.assertEqual({}, json.loads(handler({"action": "read"}))["escalations"])
        self.assertTrue(workprompts._git_text(self.repo, "show", f"{resolved}^:coordinator/escalate/{name}.log"))

    def test_managed_refresh_enables_plugins_without_replacing_profile_tools(self):
        safeguards = {}
        for profile in self.initial:
            home = self.runtime if profile == "default" else self.runtime / "profiles" / profile
            home.mkdir(parents=True, exist_ok=True)
            settings = home / "config.yaml"
            settings.write_text("model:\n  default: operator-selected\nplatform_toolsets:\n  cli: [terminal, file]\n")
            safeguards[profile] = (settings, settings.read_bytes())
        args = SimpleNamespace(refresh=True, provider=None, codex_model=None, profile_model=None)
        with patch.object(kanban, "hermes_home", return_value=self.runtime), \
                patch.object(kanban.shutil, "which", return_value="/test/bin/tool"), \
                patch.object(kanban, "managed_skill_locked", return_value=True), \
                patch.object(kanban, "command") as command, patch("builtins.print"):
            kanban.cmd_install(args)
        commands = [call.args[0] for call in command.call_args_list]
        for profile, (settings, original) in safeguards.items():
            with self.subTest(profile=profile):
                plugin = settings.parent / "plugins" / "hermes-kanban-role"
                self.assertIn("pre_llm_call", (plugin / "plugin.yaml").read_text())
                self.assertIn(["hermes", "-p", profile, "plugins", "enable", "hermes-kanban-role"], commands)
                self.assertEqual(original, settings.read_bytes())
                changes = [args[5:] for args in commands if args[:5] == ["hermes", "-p", profile, "config", "set"]
                           and args[5].startswith("platform_toolsets.")]
                self.assertEqual([["platform_toolsets.cli",
                                   json.dumps(["terminal", "file", "skills", "hermes_kanban_memory"])]], changes)
        self.assertTrue((self.runtime / "scripts" / "hermes-kanban-proxy.sh").is_file())

    def test_dedicated_tools_use_fixed_commands_and_typed_arguments(self):
        plugin = self.plugin("qa-checker")
        url = "https://github.com/example/project/pull/42"
        head = "a" * 40
        cases = [
            ("hermes_restart_codex_session", {"reason": "Saved thread is broken"},
             ["restart-session", "--", "t_a", "Saved thread is broken"]),
            ("hermes_merge_reviewed_pr", {"pr_url": url, "method": "squash"},
             ["merge", "--method", "squash", "--", "t_a", url]),
            ("hermes_return_pr_for_rework", {"pr_url": url, "head_sha": head},
             ["rework", "--actor", "qa-checker", "--head=" + head, "--", "t_a", url]),
            ("hermes_return_merge_conflict", {"pr_url": url}, ["rework-conflict", "--actor", "qa-checker", "--", "t_a", url]),
            ("hermes_archive_delivered_card", {}, ["archive", "--", "t_a"]),
        ]
        for name, arguments, command in cases:
            with self.subTest(tool=name), patch.object(role_plugin.subprocess, "run",
                                                      return_value=SimpleNamespace(stdout='{"status":"blocked"}')) as run:
                tool = plugin.tools[name]
                args = {"task_id": "t_a", **arguments}
                self.assertEqual(set(args), set(tool["schema"]["parameters"]["required"]))
                self.assertEqual("blocked", json.loads(tool["handler"](args))["status"])
                argv = run.call_args.args[0]
                if name == "hermes_restart_codex_session":
                    self.assertEqual("roles.py", Path(argv[1]).name)
                    self.assertEqual(["--profile", "qa-checker", *command], argv[2:])
                else:
                    self.assertEqual("role_evidence.py", Path(argv[1]).name)
                    self.assertEqual(command, argv[2:])


if __name__ == "__main__":
    unittest.main()
