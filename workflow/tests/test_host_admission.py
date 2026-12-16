from contextlib import ExitStack, nullcontext
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import copilot_runner
import host_admission
import kanban
import worker
import worker_contract
from codex_session import WorkflowError
from worker_sandbox import DEFAULT_POLICY

try:
    from hermes_cli import kanban_db as board, kanban_db_connect
    from hermes_cli.kanban_db_respawn_guard import check_respawn_guard
except ImportError:
    board = None


class HostAdmissionTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        stack.enter_context(patch.object(host_admission, "startup_lock_path", return_value=self.root / "startup.lock"))
        self.clock = stack.enter_context(patch.object(host_admission, "time", Mock()))
        stack.enter_context(patch.object(worker_contract, "time", self.clock))
        self.clock.monotonic.return_value = 100
        self.clock.time.side_effect = self.clock.monotonic
        self.clock.sleep.side_effect = self.advance_clock
        self.metrics_original = host_admission.memory_metrics
        self.metrics = stack.enter_context(patch.object(host_admission, "memory_metrics", return_value=(4096, 0)))

    def advance_clock(self, seconds):
        self.clock.monotonic.return_value += seconds

    def enable_adaptive_policy(self):
        runtime = self.root / "kanban-workflow"
        runtime.mkdir()
        self.enterContext(patch.dict(os.environ, {"HERMES_MANAGED_DIR": str(runtime / "admission")}))
        self.enterContext(patch.object(host_admission, "hermes_home", return_value=self.root))
        return host_admission.AdmissionPolicy.configured(self.root)

    def test_run_lease_failure_defers_provider_with_healthy_memory_during_reduction(self):
        policy = self.enable_adaptive_policy()
        reduced = policy.pressure("available_mib")
        open_path = Path.open
        start_provider = Mock()

        def fail_lease(path, *args, **kwargs):
            if path == policy.directory / "workers.lock":
                raise PermissionError("synthetic lease failure")
            return open_path(path, *args, **kwargs)

        def launch():
            with host_admission.managed_run(self.root) as completed, host_admission.admit_startup():
                start_provider()
                completed()

        with patch.object(Path, "open", fail_lease), self.assertRaises(host_admission.HostResourcePressure) as refused:
            launch()
        self.assertEqual({
            "status": "host_resource_pressure", "links": None, "retryable": True,
            "failed_threshold": {"metric": "adaptive_concurrency_lease", "required": True},
            "measurements": {"lease_available": False},
        }, refused.exception.result)
        start_provider.assert_not_called()
        self.metrics.assert_not_called()
        self.assertEqual(reduced, policy.status())

        launch()
        start_provider.assert_called_once()
        self.assertTrue(policy.status()["solo_succeeded"])

    def test_only_a_successful_solo_result_allows_recovery(self):
        policy = self.enable_adaptive_policy()
        policy.clock = self.clock.time
        policy.pressure("available_mib")
        args = SimpleNamespace(run_id=1, worker="reviewer")
        links = {"repositories": [], "issues": [], "pull_requests": [], "wiki_pages": []}
        blocked = {"status": "blocked", "links": None, "reason": "synthetic blocker"}
        approved = {"status": "approved", "links": None, "reason": None}
        changes_requested = {"status": "changes_requested", "links": None, "reason": None}
        turn = Mock()
        heads = Mock(return_value={})

        def execute(result):
            turn.return_value = (result, json.dumps(result))
            return worker.execute(args, "reviewer", self.root, self.root, self.root, links, Mock())[0]

        with patch.multiple(worker, hermes_home=Mock(return_value=self.root),
                            read_card_settings=Mock(return_value={}), configured=Mock(return_value=False),
                            worker_preset=Mock(return_value=("codex", "model", "Review", False)),
                            codex_env=Mock(return_value={}), codex_environment=Mock(return_value=nullcontext({})),
                            review_candidates=heads, codex_turn=turn,
                            verify_reports=Mock(return_value=[{"url": "synthetic"}])):
            self.assertEqual(blocked, execute(blocked))
            self.advance_clock(300)
            policy.tick(lambda: True)
            self.advance_clock(300)
            self.assertEqual("reduced", policy.tick(lambda: True)["phase"])
            self.assertFalse(policy.status().get("solo_succeeded"))

            heads.side_effect = [{}, {"https://github.com/example/project/pull/1": "b" * 40}]
            with self.assertRaisesRegex(WorkflowError, "review candidates changed"):
                execute(approved)
            self.assertEqual("reduced", policy.tick(lambda: True)["phase"])

            heads.side_effect = None
            (self.root / "reviewer-correction.json").unlink()
            self.assertEqual(changes_requested, execute(changes_requested))
            self.assertEqual("trial", policy.tick(lambda: True)["phase"])

    def test_startup_is_serialized_and_followed_by_a_settling_window(self):
        policy = self.enable_adaptive_policy()
        with host_admission.admit_startup() as launched:
            with self.assertRaises(host_admission.HostResourcePressure) as refused:
                with host_admission.admit_startup():
                    self.fail("A concurrent startup was admitted")
            self.assertEqual("concurrent_startups", refused.exception.result["failed_threshold"]["metric"])
            self.metrics.assert_called_once()
            launched()
            # Simulate the first provider still running after startup.
            with self.assertRaises(host_admission.HostResourcePressure) as refused:
                with host_admission.admit_startup():
                    self.fail("Another starter used the startup snapshot")
            self.assertEqual("seconds_since_startup", refused.exception.result["failed_threshold"]["metric"])
            self.clock.monotonic.return_value += host_admission.SETTLE_SECONDS
            with host_admission.admit_startup():
                pass
            self.assertEqual(2, self.metrics.call_count)
        self.assertEqual("normal", policy.status()["phase"])

    def test_missing_metrics_use_whichever_measurement_is_available(self):
        for metrics, bad in (((None, 31), "memory_psi_some_avg10"), ((32, None), "available_mib"),
                             ((4096, None), None), ((None, 0), None), ((None, None), None)):
            with self.subTest(metrics=metrics):
                self.metrics.return_value = metrics
                self.clock.monotonic.return_value += host_admission.SETTLE_SECONDS
                if bad:
                    with self.assertRaises(host_admission.HostResourcePressure) as refused:
                        with host_admission.admit_startup():
                            self.fail("Host pressure was ignored")
                    self.assertEqual(bad, refused.exception.result["failed_threshold"]["metric"])
                else:
                    with host_admission.admit_startup():
                        pass

    def test_forced_startup_keeps_the_lease_and_updates_the_cooldown(self):
        self.metrics.return_value = (0, 100)
        with host_admission.admit_startup(force=True):
            with self.assertRaises(host_admission.HostResourcePressure) as refused:
                with host_admission.admit_startup(force=True):
                    self.fail("A concurrent forced startup was admitted")
        self.assertEqual("concurrent_startups", refused.exception.result["failed_threshold"]["metric"])
        self.metrics.assert_not_called()
        with self.assertRaises(host_admission.HostResourcePressure) as refused:
            with host_admission.admit_startup():
                self.fail("An ordinary startup skipped the cooldown after a forced startup")
        self.assertEqual("seconds_since_startup", refused.exception.result["failed_threshold"]["metric"])

    def test_linux_metrics_ignore_swap_and_report_only_sanitized_numbers(self):
        contents = {"/proc/meminfo": "MemAvailable: 524288 kB\nSwapFree: 0 kB\n",
                    "/proc/pressure/memory": "some avg10=2.50 avg60=4.25 avg300=10.14 total=971\n"}
        self.metrics.side_effect = self.metrics_original
        read_text = Path.read_text
        with patch.object(Path, "read_text", lambda path, **kwargs: contents[str(path)] if str(path) in contents else read_text(path, **kwargs)), \
                patch.dict(os.environ, {"HERMES_KANBAN_MIN_AVAILABLE_MIB": "512",
                                        "HERMES_KANBAN_MAX_MEMORY_PSI_AVG10": "3"}):
            with host_admission.admit_startup():
                pass
            self.clock.monotonic.return_value += host_admission.SETTLE_SECONDS
            contents["/proc/pressure/memory"] += "other diagnostic text"
            os.environ["HERMES_KANBAN_MAX_MEMORY_PSI_AVG10"] = "2"
            with self.assertRaises(host_admission.HostResourcePressure) as refused:
                with host_admission.admit_startup():
                    self.fail("Configured pressure limit was ignored")
        self.assertEqual({"available_mib": 512, "memory_psi_some_avg10": 2.5},
                         refused.exception.result["measurements"])

    def test_codex_defers_before_spawning_or_resuming_and_then_reuses_the_thread(self):
        policy = self.enable_adaptive_policy()
        args = SimpleNamespace(run_id=2, worker="reviewer")
        client = Mock(permission_profile="managed", approval_policy="never", completed={"turn": {"status": "completed"}})
        client.start_turn.return_value = "turn"
        client.open_thread.return_value = "new-thread"
        client.resume_thread.return_value = "saved-thread"
        client.messages = {"turn": '{"status":"approved","links":null,"reason":null}'}
        for thread in (None, {"thread_id": "saved-thread", "cwd": str(self.root)}):
            self.clock.monotonic.return_value += host_admission.SETTLE_SECONDS
            self.metrics.return_value = (64, 90)
            with self.subTest(thread=thread), \
                    patch.object(worker, "codex_permissions", return_value=({"permissions": "managed"}, ())), \
                    patch.object(worker, "app_server", return_value=nullcontext((client, self.root / "socket"))) as server, \
                    patch.object(worker, "wait_for_handoff", return_value=False):
                def turn():
                    return worker.codex_turn(args, "reviewer", self.root, self.root, self.root, Mock(), "model",
                                             "synthetic instruction", {}, DEFAULT_POLICY, thread, False, False)

                with self.assertRaises(host_admission.HostResourcePressure):
                    turn()
                decision = policy.status()
                self.assertEqual(("reduced", "available_mib"), (decision["phase"], decision["reason"]))
                server.assert_not_called()
                self.metrics.return_value = (4096, 0)
                self.assertEqual("approved", turn()[0]["status"])
                server.assert_called_once()
        client.resume_thread.assert_called_once()
        client.open_thread.assert_called_once()

    def test_copilot_defers_before_the_probe_and_launches_when_healthy(self):
        policy = self.enable_adaptive_policy()
        workspace = self.root / "checkout"
        workspace.mkdir()
        saved_work = workspace / "existing-work"
        saved_work.write_text("synthetic work")
        process = Mock(returncode=0)
        process.communicate.return_value = (b'{"status":"blocked","links":null,"reason":"synthetic"}', b"")
        with patch.object(copilot_runner, "check_cli", return_value="synthetic-copilot") as probe, \
                patch.object(copilot_runner, "require_managed_sandbox"), \
                patch.object(copilot_runner, "signal_group"), \
                patch.object(copilot_runner.subprocess, "Popen", return_value=nullcontext(process)) as spawn:
            def turn():
                return copilot_runner.run_copilot(workspace, "synthetic", "model", self.root, Mock(),
                                                 policy=DEFAULT_POLICY, private_paths=(), environment={},
                                                 token="synthetic-token", role="developer")

            self.metrics.return_value = (4096, 89)
            with self.assertRaises(host_admission.HostResourcePressure):
                turn()
            decision = policy.status()
            self.assertEqual(("reduced", "memory_psi_some_avg10"), (decision["phase"], decision["reason"]))
            probe.assert_not_called()
            spawn.assert_not_called()
            self.metrics.return_value = (4096, 0)
            self.assertEqual("synthetic", turn()[0]["reason"])
            probe.assert_called_once()
            spawn.assert_called_once()
        self.assertEqual("synthetic work", saved_work.read_text())

    def test_preflight_refuses_before_probe_or_spawn_under_sustained_pressure(self):
        self.metrics.return_value = (64, 89)
        with patch.object(copilot_runner, "time", self.clock), \
                patch.object(copilot_runner, "check_cli") as probe, \
                patch.object(copilot_runner.subprocess, "Popen") as spawn, \
                self.assertRaises(host_admission.HostResourcePressure) as refused:
            copilot_runner.preflight_copilot("model", policy=DEFAULT_POLICY, private_paths=(),
                                            environment={}, token="synthetic-token")
        probe.assert_not_called()
        spawn.assert_not_called()
        self.assertEqual("available_mib", refused.exception.result["failed_threshold"]["metric"])
        self.assertEqual(100 + host_admission.MAX_STARTUP_WAIT, self.clock.monotonic())
        self.assertGreater(self.metrics.call_count, 1)

    def test_codex_corrects_immediate_result_in_the_same_thread_after_fresh_metrics(self):
        args = SimpleNamespace(run_id=2, worker="reviewer")
        client = Mock(permission_profile="managed", approval_policy="never")
        client.open_thread.return_value = "same-thread"
        client.start_turn.side_effect = ("original", "correction")
        client.completed = {"original": {"status": "completed"}, "correction": {"status": "completed"}}
        client.messages = {"original": "malformed", "correction": '{"status":"approved","links":null,"reason":null}'}
        self.metrics.side_effect = [(4096, 0), (64, 89), (4096, 0)]
        with patch.object(worker, "time", self.clock), \
                patch.object(worker, "codex_permissions", return_value=({"permissions": "managed"}, ())), \
                patch.object(worker, "app_server", return_value=nullcontext((client, self.root / "socket"))) as server, \
                patch.object(worker, "wait_for_handoff", return_value=False):
            result, _ = worker.codex_turn(args, "reviewer", self.root, self.root, self.root, Mock(), "model",
                                          "synthetic instruction", {}, DEFAULT_POLICY, None, False, False)
        self.assertEqual("approved", result["status"])
        server.assert_called_once()
        client.open_thread.assert_called_once()
        first, second = client.start_turn.call_args_list
        self.assertEqual("synthetic instruction", first.args[2])
        self.assertIn("Return only the corrected JSON object", second.args[2])
        self.assertNotIn("synthetic instruction", second.args[2])
        self.assertEqual(3, self.metrics.call_count)
        self.assertGreater(self.clock.monotonic(), 100 + host_admission.SETTLE_SECONDS)

    def test_copilot_corrects_immediate_result_in_the_same_private_session(self):
        workspace = self.root / "checkout"
        workspace.mkdir()
        process = Mock(returncode=0)
        process.communicate.side_effect = [
            (b"malformed", b""),
            (b'{"status":"blocked","links":null,"reason":"corrected"}', b""),
        ]
        with patch.object(copilot_runner, "time", self.clock), \
                patch.object(copilot_runner, "check_cli", return_value="synthetic-copilot") as probe, \
                patch.object(copilot_runner, "require_managed_sandbox"), \
                patch.object(copilot_runner, "signal_group"), \
                patch.object(copilot_runner.subprocess, "Popen", return_value=nullcontext(process)) as spawn:
            result, _ = copilot_runner.run_copilot(workspace, "synthetic instruction", "model", self.root, Mock(),
                                                  policy=DEFAULT_POLICY, private_paths=(), environment={},
                                                  token="synthetic-token", role="developer")
        self.assertEqual("corrected", result["reason"])
        probe.assert_called_once()
        first, second = spawn.call_args_list
        original, correction = first.args[0], second.args[0]
        session = next(arg.removeprefix("--session-id=") for arg in original if arg.startswith("--session-id="))
        self.assertIn(f"--resume={session}", correction)
        self.assertIn("synthetic instruction", original[-1])
        self.assertIn("Return only the corrected JSON object", correction[-1])
        self.assertNotIn("synthetic instruction", correction[-1])
        self.assertEqual(first.kwargs["env"]["COPILOT_HOME"], second.kwargs["env"]["COPILOT_HOME"])
        self.assertEqual(2, self.metrics.call_count)
        self.assertGreaterEqual(self.clock.monotonic(), 100 + host_admission.SETTLE_SECONDS)

    def test_admission_wait_respects_the_shorter_turn_deadline(self):
        self.metrics.return_value = (64, 89)
        with self.assertRaises(host_admission.HostResourcePressure):
            with host_admission.admit_startup(wait_until=102):
                self.fail("A correction was admitted under pressure")
        self.assertEqual(102, self.clock.monotonic())

    def test_sustained_pressure_retries_only_the_saved_correction_for_both_providers(self):
        response = '{"status":"blocked","links":null,"reason":"corrected"}'
        for provider in ("copilot", "codex"):
            with self.subTest(provider=provider), ExitStack() as stack:
                root = self.root / provider
                directory, workspace = root / "worker", root / "workspace"
                for path in (directory, workspace, root / "1", root / "2"):
                    path.mkdir(parents=True)
                checkpoint = directory / "developer-correction.json"
                args = SimpleNamespace(run_id=1, worker="developer")
                links = {"repositories": [], "issues": [], "pull_requests": [], "wiki_pages": []}
                patches = {
                    "read_card_settings": Mock(return_value={}),
                    "worker_preset": Mock(return_value=(provider, "model", "Original task", False)),
                    "worker_sandbox_policy": Mock(return_value=DEFAULT_POLICY),
                    "private_paths": Mock(return_value=()),
                    "workspace_identity": Mock(return_value=[str(workspace), 1, 2, "fixture-birth"]),
                    "configured": Mock(return_value=False),
                    "codex_env": Mock(return_value={}),
                    "copilot_token": Mock(return_value="synthetic-token"),
                    "codex_environment": Mock(return_value=nullcontext({"GH_TOKEN": "synthetic-publication"})),
                    "time": self.clock,
                }
                stack.enter_context(patch.multiple(worker, **patches))

                def pressure():
                    self.metrics.return_value = (64, 89)

                def complete_initial(*_, **__):
                    pressure()
                    return b"malformed", b""

                if provider == "copilot":
                    initial, corrected = Mock(returncode=0), Mock(returncode=0)
                    initial.communicate.side_effect = complete_initial
                    corrected.communicate.return_value = (response.encode(), b"")
                    stack.enter_context(patch.multiple(copilot_runner, time=self.clock,
                                                        check_cli=Mock(return_value="copilot"),
                                                        require_managed_sandbox=Mock(), signal_group=Mock()))
                    spawn = stack.enter_context(patch.object(copilot_runner.subprocess, "Popen", side_effect=[
                        nullcontext(initial), nullcontext(corrected),
                    ]))
                else:
                    client = Mock(permission_profile="managed", approval_policy="never")
                    client.open_thread.return_value = client.resume_thread.return_value = "same-thread"
                    client.start_turn.side_effect = ["initial", "correction"]
                    client.completed = {"initial": {"status": "completed"}, "correction": {"status": "completed"}}
                    client.messages = {"initial": "malformed", "correction": response}

                    def wait(_client, turn, *_args, **_kwargs):
                        if turn == "initial":
                            pressure()
                        return False

                    stack.enter_context(patch.multiple(
                        worker, codex_permissions=Mock(return_value=({"permissions": "managed"}, ())),
                        app_server=Mock(return_value=nullcontext((client, root / "socket"))), wait_for_handoff=wait,
                    ))

                def execute():
                    return worker.execute(args, "developer", directory, root / str(args.run_id), workspace, links, Mock())

                self.advance_clock(host_admission.SETTLE_SECONDS)
                self.metrics.return_value = (4096, 0)
                with self.assertRaises(host_admission.HostResourcePressure):
                    execute()
                saved = kanban.load(checkpoint)
                self.assertEqual(0, saved["pending"]["attempt"])
                if provider == "copilot":
                    first = spawn.call_args.kwargs
                    session = Path(first["env"]["COPILOT_HOME"])
                    self.assertTrue(session.is_dir())
                    (session / "test-session").touch()
                    spawn.assert_called_once()

                args.run_id = 2
                self.metrics.return_value = (4096, 0)
                self.assertEqual("corrected", execute()[0]["reason"])
                self.assertEqual(response, kanban.load(checkpoint)["response"])
                if provider == "copilot":
                    _, correction = spawn.call_args_list
                    argv = correction.args[0]
                    self.assertIn(f"--resume={saved['session_id']}", argv)
                    self.assertIn("--deny-tool=shell", argv)
                    self.assertNotIn("GH_TOKEN", correction.kwargs["env"])
                    self.assertEqual(str(session), correction.kwargs["env"]["COPILOT_HOME"])
                    self.assertFalse(session.exists())
                    prompt = argv[-1]
                else:
                    client.open_thread.assert_called_once()
                    self.assertEqual("same-thread", client.resume_thread.call_args.args[0])
                    self.assertEqual(2, client.start_turn.call_count)
                    prompt = client.start_turn.call_args.args[2]
                self.assertIn("Return only the corrected JSON object", prompt)
                self.assertNotIn("Original task", prompt)

    def test_corrected_review_reuses_saved_response_after_verification_and_routing_failures(self):
        response = '{"status":"approved","links":null,"reason":null}'
        pr = "https://github.com/example/project/pull/1"
        links = {"repositories": [], "issues": [], "pull_requests": [pr], "wiki_pages": []}
        heads = {pr: {"head": "a" * 40, "base": "main", "base_sha": "f" * 40}}
        args = SimpleNamespace(run_id=1, worker="reviewer", board="test", card="t_abc")
        card = self.root / "card"
        workspace = self.root / "workspace"
        workspace.mkdir()
        directory = worker.worker_directory(card, args.worker)
        checkpoint = directory / "reviewer-correction.json"
        initial, corrected = Mock(returncode=0), Mock(returncode=0)

        def malformed(*_, **__):
            self.metrics.return_value = (64, 89)
            return b"malformed", b""

        initial.communicate.side_effect = malformed
        corrected.communicate.return_value = (response.encode(), b"")
        lookup = Mock(side_effect=[
            heads, heads, WorkflowError("Transient PR head lookup failure"), heads, heads, heads, heads,
        ])
        board_command = Mock()
        board_command.side_effect = [
            None, WorkflowError("Transient board write failure"), None,
        ]
        with ExitStack() as stack:
            stack.enter_context(patch.multiple(
                worker, require_dispatch=Mock(), card_dir=Mock(return_value=card), signal=Mock(),
                active_card=Mock(return_value=({"task": {}, "runs": []}, "reviewer")),
                read_card_data=Mock(return_value={"runs": []}),
                card_links=Mock(return_value=links), card_scratch_workspace=Mock(return_value=workspace),
                implementation_handoff=Mock(return_value={"id": 50, "profile": "developer"}),
                review_receipt=Mock(return_value=heads), review_candidates=lookup, board_command=board_command,
                verify_reports=Mock(return_value=[{"source": pr, "candidate": heads[pr]}]),
                restore_implementer=Mock(), update_links=Mock(), defer_worker_start=Mock(),
                begin=Mock(), finish=Mock(), emit=Mock(),
                read_card_settings=Mock(return_value={}),
                worker_preset=Mock(return_value=("copilot", "model", "Original task", False)),
                worker_sandbox_policy=Mock(return_value=DEFAULT_POLICY), private_paths=Mock(return_value=()),
                workspace_identity=Mock(return_value=[str(workspace), 1, 2, "fixture-birth"]),
                configured=Mock(return_value=False), codex_env=Mock(return_value={}),
                copilot_token=Mock(return_value="synthetic-token"),
                codex_environment=Mock(return_value=nullcontext({})), time=self.clock,
            ))
            stack.enter_context(patch.multiple(copilot_runner, time=self.clock,
                                               check_cli=Mock(return_value="copilot"),
                                               require_managed_sandbox=Mock(), signal_group=Mock()))
            spawn = stack.enter_context(patch.object(copilot_runner.subprocess, "Popen", side_effect=[
                nullcontext(initial), nullcontext(corrected),
            ]))
            worker.run(args)
            self.assertEqual("host_resource_pressure", worker.emit.call_args.args[0]["status"])
            session = Path(spawn.call_args.kwargs["env"]["COPILOT_HOME"])
            self.assertTrue(session.exists())
            self.assertEqual(50, kanban.load(checkpoint)["implementation_run_id"])

            args.run_id = 2
            self.metrics.return_value = (4096, 0)
            worker.run(args)
            self.assertEqual("Transient PR head lookup failure", worker.emit.call_args.args[0]["reason"])
            self.assertFalse(session.exists())
            self.assertEqual(response, kanban.load(checkpoint)["response"])

            args.run_id = 3
            worker.run(args)
            self.assertEqual("Transient board write failure", worker.emit.call_args.args[0]["reason"])
            self.assertEqual(response, kanban.load(checkpoint)["response"])

            args.run_id = 4
            worker.run(args)
            self.assertEqual("approved", worker.emit.call_args.args[0]["status"])
            self.assertFalse(checkpoint.exists())
            self.assertEqual(2, spawn.call_count)
            self.assertEqual(2, worker.copilot_token.call_count)
            self.assertEqual(7, lookup.call_count)
            worker.restore_implementer.assert_called_once_with(args, "developer", completed=True)

    def test_new_developer_receipt_replaces_corrected_approval_for_previous_head(self):
        approval = '{"status":"approved","links":null,"reason":null}'
        changes = '{"status":"changes_requested","links":null,"reason":null}'
        pr = "https://github.com/example/project/pull/1"
        links = {"repositories": [], "issues": [], "pull_requests": [pr], "wiki_pages": []}
        old_heads = {pr: {"head": "a" * 40, "base": "main", "base_sha": "f" * 40}}
        new_heads = {pr: {**old_heads[pr], "head": "b" * 40}}
        directory = self.root / "reviewer"
        directory.mkdir()
        checkpoint = directory / "reviewer-correction.json"
        args = SimpleNamespace(run_id=2, worker="reviewer")
        lookup = Mock(return_value=old_heads)

        def finish_review(*_args, **kwargs):
            self.assertIsNone(kwargs["continuation"])
            if args.run_id == 2:
                kwargs["save_corrected_response"](approval)
                lookup.return_value = new_heads
                return worker_contract.parse_result(approval, "reviewer"), approval
            return worker_contract.parse_result(changes, "reviewer"), changes

        with patch.multiple(worker, review_candidates=lookup, run_copilot=Mock(side_effect=finish_review),
                            verify_reports=Mock(return_value=[{"source": pr}]),
                            read_card_settings=Mock(return_value={}),
                            worker_preset=Mock(return_value=("copilot", "model", "Review the delivery", False)),
                            worker_sandbox_policy=Mock(return_value=DEFAULT_POLICY), private_paths=Mock(return_value=()),
                            configured=Mock(return_value=False), codex_env=Mock(return_value={}),
                            copilot_token=Mock(return_value="synthetic-token"),
                            codex_environment=Mock(return_value=nullcontext({}))):
            def execute(receipt, implementation):
                return worker.execute(args, "reviewer", directory, self.root, self.root, links, Mock(),
                                      expected_review=receipt, implementation_run_id=implementation)

            with self.assertRaisesRegex(WorkflowError, "review candidates changed during review"):
                execute(old_heads, 1)
            self.assertEqual(approval, kanban.load(checkpoint)["response"])

            args.run_id = 4
            with self.assertRaisesRegex(WorkflowError, "PR head or base changed after the Developer handoff"):
                execute(old_heads, 3)
            self.assertEqual(1, kanban.load(checkpoint)["implementation_run_id"])
            worker.run_copilot.assert_called_once()

            result, metadata = execute(new_heads, 3)
            self.assertEqual("changes_requested", result["status"])
            self.assertEqual("changes_requested", metadata["review_evidence"]["verdict"])
            self.assertEqual(2, worker.run_copilot.call_count)
            self.assertEqual(changes, kanban.load(checkpoint)["response"])

    def test_new_delivery_retires_pending_copilot_session(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                session = uuid4()
                private = copilot_runner.copilot_session_path(session, False, self.root)
                private.mkdir(mode=0o700)
                checkpoint = self.root / "reviewer-correction.json"
                state = {"pending": {"attempt": 0, "diagnostic": "Malformed JSON"}, "session_id": str(session)}
                kanban.save(self.root / "copilot-run.json", {"run_id": 2, "host_mode": False})
                if not legacy:
                    state.update(implementation_run_id=1, agent="copilot", host_mode=False)
                kanban.save(checkpoint, state)
                self.assertFalse(worker.retire_obsolete_review(self.root, checkpoint, state, 1))
                self.assertTrue(private.exists())
                self.assertTrue(worker.retire_obsolete_review(self.root, checkpoint, state, 3))
                self.assertFalse(private.exists())
                self.assertFalse(checkpoint.exists())

    def test_fresh_codex_review_opens_new_thread_after_admission_deferral(self):
        response = '{"status":"approved","links":null,"reason":null}'
        pr = "https://github.com/example/project/pull/1"
        links = {"repositories": [], "issues": [], "pull_requests": [pr], "wiki_pages": []}
        heads = {pr: {"head": "b" * 40, "base": "main", "base_sha": "f" * 40}}
        directory = self.root / "reviewer"
        directory.mkdir()
        checkpoint = directory / "reviewer-correction.json"
        kanban.save(checkpoint, {"implementation_run_id": 1, "response": response, "links": links})
        old_thread = {"thread_id": "old-thread", "cwd": str(self.root), "role": "reviewer", "run_id": 2}
        kanban.save(directory / "thread.json", old_thread)
        client = Mock(permission_profile="managed", approval_policy="never", completed={"turn": {"status": "completed"}})
        client.open_thread.return_value = "fresh-thread"
        client.start_turn.return_value = "turn"
        client.messages = {"turn": response}

        with patch.multiple(worker, review_candidates=Mock(return_value=heads), read_card_settings=Mock(return_value={}),
                            verify_reports=Mock(return_value=[{"source": pr}]),
                            worker_preset=Mock(return_value=("codex", "model", "Review the delivery", False)),
                            worker_sandbox_policy=Mock(return_value=DEFAULT_POLICY), configured=Mock(return_value=False),
                            codex_env=Mock(return_value={}), codex_environment=Mock(return_value=nullcontext({})),
                            codex_permissions=Mock(return_value=({"permissions": "managed"}, ())),
                            app_server=Mock(return_value=nullcontext((client, self.root / "socket"))),
                            wait_for_handoff=Mock(return_value=False), time=self.clock):
            def execute(run_id):
                args = SimpleNamespace(run_id=run_id, worker="reviewer")
                return worker.execute(args, "reviewer", directory, self.root, self.root, links, Mock(),
                                      expected_review=heads, implementation_run_id=3)

            self.metrics.return_value = (64, 89)
            with self.assertRaises(host_admission.HostResourcePressure):
                execute(4)
            worker.app_server.assert_not_called()
            self.assertFalse(checkpoint.exists())
            self.assertEqual({**old_thread, "superseded_for_review": True}, kanban.saved_thread(directory))

            self.metrics.return_value = (4096, 0)
            result, metadata = execute(5)
            self.assertEqual("approved", result["status"])
            self.assertEqual({pr: heads[pr]["head"]}, metadata["approved_prs"])
            client.open_thread.assert_called_once()
            client.resume_thread.assert_not_called()
            self.assertIn("Review the delivery", client.start_turn.call_args.args[2])
            self.assertEqual("fresh-thread", kanban.saved_thread(directory)["thread_id"])
            self.assertNotIn("superseded_for_review", kanban.saved_thread(directory))


@unittest.skipIf(board is None, "Install the Hermes Kanban runtime for disposable-board integration")
class NativePressureRetryTest(unittest.TestCase):
    def test_ready_and_review_deferrals_preserve_assignment_budget_and_existing_run(self):
        with TemporaryDirectory() as temporary, ExitStack() as stack:
            database = Path(temporary) / "kanban.db"
            db = stack.enter_context(kanban_db_connect.connect_closing(db_path=database))
            stack.enter_context(patch.object(kanban, "references_db", return_value=database))
            other = board.create_task(db, title="Existing run", assignee="developer")
            existing = board.claim_task(db, other).current_run_id
            for lane, profile in (("ready", "developer"), ("review", "reviewer")):
                with self.subTest(lane=lane):
                    card = board.create_task(db, title="Synthetic", assignee="developer")
                    if lane == "review":
                        implementation = board.claim_task(db, card).current_run_id
                        self.assertTrue(board.request_review(db, card, reviewer=profile, expected_run_id=implementation))
                        claim = board.claim_review_task
                    else:
                        claim = board.claim_task
                    run = claim(db, card).current_run_id
                    db.execute("UPDATE tasks SET consecutive_failures = 2 WHERE id = ?", (card,))
                    args = SimpleNamespace(card=card, run_id=run, worker=profile)
                    refused = host_admission.HostResourcePressure({"metric": "available_mib", "minimum": 1024},
                                                                 {"available_mib": 128}).result
                    role = "reviewer" if lane == "review" else "developer"
                    worker.route(args, {}, role, refused, {})
                    task = board.get_task(db, card)
                    self.assertEqual((lane, profile, None, 2),
                                     (task.status, task.assignee, task.current_run_id, task.consecutive_failures))
                    latest = next(item for item in board.list_runs(db, card) if item.id == run)
                    self.assertEqual("spawn_failed", latest.outcome)
                    event = board.list_events(db, card)[-1]
                    self.assertEqual("host_resource_pressure", event.kind)
                    self.assertEqual(refused["failed_threshold"], event.payload["failed_threshold"])
                    with patch.dict(os.environ, {"HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS": "300"}):
                        self.assertEqual("infrastructure_cooldown", check_respawn_guard(db, card, lane=lane))
                        db.execute("UPDATE task_runs SET ended_at = ended_at - 301 WHERE id = ?", (run,))
                        self.assertIsNone(check_respawn_guard(db, card, lane=lane))
                    successor = claim(db, card).current_run_id
                    self.assertNotEqual(run, successor)
                    with self.assertRaisesRegex(WorkflowError, "claim changed"):
                        worker.route(args, {}, role, refused, {})
                    self.assertEqual(successor, board.get_task(db, card).current_run_id)
                    self.assertEqual(existing, board.get_task(db, other).current_run_id)
