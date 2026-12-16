"""Exercise managed worker deadlines with injected time and synthetic provider output."""

from contextlib import ExitStack, nullcontext
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import copilot_runner
import worker
import worker_contract
import worker_progress
from codex_session import Cancelled, WorkflowError
from repository import git
from worker_contract import WorkerBudget, WorkerDeadline, card_links


ISSUE = "https://github.com/example/service/issues/1"
DRAFT = "https://github.com/example/service/pull/42"
BODY = f"## Worker links\n\n- Issue: [Synthetic issue]({ISSUE})\n"
RESPONSE = '{"status":"blocked","links":null,"reason":"Synthetic result"}'


class InjectedClock:
    def __init__(self):
        self.now = 0

    def monotonic(self):
        return self.now

    def time(self):
        return 2_000_000_000 + self.now


class ManagedRunnerDeadlineTest(unittest.TestCase):
    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.clock = InjectedClock()
        self.stack.enter_context(patch.object(worker_contract, "time", self.clock))
        self.stack.enter_context(patch.object(worker_progress, "time", self.clock))
        self.activity = self.stack.enter_context(patch.object(worker_progress.ProcessActivity, "advance",
                                                            return_value=(False, False)))
        self.root = Path(self.stack.enter_context(TemporaryDirectory())).resolve()
        self.stack.enter_context(patch.object(worker, "admit_startup", return_value=nullcontext(lambda: None)))
        self.stack.enter_context(patch.object(copilot_runner, "admit_startup", return_value=nullcontext()))

    def codex(self, budget, events):
        client = Mock(approval_policy="never", sandbox="dangerFullAccess", active={"turn"}, completed={}, messages={})
        client.open_thread.return_value = "synthetic-thread"
        client.start_turn.return_value = "turn"
        client.settled.return_value = True
        notifications = iter(events)

        def receive(_timeout):
            at, kind = next(notifications)
            self.clock.now = at
            if kind == "done":
                client.active.clear()
                client.completed["turn"] = {"status": "completed"}
                client.messages["turn"] = RESPONSE
            if kind in {"tool", "replay", "repeat", "other_turn", "quiet_start"}:
                return {"method": "item/started" if kind == "quiet_start" else "item/completed", "params": {
                    "threadId": "synthetic-thread", "turnId": "other" if kind == "other_turn" else "turn",
                    "item": {"type": "commandExecution", "status": "completed",
                             "id": "replayed" if kind == "replay" else str(at),
                             "command": "synthetic" if kind in {"replay", "repeat"} else f"synthetic-{at}"},
                }}
            return {"method": "heartbeat"}

        client.receive.side_effect = receive
        with patch.object(worker, "app_server", return_value=nullcontext((client, self.root / "socket"))):
            args = SimpleNamespace(run_id=1, worker="developer")
            return worker.codex_turn(args, "developer", self.root, self.root, self.root, Mock(), "model",
                                     "synthetic instruction", {}, None, None, False, False, budget=budget)

    def copilot(self, budget, events):
        process = Mock(returncode=0)
        process.__enter__ = Mock(return_value=process)
        process.__exit__ = Mock(return_value=False)
        notifications = iter(events)
        session_id = uuid4()
        session = copilot_runner.session_events(self.root / f"copilot-{session_id.hex}" / "copilot", session_id)

        def communicate(*, timeout):
            at, kind = next(notifications)
            self.clock.now = at
            if kind == "done":
                output = {"type": "assistant.message", "data": {"content": RESPONSE}}
                return json.dumps(output).encode(), b""
            if kind == "cancel":
                raise Cancelled("Synthetic cancellation")
            session.parent.mkdir(parents=True, exist_ok=True)
            event = {
                "start": {"type": "session.start", "data": {"sessionId": str(session_id)}},
                "user": {"type": "user.message", "data": {"content": "synthetic input"}},
                "quiet_start": {"type": "tool.execution_start", "data": {"toolName": "bash", "toolCallId": "quiet",
                                                                       "arguments": {"command": "synthetic-test"}}},
            }.get(kind, {"type": "heartbeat", "data": {}})
            with session.open("a", encoding="utf-8") as file:
                if kind in {"tool", "repeat"}:
                    start = {"type": "tool.execution_start", "data": {"toolName": "bash", "toolCallId": str(at),
                             "arguments": {"command": "repeat" if kind == "repeat" else f"synthetic-{at}"}}}
                    file.write(json.dumps(start) + "\n")
                    event = {"type": "tool.execution_complete", "data": {"toolCallId": str(at), "success": True}}
                file.write(json.dumps(event) + "\n")
            raise subprocess.TimeoutExpired("synthetic-copilot", timeout)

        process.communicate.side_effect = communicate
        with patch.object(copilot_runner, "require_unsafe_host_mode"), \
                patch.object(copilot_runner, "check_cli", return_value="synthetic-copilot"), \
                patch.object(copilot_runner.subprocess, "Popen", return_value=process), \
                patch.object(copilot_runner, "stop_copilot") as stop:
            try:
                return copilot_runner.run_copilot(
                    self.root, "synthetic instruction", "model", self.root, Mock(), policy=None, private_paths=(),
                    environment={}, token="synthetic-token", role="developer", budget=budget,
                    session_id=session_id, history=self.root / "history.jsonl",
                )
            finally:
                stop.assert_called_once_with(process)

    def test_both_runners_can_finish_past_the_former_absolute_cutoff(self):
        for run in (self.codex, self.copilot):
            with self.subTest(runner=run.__name__):
                self.clock.now = 0
                events = [(1, "start"), (2, "user"), *((at, "tool") for at in range(350, 2801, 350)), (3000, "done")]
                recorded = Mock()
                result, _ = run(WorkerBudget(100, 400, report=recorded), events)
                self.assertEqual("Synthetic result", result["reason"])
                self.assertEqual(3000, self.clock.now)
                self.assertEqual(8, sum(call.args == ("command_completed",) for call in recorded.call_args_list))

    def test_heartbeats_do_not_delay_idle_or_startup_deadlines(self):
        for run in (self.codex, self.copilot):
            with self.subTest(runner=run.__name__):
                self.clock.now = 0
                with self.assertRaisesRegex(WorkerDeadline, "idle deadline"):
                    run(WorkerBudget(100, 400), [(1, "start"), (2, "user"), (200, "ping"), (405, "ping")])
        self.clock.now = 0
        with self.assertRaisesRegex(WorkerDeadline, "startup deadline"):
            self.copilot(WorkerBudget(100, 400), [(1, "start"), (101, "ping")])
        self.clock.now = 0
        with patch.object(worker, "app_server", side_effect=self.stalled_codex_startup):
            args = SimpleNamespace(worker="developer", run_id=1)
            with self.assertRaisesRegex(WorkerDeadline, "startup deadline"):
                worker.codex_turn(args, "developer", self.root, self.root, self.root, Mock(), "model", "synthetic",
                                  {}, None, None, False, False, budget=WorkerBudget(100, 400))

    def stalled_codex_startup(self, *_args, startup_timeout, **_kwargs):
        self.clock.now = 101
        startup_timeout(45)

    def test_tracked_quiet_test_advances_only_with_observed_work(self):
        for run in (self.codex, self.copilot):
            for active in (False, True):
                with self.subTest(runner=run.__name__, active=active):
                    self.clock.now = 0
                    self.activity.return_value = (active, False)
                    events = [(1, "start"), (2, "user"), (10, "quiet_start"), (300, "ping"),
                              (600, "ping"), (900, "ping"), (1000, "done")]
                    recorded = Mock()
                    budget = WorkerBudget(100, 400, report=recorded)
                    if active:
                        result, _ = run(budget, events)
                        self.assertEqual("blocked", result["status"])
                        self.assertIn(unittest.mock.call("command_active"), recorded.call_args_list)
                    else:
                        with self.assertRaisesRegex(WorkerDeadline, "idle deadline"):
                            run(budget, events)
                        self.assertNotIn(unittest.mock.call("command_active"), recorded.call_args_list)

    def test_cpu_spin_eventually_loses_its_active_command_allowance(self):
        for run in (self.codex, self.copilot):
            with self.subTest(runner=run.__name__):
                self.clock.now = 0
                self.activity.return_value = (True, False)
                events = [(1, "start"), (2, "user"), (10, "quiet_start"),
                          *((at, "ping") for at in range(350, 4201, 350))]
                with self.assertRaisesRegex(WorkerDeadline, "idle deadline"):
                    run(WorkerBudget(100, 400), events)

    def test_unique_ids_do_not_make_repeated_commands_progress(self):
        for run in (self.codex, self.copilot):
            with self.subTest(runner=run.__name__):
                self.clock.now = 0
                events = [(1, "start"), (2, "user"), (10, "repeat"), (300, "repeat"), (411, "ping")]
                with self.assertRaisesRegex(WorkerDeadline, "idle deadline"):
                    run(WorkerBudget(100, 400), events)

    def test_codex_ignores_replayed_items_and_progress_from_other_turns(self):
        with self.assertRaisesRegex(WorkerDeadline, "idle deadline"):
            self.codex(WorkerBudget(100, 400), [(100, "replay"), (300, "replay"), (400, "other_turn"), (501, "ping")])

    def test_copilot_cancellation_keeps_redacted_history(self):
        with self.assertRaisesRegex(Cancelled, "Synthetic cancellation"):
            self.copilot(WorkerBudget(100, 400), [(1, "start"), (2, "user"), (3, "cancel")])
        saved = (self.root / "history.jsonl").read_text()
        self.assertIn("synthetic input", saved)
        self.assertNotIn("synthetic-token", saved)
        self.assertEqual([], list(self.root.glob("copilot-*")))


class ProcessActivityTest(unittest.TestCase):
    def test_only_new_command_descendants_renew_direct_and_wrapped_turns(self):
        for wrapped in (False, True):
            with self.subTest(wrapped=wrapped), TemporaryDirectory() as temporary:
                proc = Path(temporary)
                clock = InjectedClock()
                clock.CLOCK_BOOTTIME = worker_progress.time.CLOCK_BOOTTIME
                clock.clock_gettime = lambda _: clock.now
                launcher = 10
                provider = 11 if wrapped else launcher

                def process(pid, parent, cpu=0, reads=0, started=0):
                    fields = ["0"] * 20
                    fields[0], fields[1], fields[11], fields[19] = "S", str(parent), str(cpu), str(started)
                    path = proc / str(pid)
                    path.mkdir(exist_ok=True)
                    (path / "stat").write_text(f"{pid} (synthetic child) " + " ".join(fields))
                    (path / "io").write_text(f"read_bytes: {reads}\n")

                with patch.multiple(worker_progress, PROC=proc, time=clock):
                    activity = worker_progress.ProcessActivity(launcher, skip_depth=int(wrapped))
                    if wrapped:
                        process(provider, launcher)
                    process(12, provider)  # Helper started during boot.
                    clock.now = 2
                    process(13, provider, started=2 * worker_progress.os.sysconf("SC_CLK_TCK"))
                    activity.refresh_baseline("2033-05-18T03:33:21+00:00")  # User message one second before polling.
                    for moment in (7, 12, 17):
                        clock.now = moment
                        if wrapped:
                            process(provider, launcher, cpu=moment, reads=moment)
                        process(12, provider, cpu=moment, reads=moment)
                        cpu = 1 if moment >= 12 else 0
                        reads = 1 if moment >= 17 else 0
                        process(13, provider, cpu=cpu, reads=reads,
                                started=2 * worker_progress.os.sysconf("SC_CLK_TCK"))
                        self.assertEqual((moment == 12, moment == 17), activity.advance())


class DeadlineContinuationTest(unittest.TestCase):
    def test_config_uses_bounded_integer_values(self):
        with patch.dict(worker_contract.os.environ, {}, clear=True):
            self.assertEqual((120, 600), worker_contract.worker_limits())
            self.assertEqual(2400, worker_contract.long_running_threshold())
            with patch.dict(worker_contract.os.environ, {"HERMES_KANBAN_WORKER_ABSOLUTE_SECONDS": "ignored",
                                                         "HERMES_KANBAN_WORKER_LONG_RUNNING_SECONDS": "0"}):
                self.assertEqual((120, 600), worker_contract.worker_limits())
                self.assertEqual(0, worker_contract.long_running_threshold())
            for key, value in (("IDLE", "0"), ("STARTUP", "inf"), ("IDLE", "1.5")):
                suffix = f"HERMES_KANBAN_WORKER_{key}_SECONDS"
                with self.subTest(key=key, value=value), patch.dict(worker_contract.os.environ, {suffix: value}):
                    with self.assertRaisesRegex(WorkflowError, suffix):
                        worker_contract.worker_limits()

    def test_requeue_preserves_edits_and_reconciles_late_publication_for_both_runners(self):
        for provider in ("codex", "copilot"):
            for published_before_timeout in (True, False):
                with self.subTest(provider=provider, published_before_timeout=published_before_timeout):
                    self.continue_worker(provider, published_before_timeout=published_before_timeout)

    def test_requeue_migrates_an_expired_receipt_and_respects_cancellation_and_used_continuations(self):
        for provider in ("codex", "copilot"):
            for stop in ("expired", "legacy_exhausted", "second_timeout", "cancelled"):
                with self.subTest(provider=provider, stop=stop):
                    self.continue_worker(provider, stop=stop)

    def test_handled_launch_and_verification_failures_allow_a_normal_retry(self):
        for failure in ("token", "draft", "crash"):
            with self.subTest(failure=failure), TemporaryDirectory() as temporary, ExitStack() as stack:
                root = Path(temporary).resolve()
                args = SimpleNamespace(run_id=1, worker="developer")
                links = {**card_links(BODY), "pull_requests": [DRAFT]}
                result = {"status": "ready", "links": None, "reason": None}
                provider = Mock(return_value=(result, json.dumps(result)))
                pulls = Mock(return_value=[{"pr_url": DRAFT, "head_sha": "a" * 40}])
                token = Mock(return_value="synthetic-token")
                preset = Mock(return_value=("copilot", "first-model", "task", False))
                stack.enter_context(patch.multiple(
                    worker, hermes_home=Mock(return_value=root), recorded_repository=Mock(return_value=None),
                    read_card_settings=Mock(return_value={}), worker_preset=preset,
                    worker_access=Mock(return_value=(None, False, None)), codex_env=Mock(return_value={}),
                    codex_environment=Mock(return_value=nullcontext({})), copilot_token=token,
                    run_copilot=provider, prepare_reported_workspace=Mock(return_value={}), reported_pr_links=pulls,
                    card_dir=Mock(return_value=root), project_manifest=Mock(return_value={}),
                ))
                checkpoint = root / "developer-deadline.json"
                if failure == "token":
                    token.side_effect = WorkflowError("Synthetic missing token")
                elif failure == "draft":
                    pulls.side_effect = WorkflowError("Synthetic PR must be a draft")
                else:
                    provider.side_effect = SystemExit("Synthetic hard crash")
                with self.assertRaises((WorkflowError, SystemExit)):
                    worker.execute(args, "developer", root, root, root, links, Mock())
                if failure == "crash":
                    self.assertEqual("running", worker.load(checkpoint)["state"])
                    self.assertEqual(1, worker.load(checkpoint)["run_id"])
                    continue
                self.assertFalse(checkpoint.exists())
                token.side_effect = None
                pulls.side_effect = None
                preset.return_value = ("copilot", "corrected-model" if failure == "token" else "first-model", "task", False)
                args.run_id = 2
                returned, _ = worker.execute(args, "developer", root, root, root, links, Mock())
                self.assertEqual(result, returned)
                self.assertFalse(checkpoint.exists())
                self.assertNotIn("Continue the timed-out run", provider.call_args.args[1])
                self.assertFalse(provider.call_args.kwargs["resume_saved"])

    def test_late_stop_during_verification_archives_saved_result(self):
        with TemporaryDirectory() as temporary, ExitStack() as stack:
            root = Path(temporary).resolve()
            first_run = root / "1"
            args = SimpleNamespace(run_id=1, worker="reviewer")
            links = {**card_links(BODY), "pull_requests": [DRAFT]}
            head = {DRAFT: {"head": "a" * 40, "base": "main", "base_sha": "b" * 40}}
            result = {"status": "approve_to_merge", "links": None, "reason": None}

            def readback(*_args):
                worker.save(first_run / "worker-stop.json", {"requested_at": 1})
                return [{"url": DRAFT + "#issuecomment-1", "candidate": head[DRAFT]}]

            provider = Mock(return_value=(result, json.dumps(result)))
            remote = Mock(side_effect=readback)
            stack.enter_context(patch.multiple(
                worker, hermes_home=Mock(return_value=root), recorded_repository=Mock(return_value=None),
                read_card_settings=Mock(return_value={}), worker_preset=Mock(return_value=("codex", "model", "task", False)),
                worker_access=Mock(return_value=(None, False, None)), codex_env=Mock(return_value={}),
                codex_environment=Mock(return_value=nullcontext({})), codex_turn=provider,
                review_candidates=Mock(return_value=head), verify_reports=remote, published_review=Mock(),
            ))
            with self.assertRaisesRegex(Cancelled, "operator stopped"):
                worker.execute(args, "reviewer", root, first_run, root, links, Mock())
            self.assertEqual("cancelled", worker.load(root / "reviewer-deadline.json")["state"])
            self.assertFalse((root / "reviewer-correction.json").exists())
            cancelled = worker.load(first_run / "worker-cancelled-correction.json")
            self.assertEqual(result, json.loads(cancelled["response"]))
            args.run_id = 2
            with self.assertRaisesRegex(WorkflowError, "explicitly cancelled"):
                worker.execute(args, "reviewer", root, root / "2", root, links, Mock())
            provider.assert_called_once()
            remote.assert_called_once()
            worker.published_review.assert_not_called()

    def test_explicit_codex_restart_can_get_a_fresh_budget_on_the_same_saved_checkout(self):
        clock = InjectedClock()
        clock.now = 2500
        workspace = Path("/synthetic-checkout")
        checkpoint = {"context": ["old"], "workspace": [str(workspace)], "state": "exhausted", "expires": clock.time() - 10}
        with patch.object(worker, "time", clock), patch.object(worker_contract, "time", clock), \
                patch.object(worker, "workspace_identity", return_value=[str(workspace)]):
            self.assertTrue(worker.resumable_checkpoint(checkpoint, ["new"], workspace, restarting=True))

    def continue_worker(self, provider, stop=None, published_before_timeout=True):
        with TemporaryDirectory() as temporary, ExitStack() as stack:
            root = Path(temporary).resolve()
            workspace = root / "checkout"
            workspace.mkdir()
            git(workspace, "init", "-b", "topic")
            git(workspace, "remote", "add", "origin", "https://github.com/example/service.git")
            saved_id = str(uuid4())
            saved_edit = workspace / "edit.txt"
            args = SimpleNamespace(run_id=1, worker="developer")
            links = card_links(BODY)
            replacement = {**links, "pull_requests": [DRAFT]}
            result = {"status": "ready", "links": replacement, "reason": None}
            clock = InjectedClock()
            pushed = []
            pull_receipt = [{"pr_url": DRAFT, "head_sha": "a" * 40}]

            def provider_turn(*positional, budget, **options):
                if args.run_id == 1:
                    saved_edit.write_text("unfinished edits")
                    if provider == "codex":
                        worker.save(root / "thread.json", {"thread_id": saved_id, "run_id": 1})
                    else:
                        options["on_launch"]()
                        copilot_id = worker.load(root / worker.COPILOT_RUN)["session_id"]
                        copilot_runner.write_history(root / worker.COPILOT_HISTORY, [
                            {"type": "session.start", "data": {"sessionId": copilot_id}},
                            {"type": "user.message", "data": {"content": "synthetic task"}},
                        ])
                    if published_before_timeout:
                        pushed.append(DRAFT)  # The remote received the draft before the worker returned its result.
                    clock.now = 600
                    raise WorkerDeadline("idle")
                self.assertEqual("unfinished edits", saved_edit.read_text())
                instruction = positional[7 if provider == "codex" else 1]
                self.assertEqual(published_before_timeout, DRAFT in instruction)
                self.assertIn("Reuse any existing publication", instruction)
                if provider == "codex":
                    self.assertEqual(saved_id, positional[10]["thread_id"])
                else:
                    self.assertTrue(options["resume_saved"])
                    self.assertIsNotNone(copilot_runner.read_history(options["history"], options["session_id"]))
                if stop == "second_timeout":
                    raise WorkerDeadline("idle")
                if stop == "cancelled":
                    raise Cancelled("Explicit cancellation")
                if not published_before_timeout:
                    pushed.append(DRAFT)
                return result, json.dumps(result)

            stack.enter_context(patch.multiple(
                worker, time=clock, hermes_home=Mock(return_value=root), recorded_repository=Mock(return_value=None),
                read_card_settings=Mock(return_value={}), worker_preset=Mock(return_value=(provider, "m", "task", False)),
                worker_access=Mock(return_value=(None, False, None)), codex_env=Mock(return_value={}),
                copilot_token=Mock(return_value="synthetic-token"),
                command=Mock(return_value=f"example/service\ttopic\t{DRAFT}" if published_before_timeout else ""),
                prepare_reported_workspace=Mock(return_value={}), reported_pr_links=Mock(return_value=pull_receipt),
                card_dir=Mock(return_value=root), project_manifest=Mock(return_value={}),
            ))
            # Keep the real filesystem workspace identity check separate from the synthetic GitHub read.
            stack.enter_context(patch.object(worker, "workspace_identity", return_value=[str(workspace), 1, 2, 3]))
            stack.enter_context(patch.object(worker_contract, "time", clock))
            stack.enter_context(patch.object(worker, "codex_environment", return_value=nullcontext({})))
            launch = stack.enter_context(patch.object(worker, "codex_turn" if provider == "codex" else "run_copilot",
                                                     side_effect=provider_turn))

            def execute():
                return worker.execute(args, "developer", root, root, workspace, links, Mock())

            first, _ = execute()
            self.assertTrue(first["continuation_available"])
            self.assertEqual("idle", first["deadline"])
            self.assertIn("saved session retained", first["reason"])
            args.run_id = 2
            if stop in {"expired", "legacy_exhausted"}:
                path = root / "developer-deadline.json"
                saved = worker.load(path)
                saved["expires"] = clock.time() + 1800
                if stop == "legacy_exhausted":
                    saved["state"] = "exhausted"
                worker.save(path, saved)
                clock.now = 2500
            if stop == "cancelled":
                with self.assertRaisesRegex(Cancelled, "Explicit cancellation"):
                    execute()
            else:
                second, metadata = execute()
                if stop == "second_timeout":
                    self.assertFalse(second["continuation_available"])
                else:
                    self.assertEqual(result, second)
                    self.assertEqual(pull_receipt, metadata["pull_requests"])
                    self.assertEqual(pull_receipt, worker.load(root / "worker-candidate.json")["pull_requests"])
            self.assertEqual([DRAFT], pushed)
            worker.command.assert_called_once()
            self.assertIn("head=example:topic", worker.command.call_args.args[0])
            if stop in {"second_timeout", "cancelled"}:
                args.run_id = 3
                with self.assertRaisesRegex(WorkflowError, "used its one continuation|explicitly cancelled"):
                    execute()
                self.assertEqual(2, launch.call_count)
