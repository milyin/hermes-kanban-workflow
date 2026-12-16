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
import worker_contract
from codex_session import WorkflowError
from host_admission import HostResourcePressure
from profile_history import database_path, history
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
        for role, status in (("developer", "ready"), ("reviewer", "approve_to_human_review")):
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
        for role, status in (("developer", "ready"), ("reviewer", "approve_to_human_review")):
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
            parse_result('{"status":"approve_to_human_review","links":null,"reason":null}', "developer")

    def test_reviewer_schema_requires_an_explicit_project_verdict(self):
        expected = ["approve_to_merge", "approve_to_human_review", "decline", "blocked"]
        self.assertEqual(expected, worker_contract.result_schema("reviewer")["properties"]["status"]["enum"])
        for verdict in expected[:-1]:
            result = {"status": verdict, "links": None, "reason": None}
            self.assertEqual(result, parse_result(json.dumps(result), "reviewer"))
            with self.assertRaisesRegex(WorkflowError, "Invalid developer worker status"):
                parse_result(json.dumps(result), "developer")
        for legacy in ("approved", "changes_requested"):
            with self.assertRaisesRegex(WorkflowError, "Invalid reviewer worker status"):
                parse_result(json.dumps({"status": legacy, "links": None, "reason": None}), "reviewer")

    def test_strict_json_rejects_duplicate_fields_constants_and_invalid_utf8(self):
        for raw in (
            '{"status":"approve_to_human_review","links":null,"reason":null,"reason":null}',
            '{"status":"approve_to_human_review","links":null,"reason":NaN}',
            b'{"status":"blocked","links":null,"reason":"\xff"}',
        ):
            with self.subTest(raw=raw), self.assertRaises(WorkflowError):
                parse_result(raw, "reviewer")


@patch("worker.admit_startup", lambda **_: nullcontext(lambda: None))
class WorkerRunTest(unittest.TestCase):
    def test_host_pressure_deferral_finishes_history_and_replays_its_receipt(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = SimpleNamespace(card="t_1", board="project", worker="developer", run_id=3)
            show = {"task": {"body": BODY}}
            error = HostResourcePressure({"metric": "available_mib", "minimum": 1024}, {"available_mib": 128})
            with patch.multiple(worker, require_dispatch=Mock(), card_dir=Mock(return_value=root),
                                hermes_home=Mock(return_value=root), files_for_run=Mock(return_value=root),
                                active_card=Mock(return_value=(show, "developer")), signal=Mock(),
                                card_scratch_workspace=Mock(return_value=root), pending_candidate=Mock(return_value=None),
                                execute=Mock(side_effect=error), defer_worker_start=Mock(), emit=Mock()):
                worker.run(args)
                worker.run(args)
                worker.execute.assert_called_once()
                worker.defer_worker_start.assert_called_once_with(args, "developer", "ready", error.result)
                self.assertEqual([error.result, error.result], [call.args[0] for call in worker.emit.call_args_list])
            with history(root) as db:
                row = db.execute("SELECT outcome, finished FROM logs").fetchone()
                self.assertEqual("host_resource_pressure", row["outcome"])
                self.assertIsNotNone(row["finished"])

    def test_saved_dispatch_restores_history_after_start_write_failure(self):
        for fail_finalize in (False, True):
            with self.subTest(fail_finalize=fail_finalize), TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                args = SimpleNamespace(card="t_1", board="project", worker="custom-audit", run_id=3)
                blocked = {"status": "blocked", "links": None, "reason": "Synthetic reason"}
                real_finish = worker.finish

                def finish_once(*args, **kwargs):
                    if fail_finalize and finish.call_count == 1:
                        raise sqlite3.OperationalError("history unavailable")
                    real_finish(*args, **kwargs)

                with patch.multiple(worker, require_dispatch=Mock(), card_dir=Mock(return_value=root),
                                    hermes_home=Mock(return_value=root), files_for_run=Mock(return_value=root),
                                    active_card=Mock(return_value=({"task": {"body": BODY}}, "developer")),
                                    card_scratch_workspace=Mock(return_value=root), signal=Mock(),
                                    pending_candidate=Mock(return_value=None), execute=Mock(return_value=(blocked, {})),
                                    route=Mock(), emit=Mock()), \
                        patch.object(worker, "begin", side_effect=sqlite3.OperationalError("history unavailable")), \
                        patch.object(worker, "finish", side_effect=finish_once) as finish:
                    worker.run(args)
                    start = worker.load(root / "worker-started.json")["started"]
                    original_finish = int((root / "worker-result.json").stat().st_mtime)
                    with history(root) as db:
                        if fail_finalize:
                            self.assertIsNone(db)
                        else:
                            original_id = db.execute("SELECT id FROM turns").fetchone()["id"]
                    worker.run(args)
                    worker.route.assert_called_once()
                    with history(root) as db:
                        rows = db.execute(
                            "SELECT id, profile, kind, started, r.finished, r.outcome, l.outcome FROM turns "
                            "JOIN reports r ON r.turn = id JOIN logs l ON l.turn = id"
                        ).fetchall()
                        self.assertEqual([("custom-audit", "worker", start, original_finish, "blocked", "blocked")],
                                         [tuple(row)[1:] for row in rows])
                        if not fail_finalize:
                            self.assertEqual(original_id, rows[0]["id"])

    def test_correction_in_same_dispatch_routes_only_the_validated_outcome(self):
        blocker = "Synthetic blocker\nSecond line"
        malformed = json.dumps({"status": "blocked", "links": None, "reason": blocker}).replace(r"\n", "\n")
        corrected = json.dumps({"status": "blocked", "links": None, "reason": blocker})
        secret = "synthetic-secret-in-an-unexpected-key"
        duplicate = f'{{"{secret}":null,"{secret}":null}}'
        schema_invalid = '{"status":"approve_to_human_review","links":null,"reason":"unexpected reason"}'
        for responses, status, diagnostic in (
            ([corrected], "blocked", None),
            ([malformed, corrected], "blocked", "Invalid control character"),
            ([schema_invalid, corrected], "blocked", "only valid for a blocked result"),
            ([duplicate, schema_invalid, malformed], "result_format_failure", "Duplicate JSON field"),
            ([malformed, WorkflowError(secret)], "result_format_failure", "Invalid control character"),
        ):
            with self.subTest(status=status, diagnostic=diagnostic), TemporaryDirectory() as temporary:
                root = Path(temporary)
                args = SimpleNamespace(card="t_1", board="project", worker="reviewer", run_id=3)
                show = {"task": {"body": BODY}}
                client = Mock(permission_profile="profile", approval_policy="never")
                client.open_thread.return_value = "thread"
                client.start_turn.side_effect = [str(index) for index in range(len(responses))]
                client.completed = {str(index): {"status": "completed"} for index in range(len(responses))}
                client.messages = {str(index): raw for index, raw in enumerate(responses)}
                waits = [raw if isinstance(raw, Exception) else False for raw in responses]
                with patch.multiple(worker, require_dispatch=Mock(), card_dir=Mock(return_value=root),
                                    hermes_home=Mock(return_value=root), files_for_run=Mock(return_value=root), active_card=Mock(return_value=(show, "reviewer")),
                                    implementation_handoff=Mock(return_value={"profile": "developer"}),
                                    card_scratch_workspace=Mock(return_value=root), signal=Mock(),
                                    worker_preset=Mock(return_value=("codex", "model", "Original task", False)),
                                    read_card_settings=Mock(return_value={}),
                                    configured=Mock(return_value=False), private_paths=Mock(return_value=()),
                                    launch_configuration=Mock(return_value=("profile", ())),
                                    worker_sandbox_policy=Mock(return_value=None),
                                    review_candidates=Mock(return_value={}), update_links=Mock(),
                                    board_command=Mock(), emit=Mock()), \
                        patch.object(worker, "codex_environment", return_value=nullcontext({})), \
                        patch.object(worker, "app_server", return_value=nullcontext((client, root / "socket"))), \
                        patch.object(worker, "wait_for_handoff", side_effect=waits) as wait:
                    worker.run(args)
                    worker.run(args)
                    receipt = worker.load(root / "worker-result.json")
                    self.assertEqual(status, receipt["status"])
                    self.assertNotIn(secret, receipt["reason"])
                    if status == "blocked":
                        self.assertEqual(blocker, receipt["reason"])
                    else:
                        self.assertIn("Worker result format failure", receipt["reason"])
                    worker.board_command.assert_called_once_with(
                        args, "block", "--", args.card,
                        "Worker needs attention. Inspect the saved worker result before requeueing.")
                    worker.update_links.assert_not_called()
                    self.assertEqual([receipt, receipt], [call.args[0] for call in worker.emit.call_args_list])
                    with history(root) as db:
                        entries = db.execute(
                            "SELECT profile, kind, r.outcome, l.outcome FROM turns "
                            "JOIN reports r ON r.turn = id JOIN logs l ON l.turn = id"
                        ).fetchall()
                        self.assertEqual([("reviewer", "worker", status, status)], [tuple(row) for row in entries])
                    self.assertNotIn(secret.encode(), database_path(root).read_bytes())
                client.open_thread.assert_called_once()
                instructions = client.open_thread.call_args.kwargs["developer_instructions"]
                self.assertIn("Sign every GitHub issue", instructions)
                self.assertEqual("reviewer", client.start_turn.call_args_list[0].kwargs["signing_profile"])
                self.assertEqual(len(responses), client.start_turn.call_count)
                self.assertEqual(1, len({call.kwargs["budget"] for call in wait.call_args_list}))
                prompts = [call.args[2] for call in client.start_turn.call_args_list]
                self.assertIn("Original task", prompts[0])
                if diagnostic:
                    self.assertIn(diagnostic, prompts[1])
                for prompt in prompts[1:]:
                    self.assertIn("Expected schema:", prompt)
                    self.assertIn("Do not use tools", prompt)
                    self.assertNotIn("Original task", prompt)
                    self.assertNotIn(secret, prompt)
                    self.assertNotIn(blocker, prompt)

    def test_live_operator_attachment_discards_the_earlier_worker_result(self):
        approved = json.dumps({"status": "approve_to_human_review", "links": None, "reason": None})
        for responses in ([approved], ["invalid JSON", approved]):
            with self.subTest(turns=len(responses)), TemporaryDirectory() as temporary:
                root = Path(temporary)
                marker = root / "live.json"
                args = SimpleNamespace(card="t_1", board="project", worker="reviewer", run_id=3)
                client = Mock(permission_profile="profile", approval_policy="never", active=set())
                turns = list(range(len(responses)))
                client.start_turn.side_effect = turns
                client.open_thread.return_value = "thread"
                client.settled.return_value = True
                client.completed = {turn: {"status": "completed"} for turn in turns}
                client.messages = dict(zip(turns, responses))

                def receive(_timeout):
                    if client.start_turn.call_count == len(turns):
                        with worker.lock(root / "join.lock"):
                            live = worker.load(marker)
                            self.assertTrue(live["accepting"])
                            worker.save(marker, {**live, "operator_attached": True})

                client.receive.side_effect = receive
                with patch.dict(os.environ, {"COPILOT_GITHUB_TOKEN": "synthetic-copilot-token"}), \
                        patch.object(worker, "worker_preset", return_value=("codex", "model", "Review policy", False)), \
                        patch.object(worker, "read_card_settings", return_value={}), \
                        patch.object(worker, "configured", return_value=False), \
                        patch.object(worker, "private_paths", return_value=()), \
                        patch.object(worker, "worker_sandbox_policy", return_value=None), \
                        patch.object(worker, "launch_configuration", return_value=("profile", ())), \
                        patch.object(worker, "codex_environment",
                                     side_effect=lambda environment, *_args, **_kwargs: nullcontext(environment)), \
                        patch.object(worker, "app_server", return_value=nullcontext((client, root / "socket"))) as server, \
                        patch.object(worker_contract, "parse_result", wraps=parse_result) as validate:
                    result, metadata = worker.execute(args, "reviewer", root, root, root, card_links(BODY), Mock())
                self.assertNotIn("COPILOT_GITHUB_TOKEN", server.call_args.args[1])
                self.assertEqual({"status": "operator_intervened", "reason": worker.OPERATOR_HOLD}, result)
                self.assertEqual({}, metadata)
                self.assertEqual(len(turns), client.start_turn.call_count)
                self.assertEqual(len(turns) - 1, validate.call_count)
                self.assertFalse(worker.load(marker)["accepting"])
                prompt = client.start_turn.call_args_list[0].args[2]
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
                    patch.dict(os.environ, {"HERMES_FIXTURE": "synthetic-host-environment",
                                            "COPILOT_GITHUB_TOKEN": "synthetic-model-token"}), \
                    patch.object(worker, "run_copilot", return_value=(parse_result(response, "developer"), response)) as copilot, \
                    patch.object(worker, "codex_turn", return_value=(parse_result(response, "reviewer"), response)) as codex:
                card = kanban.card_dir(args)
                kanban.save(card / "worker-settings.json", settings)
                worker.execute(args, "developer", card, card, card, card_links(BODY), Mock())
                worker.execute(args, "reviewer", card, card, card, card_links(BODY), Mock())
            self.assertEqual(copilot.call_args.args[2], "fixture-dev")
            self.assertIn("Profile: developer · Model: fixture-dev, max", copilot.call_args.args[1])
            self.assertEqual(copilot.call_args.kwargs["effort"], "max")
            self.assertIsNone(copilot.call_args.kwargs["policy"])
            self.assertEqual(copilot.call_args.kwargs["environment"]["HERMES_FIXTURE"], "synthetic-host-environment")
            self.assertNotIn("COPILOT_GITHUB_TOKEN", copilot.call_args.kwargs["environment"])
            self.assertEqual(copilot.call_args.kwargs["token"], "synthetic-model-token")
            self.assertEqual(codex.call_args.args[6], "fixture-review")
            self.assertEqual(codex.call_args.kwargs["effort"], "high")
            self.assertEqual(codex.call_args.args[9], worker.DEFAULT_POLICY)

    def test_interrupted_integration_hold_requires_matching_native_result_and_evidence(self):
        args = SimpleNamespace(run_id=3)
        evidence = {"verdict": "integration_material", "report": "synthetic"}
        reason = worker.INTEGRATION_HOLD[evidence["verdict"]]
        receipt = {"outcome": "blocked", "metadata": {"integration_evidence": evidence}}
        hold = {"run_id": 3, "kind": "blocked", "payload": {"reason": reason}}
        report = {"run_id": 3, "kind": "review_evidence_verified", "payload": evidence}
        card = {"runs": [{"id": 3, "outcome": "blocked"}], "events": [report, hold]}
        with patch.object(worker, "read_card_data", return_value=card):
            self.assertTrue(worker.settled_routing(args, receipt))
            card["events"] = [hold]
            self.assertFalse(worker.settled_routing(args, receipt))
            card["events"] = [report, {**hold, "payload": {"reason": "Another blocker"}}]
            self.assertFalse(worker.settled_routing(args, receipt))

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
