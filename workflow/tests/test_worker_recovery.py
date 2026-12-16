"""Named-worker deadline and recovery regressions using a disposable native board."""

from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from comment_text import plain_comment
import handoff_evidence
import kanban
import role_evidence
import role_plugin
import roles
import worker
import workprompts
from codex_session import WorkflowError
from repository import command, git
from worker_contract import card_links

try:
    from hermes_cli import kanban_db as board, kanban_db_connect
except ImportError:
    board = None


PR = "https://github.com/example/service/pull/42"
BODY = "## Worker links\n\n- Issue: [Synthetic issue](<https://github.com/example/service/issues/1>)\n"
LEGACY_REFERENCES = (
    "\n## References\n\n"
    "- `./workflow/session.sh t_synthetic`\n"
    "- <https://github.com/example/service/pull/41>\n"
    "\n## Notes\n\nOperator text.\n"
)


class Launcher:
    def __init__(self, card, run, launch):
        self.tool = None
        self.hooks = []
        self.environment = {"HERMES_PROFILE": "developer", "HERMES_KANBAN_TASK": card,
                            "HERMES_KANBAN_RUN_ID": str(run), "HERMES_KANBAN_BOARD": "test"}
        self.launch = Mock(side_effect=launch)

    def register_tool(self, name, handler, **_):
        if name == "hermes_run_named_worker":
            self.tool = handler

    def register_hook(self, name, handler):
        if name == "pre_tool_call":
            self.hooks.append(handler)

    def register_skill(self, *_):
        pass

    def install(self, stack, home):
        plugin = home / "profiles" / "developer" / "plugins" / "workflow" / "__init__.py"
        owned = lambda: self.environment["HERMES_KANBAN_TASK"]
        if board is None:
            delegated = SimpleNamespace(owned_kanban_task=owned)
            stack.enter_context(patch.dict("sys.modules", {"agent.delegation_context": delegated}))
        else:
            stack.enter_context(patch("agent.delegation_context.owned_kanban_task", owned))
        stack.enter_context(patch.dict(os.environ, self.environment))
        stack.enter_context(patch.object(role_plugin, "__file__", str(plugin)))
        stack.enter_context(patch.object(role_plugin, "NAMED_WORKER_WAIT", 0.02))
        stack.enter_context(patch.object(role_plugin, "subprocess", Mock(wraps=subprocess, run=self.launch)))
        role_plugin.register(self)

    def wait(self):
        return json.loads(self.tool({}))


class WorkerDeadlineTest(unittest.TestCase):
    def test_deadline_is_pending_and_polling_uses_same_subprocess(self):
        release = Event()

        def run(*_, **kwargs):
            self.assertIsNone(kwargs["timeout"])
            release.wait(5)
            return SimpleNamespace(stdout='{"status":"ready"}')

        launcher = Launcher("t_a", 1, run)
        with ExitStack() as stack:
            launcher.install(stack, Path("/synthetic"))
            try:
                self.assertEqual("pending", launcher.wait()["status"])
                self.assertEqual("block", launcher.hooks[0]("kanban_block", {"task_id": "t_a"})["action"])
                self.assertEqual("pending", launcher.wait()["status"])
            finally:
                release.set()
            with patch.object(role_plugin, "NAMED_WORKER_WAIT", 5):
                self.assertEqual("ready", launcher.wait()["status"])
            self.assertEqual("block", launcher.hooks[0]("kanban_block", {"task_id": "t_a"})["action"])
            launcher.launch.assert_called_once()


class GeneratedCommentTest(unittest.TestCase):
    def test_removes_link_destinations_and_preserves_readable_context(self):
        examples = {
            f"{PR} must be an open draft before review": "PR #42 must be an open draft before review",
            f"Fix [the draft](<{PR}> \"Details\") first.": "Fix the draft first.",
            f"Compare <{PR}#issuecomment-1> with ({PR}).": "Compare PR #42 with (PR #42).",
            f"gh: See `{PR}`, then retry.": "gh: See `PR #42`, then retry.",
            "Read [the logs](https://example.com/log(run)) again.": "Read the logs again.",
        }
        for raw, expected in examples.items():
            with self.subTest(raw=raw):
                self.assertEqual(expected, plain_comment(raw))


@unittest.skipIf(board is None, "Install the Hermes Kanban runtime for disposable-board integration")
class DraftBlockDispatchTest(unittest.TestCase):
    @contextmanager
    def native_board(self):
        import argparse
        from contextlib import redirect_stdout
        from io import StringIO

        from hermes_cli import kanban_db_dispatch
        from hermes_cli.kanban import kanban_command
        from hermes_cli.kanban_parser import build_parser

        cli = argparse.ArgumentParser()
        build_parser(cli.add_subparsers())

        def native_command(argv, *, env, timeout=None):
            if argv[0] == "stat":
                return command(argv, env=env, timeout=timeout)
            self.assertEqual(["hermes", "kanban"], argv[:2])
            output = StringIO()
            with patch.dict(os.environ, env), redirect_stdout(output):
                self.assertEqual(0, kanban_command(cli.parse_args(argv[1:])))
            return output.getvalue()

        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            home = Path(temporary)
            database = home / "kanban.db"
            stack.enter_context(patch.dict(os.environ, {
                "HERMES_HOME": str(home), "HERMES_KANBAN_HOME": str(home),
                "HERMES_KANBAN_DB": str(database), "HERMES_KANBAN_TASK": "",
                "HERMES_ENABLE_PROJECT_PLUGINS": "0",
                "HERMES_KANBAN_WORKSPACES_ROOT": str(home / "workspaces"),
            }))
            db = stack.enter_context(kanban_db_connect.connect_closing(db_path=database))
            if hasattr(kanban_db_dispatch, "_memory_pressure_level"):
                stack.enter_context(patch.object(kanban_db_dispatch, "_memory_pressure_level", return_value="normal"))
            stack.enter_context(patch.object(kanban, "command", side_effect=native_command))
            stack.enter_context(patch.object(worker, "command", side_effect=native_command))
            yield db, home

    def test_technical_blockers_never_become_card_comments(self):
        from markdown_it import MarkdownIt

        renderer = MarkdownIt()
        reasons = (
            "Review [the\n draft](//github.com/example/project/pull/42) before retrying.",
            "Review [the draft][pr] before retrying.\n\n[pr]:\n  //github.com/example/project/pull/42",
            f'Review [the draft]({PR}\n "Draft details") before retrying.',
            f'Review [the draft][] before retrying.\n\n[THE DRAFT]:\n  <{PR}>\n  "Draft details"',
            f"Review [the draft] before retrying.\n\n[the draft]: {PR}",
            "Review [the draft][pr] before retrying.\n\n> [pr]: //github.com/example/project/pull/42",
            "Review [the draft][pr] before retrying.\n\n- [pr]: //github.com/example/project/pull/42",
            'Review <a href="//github.com/example/project/pull/42">the draft</a> before retrying.',
        )
        cases = [(reason, "the draft") for reason in reasons]
        cases.append((
            "Review [the draft [step [2]]](//github.com/example/project/pull/42) before retrying.",
            "the draft [step [2]]",
        ))
        with self.native_board() as (db, _):
            for reason, label in cases:
                with self.subTest(reason=reason):
                    self.assertIn("<a href=", renderer.render(reason))
                    card = board.create_task(db, title="Check a blocker", assignee="developer")
                    run = board.claim_task(db, card, expect_assignee="developer").current_run_id
                    args = SimpleNamespace(card=card, run_id=run, board="default", worker="developer")
                    worker.route(args, {}, "developer", {"status": "blocked", "reason": reason}, {})
                    comment, = board.list_comments(db, card)
                    self.assertNotIn("github.com", comment.body)
                    rendered = renderer.render(comment.body)
                    self.assertNotIn("<a ", rendered)
                    self.assertEqual("<p>BLOCKED: Worker needs attention. Inspect the saved worker result before requeueing.</p>\n", rendered)

    def test_review_waits_for_linked_report_then_retries_the_same_verdict(self):
        for verdict in ("approved", "changes_requested"):
            with self.subTest(verdict=verdict), self.native_board() as (db, home), ExitStack() as stack:
                body = BODY + f"- Pull request: [Candidate](<{PR}>)\n"
                card = board.create_task(db, title="Review a synthetic delivery", body=body, assignee="developer",
                                         workspace_kind="scratch")
                head, base_sha = "a" * 40, "b" * 40
                pin = {"head": head, "base": "main", "base_sha": base_sha}
                pr = {"url": PR, "state": "OPEN", "headRefOid": head, "baseRefName": "main", "baseRefOid": base_sha}
                implementation = board.claim_task(db, card, expect_assignee="developer").current_run_id
                pull = {"pr_url": PR, "head_sha": head, "base_branch": "main"}
                self.assertTrue(board.request_review(db, card, reviewer="reviewer", summary="Synthetic handoff",
                                                     metadata={"pull_requests": [pull]},
                                                     expected_run_id=implementation))
                result = {"status": verdict, "links": None, "reason": None}
                provider = Mock(return_value=(result, json.dumps(result)))
                publication = PR + "#issuecomment-123"
                external = Mock(return_value="[[]]")
                if verdict == "changes_requested":
                    external.side_effect = WorkflowError("gh api: synthetic readback failure")
                emitted = []
                for key, value in {
                    "worker_preset": Mock(return_value=("codex", "model", "Independent review", False)),
                    "worker_sandbox_policy": Mock(return_value=None), "configured": Mock(return_value=False),
                    "codex_environment": Mock(side_effect=lambda *_a, **_kw: nullcontext({})),
                    "worker_workspace": Mock(return_value=home / "workspace"),
                    "codex_turn": provider, "read_pr": Mock(return_value=pr), "branch_tip": Mock(return_value=base_sha),
                    "emit": emitted.append, "signal": Mock(),
                }.items():
                    stack.enter_context(patch.object(worker, key, value))
                stack.enter_context(patch.object(handoff_evidence, "command", external))

                def dispatch():
                    run = board.claim_review_task(db, card, expect_assignee="reviewer").current_run_id
                    with patch.dict(os.environ, {"HERMES_KANBAN_TASK": card, "HERMES_KANBAN_BOARD": "default",
                                                 "HERMES_KANBAN_RUN_ID": str(run)}):
                        worker.run(SimpleNamespace(card=card, run_id=run, board="default", worker="reviewer"))
                    return run

                failed = dispatch()
                self.assertEqual("blocked", emitted[-1]["status"])
                self.assertTrue(emitted[-1]["evidence_pending"])
                if verdict == "changes_requested":
                    self.assertIn("gh api: synthetic readback failure", emitted[-1]["reason"])
                external.side_effect = None
                self.assertEqual("blocked", board.get_task(db, card).status)
                self.assertFalse(any(event.kind in {"completed", "changes_requested"}
                                     for event in board.list_events(db, card)))
                scope = SimpleNamespace(card=card, board="default")
                directory = worker.worker_directory(worker.card_dir(scope), "reviewer")
                report = worker.load(directory / "reviewer-report.json")["report"]
                checkpoint = directory / "reviewer-correction.json"
                self.assertEqual(result, json.loads(worker.load(checkpoint)["response"]))
                self.assertIn(report, provider.call_args.args[7])
                technical = "Synthetic private rationale and test output"
                comment = {"id": 123, "html_url": publication}

                def published(candidate):
                    stamp = handoff_evidence.marker(report, verdict, candidate)
                    comment["body"] = f"## Hermes handoff {report}\n{stamp}\n\n{technical}"
                    external.return_value = json.dumps([[], [comment]])

                # Wrong-head content is present but cannot satisfy verification.
                published({**pin, "head": "c" * 40})
                with self.assertRaisesRegex(handoff_evidence.EvidencePending, "reviewed head and base"):
                    handoff_evidence.verify_reports(report, verdict, card_links(body), {PR: pin}, {})
                published(pin)
                # The comment already exists. Readback can still fail before a later retry succeeds.
                external.side_effect = WorkflowError("gh api: synthetic readback failure")
                with self.assertRaisesRegex(handoff_evidence.EvidencePending, "synthetic readback failure"):
                    handoff_evidence.verify_reports(report, verdict, card_links(body), {PR: pin}, {})
                external.side_effect = None
                self.assertTrue(board.unblock_task(db, card))
                finished = dispatch()
                self.assertNotEqual(failed, finished)
                self.assertEqual(verdict, emitted[-1]["status"])
                provider.assert_called_once()
                self.assertFalse(checkpoint.exists())
                task = board.get_task(db, card)
                self.assertEqual("developer", task.assignee)
                run = board.latest_run(db, card)
                if verdict == "approved":
                    self.assertEqual("done", task.status)
                    self.assertEqual({PR: head}, run.metadata["approved_prs"])
                    evidence = run.metadata["review_evidence"]
                else:
                    self.assertEqual("ready", task.status)
                    receipt, = (event for event in board.list_events(db, card)
                                if event.kind == "review_evidence_verified" and event.run_id == finished)
                    evidence = receipt.payload
                self.assertEqual(verdict, evidence["verdict"])
                ref, = evidence["references"]
                self.assertEqual((publication, pin), (ref["url"], ref["candidate"]))
                board_text = " ".join(comment.body for comment in board.list_comments(db, card))
                self.assertNotIn(technical, board_text)
                self.assertNotIn("synthetic readback failure", board_text)
                self.assertNotIn(PR, board_text)

    def test_unchanged_draft_hands_off_to_fresh_review_after_stale_correction(self):
        from hermes_cli.kanban_db_dispatch import dispatch_once

        with self.native_board() as (db, home), ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"HERMES_KANBAN_WORKSPACES_ROOT": str(home / "kanban/workspaces")}))
            body = BODY + f"- Pull request: [Candidate](<{PR}>)\n"
            card = board.create_task(db, title="Verify the existing draft", body=body, assignee="developer",
                                     workspace_kind="scratch")
            project = home / "project"
            for profile in ("developer", "reviewer"):
                profile_home = home / "profiles" / profile
                profile_home.mkdir(parents=True)
                (profile_home / "config.yaml").touch()
                (project / profile).mkdir(parents=True)
            (project / "developer/worker.yaml").write_text(
                "model: implementation-model\nprompt: Verify the synthetic fixture evidence.\n")
            preset = project / "reviewer/worker.yaml"
            preset.write_text("agent: copilot\nmodel: previous-review-model\n")
            scope = SimpleNamespace(card=card, board="default")
            directory = worker.card_dir(scope)
            developer = worker.worker_directory(directory, "developer")
            reviewer = worker.worker_directory(directory, "reviewer")
            correction = reviewer / "reviewer-correction.json"
            report_path = reviewer / "reviewer-report.json"
            emitted, comments = [], []

            def claim(profile, lane):
                spawn = Mock(return_value=None)
                tick = dispatch_once(db, board=scope.board, spawn_fn=spawn, max_spawn=1)
                self.assertEqual([(card, profile)], [(task, owner) for task, owner, _ in tick.spawned], tick)
                task, workspace = spawn.call_args.args
                event, = (event for event in board.list_events(db, card)
                          if event.kind == "claimed" and event.run_id == task.current_run_id)
                self.assertEqual(lane, (event.payload or {}).get("source_status", "ready"))
                return task.current_run_id, Path(workspace)

            def run(profile, run_id):
                with patch.dict(os.environ, {"HERMES_KANBAN_TASK": card, "HERMES_KANBAN_BOARD": scope.board,
                                             "HERMES_KANBAN_RUN_ID": str(run_id)}):
                    worker.run(SimpleNamespace(**vars(scope), run_id=run_id, worker=profile))
                return emitted[-1]

            original, workspace = claim("developer", "ready")
            checkout = workspace / "checkout"
            git(workspace, "init", "-b", "candidate", str(checkout))
            git(checkout, "remote", "add", "origin", "https://github.com/example/service.git")
            git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                "commit", "--allow-empty", "-m", "Synthetic test commit")
            head = git(checkout, "rev-parse", "HEAD")
            pin = {"head": head, "base": "main", "base_sha": "b" * 40}
            pr = {"url": PR, "state": "OPEN", "headRefOid": head, "baseRefName": "main", "baseRefOid": "c" * 40,
                  "headRefName": "candidate", "headRepository": {"nameWithOwner": "example/service"},
                  "isDraft": True, "body": f"## Verification\nTested `{head}`. Synthetic tests passed.\n"}
            pull = {"pr_url": PR, "head_sha": head, "base_branch": "main"}
            old_delivery = {"pull_requests": [pull], "handoff_evidence": worker.pr_evidence([pull])}
            self.assertTrue(board.request_review(db, card, reviewer="reviewer", summary="Existing verified draft",
                                                 metadata=old_delivery, expected_run_id=original))
            worker.save(developer / "thread.json", {"thread_id": "saved-implementation", "run_id": original})

            def review_turn(_workspace, prompt, model, *_args, **kwargs):
                kwargs["on_launch"]()
                report = worker.load(report_path)["report"]
                if model == "previous-review-model":
                    verdict = "approved"
                    stamp = handoff_evidence.marker(report, verdict)
                else:
                    self.assertEqual(("current-review-model", "high"), (model, kwargs["effort"]))
                    self.assertIsNone(kwargs["continuation"])
                    self.assertFalse(correction.exists())
                    self.assertIn("findings for the exact candidate", prompt)
                    self.assertIn("The managed runner routes your result", prompt)
                    verdict = "changes_requested"
                    stamp = handoff_evidence.marker(report, verdict, pin)
                comment_id = len(comments) + 1
                comments.append({"id": comment_id, "html_url": f"{PR}#issuecomment-{comment_id}",
                                 "body": f"## Hermes handoff {report}\n{stamp}\n\nSynthetic review evidence"})
                result = {"status": verdict, "links": None, "reason": None}
                return result, json.dumps(result)

            def verify_existing(_args, _role, _directory, _run_dir, _workspace, _lease, _model, prompt,
                                _env, _sandbox, thread, *_rest, **_kwargs):
                self.assertEqual("saved-implementation", thread["thread_id"])
                self.assertIn(PR, prompt)
                self.assertIn("Verify the synthetic fixture evidence", prompt)
                if all(rule in prompt for rule in ("Return `ready` after verifying the deliverable, including an unchanged draft",
                                                    "Leave prior review recovery to the managed runner")):
                    result = {"status": "ready", "links": None, "reason": None}
                else:
                    result = {"status": "blocked", "links": None, "reason": "Recover the earlier review before handoff"}
                return result, json.dumps(result)

            review = Mock(side_effect=review_turn)
            verify = Mock(side_effect=verify_existing)
            for name, value in {
                "recorded_repository": Mock(return_value=project), "configured": Mock(return_value=False),
                "codex_environment": Mock(side_effect=lambda *_a, **_kw: nullcontext({})),
                "copilot_token": Mock(return_value="synthetic"),
                "codex_turn": verify, "run_copilot": review, "read_pr": Mock(return_value=pr),
                "branch_tip": Mock(return_value=pin["base_sha"]),
                "emit": emitted.append, "signal": Mock(),
            }.items():
                stack.enter_context(patch.object(worker, name, value))
            stack.enter_context(patch.object(kanban, "read_pr", return_value=pr))
            stack.enter_context(patch.object(handoff_evidence, "command",
                                             side_effect=lambda *_a, **_kw: json.dumps([comments])))

            first_review, _ = claim("reviewer", "review")
            failed = run("reviewer", first_review)
            self.assertTrue(failed.get("evidence_pending"), failed)
            old_comment, = comments
            old_response = directory / "runs" / str(first_review) / "worker-response.json"
            first_session = review.call_args.kwargs["session_id"]
            self.assertEqual("approved", json.loads(worker.load(correction)["response"])["status"])
            preset.write_text("agent: copilot\nmodel: current-review-model\neffort: high\n")
            self.assertTrue(board.unblock_task(db, card))
            stale_review, _ = claim("reviewer", "review")
            self.assertIn("changed while a result correction was pending", run("reviewer", stale_review)["reason"])
            self.assertTrue(correction.exists())

            # Model the operator's return to Ready before the run under test.
            self.assertTrue(board.specify_triage_task(db, card))
            self.assertTrue(board.reopen_review_task(db, card))
            implementation, _ = claim("developer", "ready")
            self.assertEqual({"status": "ready", "links": None, "reason": None}, run("developer", implementation))
            verify.assert_called_once()
            self.assertEqual("review", board.get_task(db, card).status)
            self.assertEqual(body, board.get_task(db, card).body)
            self.assertEqual(head, git(checkout, "rev-parse", "HEAD"))
            self.assertEqual("", git(checkout, "status", "--porcelain"))
            self.assertTrue(correction.exists())

            fresh_review, _ = claim("reviewer", "review")
            self.assertEqual("changes_requested", run("reviewer", fresh_review)["status"])
            self.assertEqual(2, review.call_count)
            self.assertNotEqual(first_session, review.call_args.kwargs["session_id"])
            self.assertEqual(old_comment, comments[0])
            self.assertEqual("approved", json.loads(old_response.read_text())["status"])
            task = board.get_task(db, card)
            self.assertEqual(("ready", "developer", body), (task.status, task.assignee, task.body))
            runs = {run.id: run for run in board.list_runs(db, card)}
            self.assertEqual(old_delivery, runs[original].metadata)
            new_pull, = runs[implementation].metadata["pull_requests"]
            self.assertEqual(pull, {key: new_pull[key] for key in pull})
            self.assertEqual("blocked", runs[first_review].outcome)
            self.assertEqual("blocked", runs[stale_review].outcome)
            self.assertEqual("changes_requested", runs[fresh_review].outcome)
            events = board.list_events(db, card)
            self.assertEqual([original, implementation], [event.run_id for event in events if event.kind == "review_requested"])
            receipt, = (event for event in events if event.kind == "review_evidence_verified")
            self.assertEqual(fresh_review, receipt.run_id)
            self.assertEqual(pin, receipt.payload["references"][0]["candidate"])
            self.assertEqual(comments[1]["html_url"], receipt.payload["references"][0]["url"])
            self.assertNotIn("completed", [event.kind for event in events])
            self.assertNotIn("assigned", [event.kind for event in events])

    def test_stop_after_verification_prevents_routing_and_later_replay(self):
        with self.native_board() as (db, home), ExitStack() as stack:
            body = BODY + f"- Pull request: [Candidate](<{PR}>)\n"
            card = board.create_task(db, title="Stop a verified review", body=body, assignee="developer",
                                     workspace_kind="scratch")
            head, base = "a" * 40, "b" * 40
            pin = {"head": head, "base": "main", "base_sha": base}
            implementation = board.claim_task(db, card, expect_assignee="developer").current_run_id
            pull = {"pr_url": PR, "head_sha": head, "base_branch": "main"}
            self.assertTrue(board.request_review(db, card, reviewer="reviewer", summary="Synthetic handoff",
                                                 metadata={"pull_requests": [pull]}, expected_run_id=implementation))
            scope = SimpleNamespace(card=card, board="default")
            directory = worker.card_dir(scope)
            first = board.claim_review_task(db, card, expect_assignee="reviewer").current_run_id
            run_dir = directory / "runs" / str(first)
            result = {"status": "approved", "links": None, "reason": None}
            provider = Mock(return_value=(result, json.dumps(result)))
            emitted = []
            for name, value in {
                "worker_preset": Mock(return_value=("codex", "model", "Independent review", False)),
                "worker_sandbox_policy": Mock(return_value=None), "configured": Mock(return_value=False),
                "codex_environment": Mock(side_effect=lambda *_a, **_kw: nullcontext({})),
                "worker_workspace": Mock(return_value=home / "workspace"),
                "codex_turn": provider, "review_candidates": Mock(return_value={PR: pin}),
                "verify_reports": Mock(return_value=[{"url": PR + "#issuecomment-1", "candidate": pin}]),
                "published_review": Mock(), "emit": emitted.append, "signal": Mock(),
            }.items():
                stack.enter_context(patch.object(worker, name, value))

            def dispatch(run):
                with patch.dict(os.environ, {"HERMES_KANBAN_TASK": card, "HERMES_KANBAN_BOARD": "default",
                                             "HERMES_KANBAN_RUN_ID": str(run)}):
                    worker.run(SimpleNamespace(**vars(scope), run_id=run, worker="reviewer"))

            execute = worker.execute

            def stop_before_routing(*args, **kwargs):
                verified = execute(*args, **kwargs)
                worker.save(run_dir / "worker-stop.json", {"requested_at": 1})
                return verified

            with patch.object(worker, "execute", side_effect=stop_before_routing):
                dispatch(first)
            self.assertTrue(emitted[-1]["cancelled"])
            self.assertEqual("blocked", board.get_task(db, card).status)
            self.assertFalse((run_dir / "worker-routing.json").exists())
            saved = worker.load(run_dir / "worker-cancelled-correction.json")
            self.assertEqual(result, json.loads(saved["response"]))

            self.assertTrue(board.unblock_task(db, card))
            second = board.claim_review_task(db, card, expect_assignee="reviewer").current_run_id
            dispatch(second)
            self.assertIn("explicitly cancelled", emitted[-1]["reason"])
            self.assertFalse(any(event.kind == "completed" for event in board.list_events(db, card)))
            provider.assert_called_once()
            worker.verify_reports.assert_called_once()
            worker.published_review.assert_not_called()

    def test_published_review_recovers_without_a_provider_result_and_rechecks_live_base(self):
        for changed in (False, True):
            with self.subTest(changed=changed), self.native_board() as (db, home), ExitStack() as stack:
                body = BODY + f"- Pull request: [Candidate](<{PR}>)\n"
                card = board.create_task(db, title="Recover a synthetic review", body=body, assignee="developer",
                                         workspace_kind="scratch")
                head, base_sha = "a" * 40, "b" * 40
                pr = {"url": PR, "state": "OPEN", "headRefOid": head, "baseRefName": "main", "baseRefOid": base_sha}
                implementation = board.claim_task(db, card, expect_assignee="developer").current_run_id
                pull = {"pr_url": PR, "head_sha": head, "base_branch": "main"}
                self.assertTrue(board.request_review(db, card, reviewer="reviewer", summary="Synthetic handoff",
                                                     metadata={"pull_requests": [pull]},
                                                     expected_run_id=implementation))
                remote, emitted = [], []
                directory = worker.worker_directory(worker.card_dir(SimpleNamespace(card=card, board="default")),
                                                    "reviewer")
                first_report = None

                def provider(*_args, **_kwargs):
                    nonlocal first_report
                    report = worker.load(directory / "reviewer-report.json")["report"]
                    pin = {"head": head, "base": "main", "base_sha": branch.return_value}
                    if first_report is None:
                        first_report = report
                        verdict = "approved"
                    else:
                        self.assertTrue(changed)
                        self.assertNotEqual(first_report, report)
                        self.assertIsNone(_args[10])  # The old review thread is retired.
                        verdict = "changes_requested"
                    stamp = handoff_evidence.marker(report, verdict, pin)
                    ident = len(remote) + 1
                    remote.append({"id": ident, "html_url": f"{PR}#issuecomment-{ident}",
                                   "body": f"## Hermes handoff {report}\n{stamp}\n\nSynthetic verification"})
                    if verdict == "approved":
                        worker.save(directory / "thread.json", {"thread_id": "old-thread", "run_id": first_run})
                        raise worker.WorkerDeadline("idle")
                    result = {"status": verdict, "links": None, "reason": None}
                    return result, json.dumps(result)

                branch = Mock(return_value=base_sha)
                external = Mock(side_effect=lambda *_a, **_kw: json.dumps([remote]))
                launch = Mock(side_effect=provider)
                for key, value in {
                    "worker_preset": Mock(return_value=("codex", "model", "Independent review", False)),
                    "worker_sandbox_policy": Mock(return_value=None), "configured": Mock(return_value=False),
                    "codex_environment": Mock(side_effect=lambda *_a, **_kw: nullcontext({})),
                    "worker_workspace": Mock(return_value=home / "workspace"),
                    "codex_turn": launch, "read_pr": Mock(return_value=pr), "branch_tip": branch,
                    "emit": emitted.append, "signal": Mock(),
                }.items():
                    stack.enter_context(patch.object(worker, key, value))
                stack.enter_context(patch.object(handoff_evidence, "command", external))

                def dispatch(run):
                    with patch.dict(os.environ, {"HERMES_KANBAN_TASK": card, "HERMES_KANBAN_BOARD": "default",
                                                 "HERMES_KANBAN_RUN_ID": str(run)}):
                        worker.run(SimpleNamespace(card=card, run_id=run, board="default", worker="reviewer"))

                first_run = board.claim_review_task(db, card, expect_assignee="reviewer").current_run_id
                dispatch(first_run)
                self.assertEqual("blocked", emitted[-1]["status"])
                self.assertFalse((directory / "reviewer-correction.json").exists())
                checkpoint = directory / "reviewer-deadline.json"
                worker.save(checkpoint, {**worker.load(checkpoint), "state": "exhausted", "expires": 1})
                branch.return_value = "c" * 40 if changed else base_sha
                self.assertTrue(board.unblock_task(db, card))
                second_run = board.claim_review_task(db, card, expect_assignee="reviewer").current_run_id
                native_route = worker.route

                def interrupted(*args):
                    native_route(*args)
                    if changed:
                        raise SystemExit("Synthetic interruption after routing")
                    raise WorkflowError("Synthetic lost acknowledgment after routing")

                with patch.object(worker, "route", side_effect=interrupted):
                    if changed:
                        with self.assertRaisesRegex(SystemExit, "interruption after routing"):
                            dispatch(second_run)
                    else:
                        dispatch(second_run)
                dispatch(second_run)
                if changed:
                    dispatch(second_run)
                expected = "changes_requested" if changed else "approved"
                self.assertEqual([expected, expected], [result["status"] for result in emitted[1:]])
                self.assertEqual(2 if changed else 1, launch.call_count)
                self.assertEqual(2 if changed else 1, len(remote))
                self.assertEqual("developer", board.get_task(db, card).assignee)
                self.assertEqual("ready" if changed else "done", board.get_task(db, card).status)
                kind = "changes_requested" if changed else "completed"
                self.assertEqual([second_run], [event.run_id for event in board.list_events(db, card)
                                                if event.kind == kind])

    def test_not_a_draft_blocks_then_dispatches_same_card_to_same_developer(self):
        from hermes_cli import kanban_db_dispatch as dispatcher

        with self.native_board() as (db, home):
            body = BODY + f"- Pull request: [Synthetic draft](<{PR}>)\n"
            card = board.create_task(db, title="Update the fixture draft", body=body,
                                     assignee="developer", workspace_kind="scratch")
            run = board.claim_task(db, card, expect_assignee="developer").current_run_id
            args = SimpleNamespace(card=card, run_id=run, board="default", worker="developer")
            pr = {"url": PR, "state": "OPEN", "headRefOid": "a" * 40, "baseRefName": "main",
                  "isDraft": False, "body": "## Verification\nSynthetic test passed.\n"}
            evidence = {"pr_url": PR, "head_sha": pr["headRefOid"], "base_branch": "main"}

            def validate():
                return kanban.reported_pr_links(args, {"reported_prs": [evidence]}, [PR], None)

            with patch.dict(os.environ, {
                "HERMES_KANBAN_TASK": card, "HERMES_KANBAN_BOARD": "default",
                "HERMES_KANBAN_RUN_ID": str(run), "HERMES_DELEGATED_CHILD_CONTEXT": "",
            }), patch.object(kanban, "read_pr", return_value=pr), \
                    patch.object(worker, "card_scratch_workspace", return_value=home), \
                    patch.object(worker, "execute", side_effect=lambda *a, **k: validate()), \
                    patch.object(worker, "signal"), patch.object(worker, "emit"):
                worker.run(args)
                self.assertEqual("blocked", board.get_task(db, card).status)
                self.assertEqual(["BLOCKED: Worker needs attention. Inspect the saved worker result before requeueing."],
                                 [comment.body for comment in board.list_comments(db, card)])
                receipt = worker.card_dir(args) / "runs" / str(run) / "worker-result.json"
                self.assertEqual({"status": "blocked", "reason": f"{PR} must be an open draft before review"},
                                 worker.load(receipt))
                pr["isDraft"] = True
                self.assertEqual([evidence], validate())

            self.assertTrue(board.unblock_task(db, card))
            spawn = Mock(return_value=None)
            with patch.object(dispatcher, "_profile_exists_fn", return_value=lambda _: True):
                result = dispatcher.dispatch_once(db, spawn_fn=spawn, max_spawn=1, board="default")
            self.assertEqual([], result.respawn_guarded)
            spawn.assert_called_once()
            task = board.get_task(db, card)
            self.assertEqual(("running", "developer", body), (task.status, task.assignee, task.body))
            self.assertEqual([PR], card_links(task.body)["pull_requests"])
            self.assertNotEqual(run, task.current_run_id)
            self.assertFalse(any(event.kind == "review_requested" for event in board.list_events(db, card)))

    def test_coordinator_rechecks_review_checkout_and_fixture_waits(self):
        from hermes_cli import kanban_db_dispatch as dispatcher, kanban_db_respawn_guard as guard

        with self.native_board() as (db, home), ExitStack() as stack:
            project = workprompts.initialize(home / "project")
            profile = "board-coordinator"
            fact = "board-checkpoint-default"
            review = board.create_task(db, title="Recover a review", assignee="implementation")
            delivery = board.claim_task(db, review, expect_assignee="implementation").current_run_id
            publication = {"pr_url": PR, "head_sha": "a" * 40, "base_branch": "main"}
            self.assertTrue(board.request_review(db, review, reviewer="independent", expected_run_id=delivery,
                                                 metadata={"pull_requests": [publication]}))
            failed = board.claim_review_task(db, review, expect_assignee="independent").current_run_id
            self.assertTrue(board.block_task(db, review, reason="Managed version probe failed", expected_run_id=failed))

            checkout_pr = PR.replace("/42", "/43")
            body = BODY + f"- Pull request: [Existing draft](<{checkout_pr}>)\n"
            checkout = board.create_task(db, title="Restore a checkout", body=body,
                                         assignee="implementation", workspace_kind="scratch")
            prior_run = board.claim_task(db, checkout, expect_assignee="implementation").current_run_id
            self.assertTrue(board.request_review(db, checkout, reviewer="independent", expected_run_id=prior_run,
                                                 metadata={"pull_requests": [{**publication, "pr_url": checkout_pr}]}))
            self.assertTrue(board.reopen_review_task(db, checkout))
            board.add_comment(db, checkout, profile, f"Historical draft {checkout_pr}")
            comment_time = board.list_comments(db, checkout)[-1].created_at
            guard_ends = comment_time + guard._RESPAWN_GUARD_PR_WINDOW

            fixture = board.create_task(db, title="Verify a supervised fixture", assignee="implementation")
            run = board.claim_task(db, fixture, expect_assignee="implementation").current_run_id
            self.assertTrue(board.block_task(db, fixture, reason="Supervised fixture not provisioned", expected_run_id=run))
            stale = "\n".join(f"{card} | Field Service follow-up" for card in (review, checkout, fixture))
            original = workprompts.edit_memory(project, profile, expected_commit=workprompts.prompt_commit(project),
                                               facts={fact: stale}, escalations={})

            def tick_at(timestamp):
                with patch.object(guard.time, "time", return_value=timestamp):
                    return dispatcher.dispatch_once(db, spawn_fn=spawn, max_spawn=1, board="default")

            # First pass reads the stale checkpoint and records current wake conditions.
            spawn = Mock(return_value=None)
            stack.enter_context(patch.object(dispatcher, "_profile_exists_fn", return_value=lambda _: True))
            stack.enter_context(patch.object(roles, "references_db", return_value=home / "kanban.db"))
            stack.enter_context(patch.object(roles, "policy", return_value={"board": "default"}))
            stack.enter_context(patch.object(roles, "board_database", return_value=home / "kanban.db"))
            self.assertEqual(stale, workprompts.read_memory(project, profile, original)["facts"][fact])
            self.assertIn((checkout, "active_pr"), tick_at(guard_ends - 1).respawn_guarded)
            spawn.assert_not_called()
            self.assertIsNone(board.get_task(db, review).current_run_id)
            roles.coordinator_attention(SimpleNamespace(action="alert", card=review, profile="independent", text="review"))
            self.assertFalse(board.get_task(db, review).title.startswith(roles.MARKER))
            roles.escalate(SimpleNamespace(action="escalate", card=fixture, profile=profile))
            held = board.get_task(db, fixture)
            rows = [f"{review} | Coordinator | recheck managed probe and writable paths",
                    f"{checkout} | Coordinator | recheck native guard after {guard_ends}",
                    f"{fixture} | Coordinator | verify operator-provisioned fixture preflight"]
            revised = workprompts.edit_memory(project, profile, expected_commit=original,
                                              facts={fact: "\n".join(rows)}, escalations={})

            # The next pass supplies a successful managed probe and an expired guard.
            # The operator's fixture prerequisite is still unmet.
            self.assertEqual(rows, workprompts.read_memory(project, profile, revised)["facts"][fact].splitlines())
            self.assertNotIn((checkout, "active_pr"), tick_at(guard_ends + 1).respawn_guarded)
            self.assertEqual(body, board.get_task(db, checkout).body)
            self.assertEqual("implementation", board.get_task(db, checkout).assignee)
            self.assertIsNotNone(board.get_task(db, checkout).current_run_id)
            self.assertTrue(board.unblock_task(db, review))
            self.assertEqual("review", board.get_task(db, review).status)
            resumed = board.claim_review_task(db, review, expect_assignee="independent")
            self.assertIsNotNone(resumed)
            self.assertIsNone(board.claim_review_task(db, review, expect_assignee="independent"))
            tick_at(guard_ends + 2)
            spawn.assert_called_once()
            handoff, = [event for event in board.list_events(db, review) if event.kind == "review_requested"]
            self.assertEqual(delivery, handoff.run_id)
            self.assertFalse(any(event.kind in {"completed", "changes_requested"}
                                 for event in board.list_events(db, review)))
            self.assertEqual(held, board.get_task(db, fixture))
            self.assertEqual([fixture], [task.id for task in board.list_tasks(db) if task.title.startswith(roles.MARKER)])
            self.assertEqual(stale, workprompts.read_memory(project, profile, original)["facts"][fact])


@unittest.skipIf(board is None, "Install the Hermes Kanban runtime for disposable-board integration")
class BoardDispositionReplayTest(unittest.TestCase):
    def test_two_passes_route_stalls_and_preserve_owned_waits(self):
        # Script the Coordinator's decisions against disposable board and memory stores.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.dict(os.environ, {"HERMES_HOME": str(root / "home")}):
                self.replay(root)

    def replay(self, root):
        project = workprompts.initialize(root / "project")
        database = root / "board.db"
        profile = "coordinator"
        fact = "board-checkpoint-test"
        claim_by = "2099-01-01T09:10:00Z"
        before_deadline = datetime.fromisoformat("2099-01-01T09:05:00Z")
        second_pass = datetime.fromisoformat("2099-01-01T09:15:00Z")
        wake_at = "2099-01-01T10:00:00Z"
        with kanban_db_connect.connect_closing(db_path=database) as db:
            parent = board.create_task(db, title="Completed prerequisite", workspace_kind="scratch")
            self.assertTrue(board.complete_task(db, parent, summary="Prerequisite met", fire_lifecycle_hook=False))
            checkout = root / "checkout"
            checkout.mkdir()
            saved_work = checkout / "saved.txt"
            saved_work.write_text("unfinished synthetic change\n")
            parked = board.create_task(db, title="Saved implementation", body=BODY,
                                       assignee="developer", parents=[parent],
                                       workspace_kind="dir", workspace_path=str(checkout),
                                       completion_contract="local-only")
            for failure in ("Synthetic keepalive error", "Synthetic deadline exhaustion"):
                run = board.claim_task(db, parked, expect_assignee="developer")
                self.assertTrue(board.block_task(db, parked, reason=failure, expected_run_id=run.current_run_id))
                if failure == "Synthetic keepalive error":
                    self.assertTrue(board.unblock_task(db, parked))
            self.assertEqual("triage", board.get_task(db, parked).status)
            settled_runs = [run.id for run in board.list_runs(db, parked)]

            healthy = board.create_task(db, title="Scheduled validation", assignee="developer")
            self.assertTrue(board.schedule_task(db, healthy, until=wake_at))
            healthy_event = board.list_events(db, healthy)[-1]
            healthy_task = board.get_task(db, healthy)
            stalled = board.create_task(db, title="Awaiting dispatch", assignee="developer")
            stalled_event = board.list_events(db, stalled)[-1]
            claimed = board.create_task(db, title="Dispatches within the window", assignee="developer")
            claimed_event = board.list_events(db, claimed)[-1]
            operator_hold = board.create_task(db, title="Needs repository access", assignee="developer")

            # First pass: route the recovered implementation and the verified operator prerequisite.
            self.assertTrue(board.specify_triage_task(db, parked))
            resumed = board.claim_task(db, parked, expect_assignee="developer")
            self.assertEqual(str(checkout), resumed.workspace_path)
            self.assertEqual("unfinished synthetic change\n", saved_work.read_text())
            self.assertTrue(board.request_review(db, parked, summary="Synthetic checkpoint verified",
                                                reviewer="reviewer", expected_run_id=resumed.current_run_id))
            self.assertEqual("review", board.get_task(db, parked).status)
            self.assertEqual("reviewer", board.get_task(db, parked).assignee)
            self.assertEqual([parent], board.parent_ids(db, parked))
            self.assertTrue(set(settled_runs).issubset(run.id for run in board.list_runs(db, parked)))
            with patch.object(roles, "references_db", return_value=database), \
                    patch.object(roles, "policy", return_value={"board": "test"}):
                held = roles.escalate(SimpleNamespace(
                    action="escalate", card=operator_hold, profile=profile,
                    question="Grant the deployment App access to the required repository.",
                    recommendation="Grant access to that repository only.",
                    after_reply="Verify access and return this card to its implementer.",
                ))
            self.assertTrue(held["blocked"])
            self.assertTrue(held["task"]["title"].startswith(roles.MARKER))
            self.assertIn(roles.OPERATOR_REQUIRED, board.list_comments(db, operator_hold)[-1].body)
            healthy_row = f"{healthy} | scheduled | developer | event {healthy_event.id} | wake {wake_at}"
            stalled_row = f"{stalled} | ready | developer | event {stalled_event.id} | claim by {claim_by}"
            claimed_row = f"{claimed} | ready | developer | event {claimed_event.id} | claim by {claim_by}"
            review_row = f"{parked} | review | reviewer | run {resumed.current_run_id} | independent decision"
            hold_row = f"{operator_hold} | blocked | operator | access required | verify grant, then unblock"
            revision = workprompts.edit_memory(
                project, profile, expected_commit=workprompts.prompt_commit(project),
                facts={fact: "\n".join([healthy_row, stalled_row, claimed_row, review_row, hold_row])}, escalations={},
            )

        # One Ready card claims between passes. The other card misses the same recorded deadline.
        with kanban_db_connect.connect_closing(db_path=database) as db:
            prior = workprompts.read_memory(project, profile, revision)["facts"][fact]
            self.assertIn(healthy_row, prior.splitlines())
            self.assertEqual([], self.missed_claims(db, prior, before_deadline))
            worker_claim = board.claim_task(db, claimed, expect_assignee="developer")
            self.assertIsNotNone(worker_claim)
            overdue = self.missed_claims(db, prior, second_pass)
            self.assertEqual([stalled], overdue)

            recovery_rows = []
            for card in overdue:
                recovery_source = BODY.replace("/issues/1>", "/issues/2>")
                implementer = board.get_task(db, card).assignee
                recovery = board.create_task(db, title="Implement the worker registration fix", body=recovery_source,
                                             assignee=implementer)
                self.assertTrue(board.link_tasks(db, recovery, card))
                self.assertEqual("todo", board.get_task(db, card).status)
                self.assertEqual("ready", board.get_task(db, recovery).status)
                self.assertEqual(implementer, board.get_task(db, recovery).assignee)
                self.assertFalse(board.get_task(db, card).title.startswith(roles.MARKER))
                recovery_rows.extend([
                    f"{card} | todo | developer | recovery {recovery} | Coordinator rechecks whether repair is verified",
                    f"{recovery} | ready | {implementer} | registration diagnosis | Coordinator checks for claim",
                ])

            self.assertLess(second_pass.timestamp(), healthy_task.scheduled_until)
            self.assertEqual(healthy_event.id, board.list_events(db, healthy)[-1].id)
            self.assertEqual(healthy_task, board.get_task(db, healthy))
            self.assertEqual(worker_claim.current_run_id, board.get_task(db, claimed).current_run_id)
            claimed_row = f"{claimed} | running | developer | run {worker_claim.current_run_id} | wait for handoff"
            rows = [healthy_row, claimed_row, review_row, hold_row, *recovery_rows]
            revision = workprompts.edit_memory(
                project, profile, expected_commit=revision,
                facts={fact: "\n".join(rows)}, escalations={},
            )
            checkpoint = workprompts.read_memory(project, profile, revision)["facts"][fact]
            self.assertEqual(rows, checkpoint.splitlines())

    @staticmethod
    def missed_claims(db, checkpoint, now):
        """Apply the replay's Ready-card rule to the saved expectation and live board evidence."""
        overdue = []
        for row in checkpoint.splitlines():
            card, status, owner, evidence, next_action = row.split(" | ")
            if status != "ready" or not next_action.startswith("claim by "):
                continue
            claim_by = datetime.fromisoformat(next_action.removeprefix("claim by "))
            if now < claim_by:
                continue
            current = board.get_task(db, card)
            latest_event = board.list_events(db, card)[-1]
            if ((current.status, current.assignee) == (status, owner)
                    and f"event {latest_event.id}" == evidence and board.latest_run(db, card) is None):
                overdue.append(card)
        return overdue


@unittest.skipIf(board is None, "Install the Hermes Kanban runtime for disposable-board integration")
@patch("worker.admit_startup", lambda **_: nullcontext(lambda: None))
class LatePublicationTest(unittest.TestCase):
    def test_native_review_retry_preserves_the_delivery_and_older_routing_runs_are_recoverable(self):
        for retry in ("unblock", "recorded"):
            with self.subTest(retry=retry):
                self.exercise_review_retry(retry=retry, claimed_delivery=True)

    def test_native_retry_rejects_an_unclaimed_delivery_even_when_its_pr_matches(self):
        self.exercise_review_retry(retry="recorded", claimed_delivery=False)

    def test_native_runless_retry_rejects_an_unclaimed_delivery(self):
        self.exercise_review_retry(retry="runless", claimed_delivery=False)

    def test_native_runless_retry_rejects_a_claimed_delivery_even_with_independent_review(self):
        for live_base in ("other", "main"):
            with self.subTest(live_base=live_base):
                self.exercise_review_retry(retry="runless", claimed_delivery=True, live_base=live_base)

    def exercise_review_retry(self, *, retry, claimed_delivery, live_base="main"):
        head = "a" * 40
        publication = {"pr_url": PR, "head_sha": head, "base_branch": "main"}
        with tempfile.TemporaryDirectory() as temporary, \
                kanban_db_connect.connect_closing(db_path=Path(temporary) / "board.db") as db:
            body = BODY + f"- Pull request: [Synthetic draft](<{PR}>)\n"
            card = board.create_task(db, title="Synthetic review retry", body=body, assignee="developer")
            delivery = board.claim_task(db, card, expect_assignee="developer").current_run_id if claimed_delivery else None
            self.assertTrue(board.request_review(db, card, reviewer="reviewer", expected_run_id=delivery,
                                                 metadata={"pull_requests": [publication]}))
            failed = board.claim_review_task(db, card, expect_assignee="reviewer").current_run_id
            self.assertTrue(board.block_task(db, card, reason="Synthetic launch failure", expected_run_id=failed))
            self.assertTrue(board.unblock_task(db, card))
            if retry != "unblock":
                self.assertTrue(board.reopen_review_task(db, card))
                summary = "Retry review." if retry == "recorded" else None
                self.assertTrue(board.request_review(db, card, reviewer="reviewer", summary=summary))
            reviewer = board.claim_review_task(db, card, expect_assignee="reviewer").current_run_id
            self.assertTrue(board.complete_task(db, card, expected_run_id=reviewer,
                                               summary="Accepted the synthetic candidate.",
                                               metadata={"approved_prs": {PR: head}}))
            snapshot = {"task": vars(board.get_task(db, card)),
                        "runs": [vars(run) for run in board.list_runs(db, card)],
                        "events": [vars(event) for event in board.list_events(db, card)]}
            with patch.object(role_evidence, "pull_request", return_value=("example/service", "42", {
                "state": "OPEN", "headRefOid": head, "baseRefName": live_base,
            })) as pull:
                if retry == "runless":
                    self.assertIsNone(roles.last_event(snapshot, "review_requested")["run_id"])
                    with self.assertRaisesRegex(WorkflowError, "latest review request has no run ID"):
                        role_evidence.all_reviewed_prs(snapshot)
                    pull.assert_not_called()
                elif claimed_delivery:
                    routing = roles.implementation_handoff(snapshot)
                    self.assertEqual(delivery, role_evidence.delivery_handoff(snapshot, routing)["id"])
                    self.assertEqual({PR: (PR, head)}, role_evidence.all_reviewed_prs(snapshot))
                    self.assertEqual(int(retry == "recorded"), pull.call_count)
                else:
                    with self.assertRaisesRegex(WorkflowError, "no unique implementation claim"):
                        role_evidence.all_reviewed_prs(snapshot)
                    pull.assert_not_called()

    def test_original_claim_reconciles(self):
        self.exercise("original")

    def test_handoff_migrates_existing_legacy_pr_link_once(self):
        self.exercise("legacy")

    def test_settled_claim_recovers(self):
        self.exercise("settled")

    def test_newer_claim_is_fenced_before_recovery(self):
        self.exercise("newer")

    def test_moved_head_requires_explicit_supersession_before_restart(self):
        self.exercise("moved")

    def test_wrong_checkout_branch_leaves_card_links_unchanged(self):
        self.exercise("wrong-branch")

    def test_wrong_checkout_head_leaves_card_links_unchanged(self):
        self.exercise("wrong-head")

    def test_wrong_checkout_origin_leaves_card_links_unchanged(self):
        self.exercise("wrong-origin")

    def test_partial_result_leaves_card_links_and_candidate_receipt_unchanged(self):
        self.exercise("partial-result")

    def exercise(self, scenario):
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            home = Path(temporary)
            database = home / "board.db"
            stack.enter_context(patch.dict(os.environ, {
                "HERMES_HOME": str(home), "HERMES_KANBAN_HOME": str(home),
                "HERMES_KANBAN_DB": str(database), "HERMES_KANBAN_TASK": "",
                "HERMES_KANBAN_WORKSPACES_ROOT": str(home / "workspaces"),
            }))
            stack.enter_context(patch.object(worker, "references_db", return_value=database))
            db = stack.enter_context(kanban_db_connect.connect_closing(db_path=database))
            body = BODY
            if scenario == "legacy":
                body += LEGACY_REFERENCES.replace("## References\n\n", f"## References\n\n- <{PR}>\n")
            card = board.create_task(db, title="Synthetic publication", body=body, assignee="developer",
                                     workspace_kind="scratch")
            workspace = home / "workspaces" / card
            workspace.mkdir(parents=True)
            checkout = workspace / "checkout"
            git(workspace, "init", "-b", "synthetic", str(checkout))
            origin = "example/other" if scenario == "wrong-origin" else "example/service"
            git(checkout, "remote", "add", "origin", f"https://github.com/{origin}.git")
            git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                "commit", "--allow-empty", "-m", "Synthetic test commit")
            head = git(checkout, "rev-parse", "HEAD")
            if scenario == "wrong-branch":
                git(checkout, "switch", "-c", "unrelated")
            if scenario == "wrong-head":
                git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                    "commit", "--allow-empty", "-m", "Different checkout commit")
            publication = {"pr_url": PR, "head_sha": head, "base_branch": "main",
                           "checkout_source": {"repository": "example/service", "branch": "synthetic"}}
            with board.write_txn(db):
                db.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (str(workspace), card))
            original = board.claim_task(db, card, expect_assignee="developer").current_run_id
            args = SimpleNamespace(card=card, run_id=original, board="test", worker="developer")
            card_dir = worker.card_dir(args)
            shared_work = card_dir / "work.json"
            worker.save(shared_work, {"run_id": 0, "reported_prs": []})
            prior_work = shared_work.read_bytes()

            def show(_):
                with kanban_db_connect.connect_closing(db_path=database) as conn:
                    return {"task": vars(board.get_task(conn, card)),
                            "runs": [vars(run) for run in board.list_runs(conn, card)],
                            "events": [vars(event) for event in board.list_events(conn, card)]}

            def route(run_args, action, task, *options):
                with kanban_db_connect.connect_closing(db_path=database) as conn:
                    if action == "request-review":
                        self.assertTrue(board.request_review(conn, task, reviewer=options[1],
                                                             summary=options[3], metadata=json.loads(options[5]),
                                                             expected_run_id=run_args.run_id))
                    elif action == "block":
                        self.assertTrue(board.block_task(conn, card, reason=options[-1],
                                                         expected_run_id=run_args.run_id))
                    else:
                        self.assertEqual("complete", action)
                        self.assertTrue(board.complete_task(conn, task, summary=options[1],
                                                            metadata=json.loads(options[3]),
                                                            expected_run_id=run_args.run_id))

            pr = {"url": PR, "state": "OPEN", "headRefOid": head, "baseRefName": "main",
                  "baseRefOid": "f" * 40, "headRefName": "synthetic", "headRepository": {"nameWithOwner": "example/service"},
                  "isDraft": True, "body": "## Verification\nSynthetic tests passed.\n"}
            result = {"status": "ready", "reason": None,
                      "links": {**card_links(BODY), "pull_requests": [PR]}}
            if scenario == "partial-result":
                result["links"] = {"pull_requests": [PR]}
            client = Mock(permission_profile="profile", approval_policy="never",
                          completed={"turn": {"status": "completed"}})
            client.start_turn.return_value = "turn"
            client.open_thread.return_value = "thread"
            client.resume_thread.return_value = "thread"
            client.messages = {"turn": json.dumps(result)}
            if scenario == "partial-result":
                corrections = ("correction-1", "correction-2")
                client.start_turn.side_effect = ("turn", *corrections)
                for correction in corrections:
                    client.completed[correction] = {"status": "completed"}
                    client.messages[correction] = client.messages["turn"]
            started, release = Event(), Event()
            publications = []
            emitted = []

            def wait_for_synthetic_turn(_client, turn, *_args, **_kwargs):
                if turn != "turn":
                    return False
                started.set()
                if not release.wait(5):
                    raise WorkflowError("Synthetic turn did not receive its release signal")
                publications.append(publication)
                return False

            def launch(*_, **__):
                worker.run(args)
                return SimpleNamespace(stdout=json.dumps(emitted[-1]))

            for name, value in {
                "read_card_data": show, "board_command": route, "review_target": lambda *_: "reviewer",
                "worker_preset": lambda *_: ("codex", "model", "Synthetic", False), "configured": lambda *_: False,
                "worker_sandbox_policy": lambda: None, "launch_configuration": lambda *_, **__: ("profile", ()),
                "codex_environment": lambda *_, **__: nullcontext({}), "project_manifest": lambda *_: None,
                "wait_for_handoff": wait_for_synthetic_turn, "emit": emitted.append,
                "app_server": lambda *_, **__: nullcontext((client, home / "socket")),
                "read_pr": lambda *_, **__: pr, "branch_tip": Mock(return_value="f" * 40), "signal": Mock(),
                "verify_reports": lambda *_, **__: [{"source": PR, "url": PR + "#issuecomment-1",
                    "sha256": "e" * 64, "candidate": {"head": head, "base": "main", "base_sha": "f" * 40}}],
            }.items():
                stack.enter_context(patch.object(worker, name, value))
            stack.enter_context(patch("kanban.read_pr", return_value=pr))
            identity = worker.workspace_identity(workspace)
            stack.enter_context(patch.object(worker, "workspace_identity", return_value=identity))
            branch_read = stack.enter_context(patch.object(worker, "command", return_value=head))
            launcher = Launcher(card, original, launch)
            launcher.install(stack, home)

            try:
                self.assertEqual("pending", launcher.wait()["status"])
                self.assertTrue(started.wait(5))
                self.assertEqual("running", board.get_task(db, card).status)
                if scenario in {"settled", "newer", "moved"}:
                    self.assertTrue(board.block_task(db, card, reason="Synthetic caller failure",
                                                     expected_run_id=original))
                if scenario == "newer":
                    self.assertTrue(board.unblock_task(db, card))
                    newer = board.claim_task(db, card, expect_assignee="developer").current_run_id
                    before_late_result = show(args)
            finally:
                release.set()

            with patch.object(role_plugin, "NAMED_WORKER_WAIT", 5):
                outcome = launcher.wait()
            launcher.launch.assert_called_once()
            if scenario == "legacy":
                self.assertEqual("ready", outcome["status"])
                self.assertEqual("review", board.get_task(db, card).status)
                expected = (BODY.replace("Synthetic issue", "example/service#1")
                            + f"- Pull request: [example/service#42](<{PR}>)\n" + LEGACY_REFERENCES)
                self.assertEqual(expected, board.get_task(db, card).body)

                edited = expected.replace("Operator text.", "Later operator edit.")
                self.assertTrue(board.edit_task(db, card, body=edited))
                worker.run(args)
                self.assertEqual("ready", emitted[-1]["status"])
                self.assertEqual(edited, board.get_task(db, card).body)

                reviewer = board.claim_review_task(db, card, expect_assignee="reviewer")
                ok, reason = board.request_changes(db, card, reason="Repeat the handoff",
                                                   expected_run_id=reviewer.current_run_id)
                self.assertTrue(ok, reason)
                repeat = board.claim_task(db, card, expect_assignee="developer").current_run_id
                with patch.dict(os.environ, {"HERMES_KANBAN_RUN_ID": str(repeat)}):
                    worker.run(SimpleNamespace(**{**vars(args), "run_id": repeat}))
                self.assertEqual("ready", emitted[-1]["status"])
                self.assertEqual("review", board.get_task(db, card).status)
                self.assertEqual(edited, board.get_task(db, card).body)
                self.assertEqual(1, board.get_task(db, card).body.count(PR))
                return
            if scenario.startswith("wrong-") or scenario == "partial-result":
                self.assertEqual("result_format_failure" if scenario == "partial-result" else "blocked",
                                 outcome["status"])
                expected_reason = ("exactly these arrays" if scenario == "partial-result"
                                   else "requires a clean checkout")
                self.assertIn(expected_reason, outcome["reason"])
                self.assertEqual("blocked", board.get_task(db, card).status)
                self.assertEqual(BODY, board.get_task(db, card).body)
                self.assertEqual(prior_work, shared_work.read_bytes())
                self.assertFalse((card_dir / "runs" / str(original) / "worker-candidate.json").exists())
                self.assertFalse(any(event.kind == "review_requested" for event in board.list_events(db, card)))
                self.assertEqual([publication], publications)
                self.assertEqual(1, sum(event.kind == "blocked" for event in board.list_events(db, card)))
                return
            if scenario != "original":
                self.assertEqual("blocked", outcome["status"])
                self.assertIn("verified publication is saved", outcome["reason"])
                self.assertEqual(BODY, board.get_task(db, card).body)
                self.assertEqual(prior_work, shared_work.read_bytes())
                receipt = card_dir / "runs" / str(original) / "worker-candidate.json"
                self.assertEqual([publication], worker.load(receipt)["pull_requests"])
                with patch.dict(os.environ, {"HERMES_KANBAN_TASK": ""}):
                    if scenario == "newer":
                        self.assertEqual(before_late_result, show(args))
                        with self.assertRaisesRegex(WorkflowError, "settled card"):
                            worker.queue_recovery(args)
                        with self.assertRaisesRegex(WorkflowError, "settled card"):
                            worker.supersede_recovery(SimpleNamespace(**vars(args), reason="Synthetic decision"))
                        self.assertEqual(newer, board.get_task(db, card).current_run_id)
                        self.assertTrue(board.reclaim_task(db, card, reason="Settle synthetic newer claim"))
                    worker.queue_recovery(args)
                    worker.queue_recovery(args)
                    self.assertEqual(1, sum(event.kind == "worker_handoff_recovery"
                                            for event in board.list_events(db, card)))
                if scenario in {"settled", "moved"}:
                    self.assertTrue(board.unblock_task(db, card))
                if scenario == "moved":
                    pr["headRefOid"] = "b" * 40
                recovery = board.claim_task(db, card, expect_assignee="developer").current_run_id
                with patch.dict(os.environ, {"HERMES_KANBAN_RUN_ID": str(recovery)}):
                    worker.run(SimpleNamespace(**{**vars(args), "run_id": recovery}))
                if scenario == "moved":
                    self.assertIn("live PR head or base differs", emitted[-1]["reason"])
                    self.assertEqual(prior_work, shared_work.read_bytes())
                    self.check_explicit_restart(db, args, show, database, client, emitted, receipt, publications, publication)
                    return
                self.assertEqual("ready", emitted[-1]["status"])
                branch_read.assert_called_once()
                self.assertEqual(original, board.latest_run(db, card).metadata["recovered_from_run"])
            else:
                self.assertEqual("ready", outcome["status"])
                branch_read.assert_not_called()

            self.assertEqual([publication], publications)
            client.start_turn.assert_called_once()
            self.assertEqual([publication], board.latest_run(db, card).metadata["pull_requests"])
            self.assertEqual([publication], worker.load(shared_work)["reported_prs"])
            self.assertEqual(board.latest_run(db, card).id, worker.load(shared_work)["run_id"])
            self.assertEqual([PR], card_links(board.get_task(db, card).body)["pull_requests"])
            self.assertIsNone(board.claim_review_task(db, card, expect_assignee="developer"))
            reviewer = board.claim_review_task(db, card, expect_assignee="reviewer")
            self.assertIsNotNone(reviewer)
            self.assertEqual({PR: {"head": head, "base": "main"}}, worker.review_receipt(show(args)))
            review = SimpleNamespace(card=card, run_id=reviewer.current_run_id, board="test", worker="reviewer")
            client.messages = {"turn": '{"status":"approved","links":null,"reason":null}'}
            with patch.dict(os.environ, {"HERMES_KANBAN_RUN_ID": str(review.run_id)}), \
                    patch.object(worker, "wait_for_handoff", return_value=False):
                worker.run(review)
            self.assertEqual("approved", emitted[-1]["status"])
            self.assertEqual("done", board.get_task(db, card).status)
            self.assertEqual({PR: head}, board.latest_run(db, card).metadata["approved_prs"])
            self.assertEqual([publication], publications)
            self.assertEqual(1, sum(event.kind == "review_requested" for event in board.list_events(db, card)))

    def check_explicit_restart(self, db, args, show, database, client, emitted, receipt, publications, publication):
        def dispatch():
            claimed = board.claim_task(db, args.card, expect_assignee="developer")
            self.assertIsNotNone(claimed)
            with patch.dict(os.environ, {"HERMES_KANBAN_RUN_ID": str(claimed.current_run_id)}):
                worker.run(SimpleNamespace(**{**vars(args), "run_id": claimed.current_run_id}))

        def restart():
            request = SimpleNamespace(card=args.card, reason="Open a fresh synthetic session")
            with patch.dict(os.environ, {"HERMES_KANBAN_TASK": ""}), \
                    patch.object(roles, "policy", return_value={"board": "test"}), \
                    patch.object(roles, "show", show), patch.object(roles, "references_db", return_value=database):
                verification = roles.restart_session(request)
                result = role_plugin.requeue_session_restart(verification, actor="coordinator")
                self.assertEqual("ready", result["status"])

        if board.get_task(db, args.card).status == "triage":
            self.assertTrue(board.specify_triage_task(db, args.card))
        else:
            self.assertTrue(board.unblock_task(db, args.card))
        dispatch()
        self.assertIn("verified publication awaiting handoff", emitted[-1]["reason"])
        client.start_turn.assert_called_once()
        decision = "The live synthetic head moved"
        source_receipt = receipt.read_bytes()
        with patch.dict(os.environ, {"HERMES_KANBAN_TASK": "", "HERMES_PROFILE": "coordinator"}):
            worker.supersede_recovery(SimpleNamespace(**vars(args), reason=decision))
        invalidation = [event for event in board.list_events(db, args.card)
                        if event.kind == "worker_handoff_superseded"]
        self.assertEqual(1, len(invalidation))
        self.assertNotIn("reason", invalidation[0].payload)
        self.assertEqual(decision, kanban.load(receipt.with_name("worker-supersession.json"))["reason"])
        self.assertEqual("coordinator", invalidation[0].payload["actor"])
        self.assertEqual(args.run_id, invalidation[0].payload["source_run"])
        self.assertEqual([publication], invalidation[0].payload["pull_requests"])

        restart()
        client.messages = {"turn": '{"status":"blocked","links":null,"reason":"Fresh session ran"}'}
        with patch.object(worker, "wait_for_handoff", return_value=False):
            dispatch()
        self.assertEqual("Fresh session ran", emitted[-1]["reason"])
        self.assertEqual(2, client.open_thread.call_count)
        client.resume_thread.assert_not_called()
        self.assertFalse((worker.card_dir(args) / worker.SESSION_RESTART).exists())
        self.assertEqual(source_receipt, receipt.read_bytes())
        self.assertEqual([publication], publications)
        self.assertFalse(any(event.kind == "review_requested" for event in board.list_events(db, args.card)))
