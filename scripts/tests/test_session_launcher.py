import fcntl
import json
import os
from pathlib import Path
import select
import shlex
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import install
import runtime_packages
import worker_settings
import workprompts


TEMPLATE = Path(__file__).resolve().parents[2]
THREAD = "12345678-1234-1234-1234-123456789abc"


def message(role, text):
    kind = "input_text" if role == "user" else "output_text"
    return json.dumps({"type": "response_item", "payload": {
        "type": "message", "role": role, "content": [{"type": kind, "text": text}],
    }}) + "\n"


class SessionLauncherTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / ".hermes-local"
        runtime_packages.deploy(runtime_packages.prepare(TEMPLATE, self.home))
        self.launcher = install.install_root_launcher(self.home, script="session.sh")
        self.workflow_launcher = install.install_root_launcher(self.home, script="workflow")
        runtime = self.home / "kanban-workflow"
        self.project = workprompts.register(self.home, workprompts.initialize(self.root / "project-workflow"))
        driver = self.root / "session_fixture.py"
        driver.write_text("""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(sys.argv.pop(1)).resolve().parent))
import worker
import github_app
import host_admission
import profile_github

host_admission.startup_lock_path = lambda: Path(os.environ["SERVER_CONFIG"]).with_name("startup.lock")
host_admission.SETTLE_SECONDS = 60 if os.getenv("STARTUP_COOLDOWN") else 0
host_admission.memory_metrics = lambda: (0, 0) if os.getenv("DEFER_STARTUP") else (None, None)
profile_github.app_config = lambda home: {}
github_app.deployment_tokens = lambda config: ("synthetic-app-installation", {})
github_app.installation_token = lambda config, repo: f"synthetic-app-installation-for-{repo}"
if os.getenv("REFUSE_APP"):
    def reject_app(config):
        raise ValueError("Synthetic App authentication failure")
    github_app.deployment_tokens = reject_app

class FixtureClient:
    def resume_thread(self, thread_id, workspace, model, **options):
        Path(os.environ["RESUME_REQUEST"]).write_text(json.dumps({"cwd": str(workspace), **options}))
        unsafe = options.get("sandbox") == "danger-full-access"
        self.permission_profile = options.get("permissions")
        self.sandbox = "dangerFullAccess" if unsafe and not os.getenv("REFUSE_UNSAFE") else "workspaceWrite"
        self.approval_policy = "on-request" if os.getenv("REFUSE_APPROVAL_POLICY") else "never"
        return thread_id

@contextmanager
def app_server(workspace, env, log, *, lease_fd, config_overrides):
    Path(os.environ["SERVER_CONFIG"]).write_text(json.dumps(config_overrides))
    Path(os.environ["SERVER_AUTH"]).write_text(json.dumps({
        "app": env.get("GH_TOKEN") == "synthetic-app-installation",
        "scoped": env.get("GH_TOKEN") == "synthetic-app-installation-for-example/service",
        "git_helper": Path(env.get("GIT_EXEC_PATH", "/nonexistent"), "git-remote-https").is_file(),
    }))
    yield FixtureClient(), log.parent / "operator.sock"

worker.app_server = app_server
sys.exit(worker.main())
""")
        python = shlex.quote(sys.executable)
        self.write_executable(self.home / "workflow-venv/bin/python",
                              f'if [ "${{2:-}}" = connect ]; then exec {python} {shlex.quote(str(driver))} "$@"; fi\n'
                              f'exec {python} "$@"\n')
        # A terminal client records its argv and waits for the operator to exit.
        binaries = self.root / "fixture-bin"
        self.write_executable(binaries / "codex", 'printf "%s " "$@"; printf "\\n"; exec cat >/dev/null\n')
        self.workspace = self.home / "kanban/boards/fixture/workspaces/t_123"
        self.payload = {
            "task": {"id": "t_123", "workspace_kind": "scratch", "workspace_path": str(self.workspace),
                     "body": "## Worker links\n\n"
                     "- Repository: [example/service](<https://github.com/example/service>)\n"
                     "- Issue: [example/service#1](<https://github.com/example/service/issues/1>)\n"},
            "runs": [{"id": 1, "profile": "developer"}, {"id": 2, "profile": "reviewer"}],
            "events": [{"kind": "claimed", "run_id": 1, "payload": {"source_status": "ready"}},
                       {"kind": "claimed", "run_id": 2, "payload": {"source_status": "review"}}],
        }
        self.card_data = self.root / "card.json"
        self.card_data.write_text(json.dumps(self.payload))
        boards = json.dumps([{"slug": "fixture", "db_path": str(self.home / "kanban.db")}])
        self.write_executable(self.home / "bin/hermes",
                              f'if [ "$4" = boards ]; then printf "%s\\n" {shlex.quote(boards)}\n'
                              f'else cat {shlex.quote(str(self.card_data))}; fi\n')
        self.resume_request = self.root / "resume.json"
        self.server_config = self.root / "server-config.json"
        self.server_auth = self.root / "server-auth.json"
        self.env = {"PATH": f"{binaries}{os.pathsep}{os.defpath}", "HOME": str(self.root), "TMPDIR": str(self.root),
                    "RESUME_REQUEST": str(self.resume_request), "SERVER_CONFIG": str(self.server_config),
                    "SERVER_AUTH": str(self.server_auth), "GH_TOKEN": "synthetic-personal-token",
                    "HERMES_KANBAN_BOARD": "fixture"}
        self.card = runtime / "cards/fixture/t_123"
        self.worker = self.card / "workers/developer"
        self.worker.mkdir(parents=True)
        (self.worker / "thread.json").write_text(json.dumps(
            {"thread_id": THREAD, "cwd": str(self.workspace), "run_id": 1, "role": "developer"}))
        self.rollout = self.home / "codex/sessions/2026/12/10" / f"rollout-fixture-{THREAD}.jsonl"
        self.rollout.parent.mkdir(parents=True)
        self.initial = json.dumps({"type": "session_meta", "payload": {"id": THREAD}}) + "\n"
        self.initial += message("user", "<environment_context>\nSynthetic workspace\n</environment_context>")
        self.initial += message("user", "Synthetic worker turn")
        self.initial += message("developer", "Hidden developer instructions")
        self.rollout.write_text(self.initial)

    def write_executable(self, path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o700)

    def open_session(self, *args, worker="developer"):
        return self.open_command(self.launcher, worker, "t_123", "--board", "fixture", *args)

    def open_command(self, *args):
        process = subprocess.Popen(args,
                                   cwd=self.root, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.close_process, process)
        return process

    @staticmethod
    def close_process(process):
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)

    def await_line(self, process):
        self.assertTrue(select.select([process.stdout], [], [], 5)[0], "session produced no output")
        line = process.stdout.readline()
        if not line:
            self.fail(f"session exited before producing output: {process.communicate(timeout=5)[1]}")
        return line.strip()

    def finish(self, process, expected=0, timeout=5):
        stdout, stderr = process.communicate(timeout=timeout)
        self.assertEqual(expected, process.returncode, (stdout, stderr))
        return stdout

    def test_live_viewers_reconnect_during_worker_and_controller_leases(self):
        with socket.socket(socket.AF_UNIX) as endpoint, (self.card / "run.lock").open("a") as lease:
            address = self.root / "live.sock"
            working_directory = Path.cwd()
            try:
                os.chdir(self.root)
                endpoint.bind(address.name)
            finally:
                os.chdir(working_directory)
            endpoint.listen()
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            live = {"thread_id": THREAD, "socket": str(address), "accepting": True,
                    "codex_permissions": "hermes_kanban_fixture"}
            live_path = self.worker / "live.json"
            live_path.write_text(json.dumps(live))
            for _ in range(2):
                viewer = self.open_session()
                self.assertEqual("User: Synthetic worker turn", self.await_line(viewer))
                viewer.terminate()
                self.finish(viewer, -15)
            self.assertEqual(live, json.loads(live_path.read_text()))
            self.assertFalse((self.worker / "operator.lock").exists())
            self.assertFalse((self.worker / "join.lock").exists())

            first = self.open_session()
            second = self.open_session()
            for viewer in (first, second):
                self.assertEqual("User: Synthetic worker turn", self.await_line(viewer))
            (self.card / "worker-settings.json").write_text(json.dumps({"developer": {"unsafe": True}}))
            controller = self.open_session("--take")
            command = f"--remote unix://{address} resume {THREAD}"
            self.assertEqual(command, self.await_line(controller))
            self.assertIn("already attached", self.finish(self.open_session("--take"), 1))
            self.assertTrue(json.loads(live_path.read_text())["operator_attached"])
            _, stderr = controller.communicate(timeout=5)
            self.assertIn("Live Codex permissions: hermes_kanban_fixture", stderr)
            self.assertIn("Saved settings apply on the next launch", stderr)
            self.assertFalse(self.resume_request.exists())
            controller = self.open_session("--take")
            self.assertEqual(command, self.await_line(controller))
            self.finish(controller)
            update = message("assistant", "Synthetic reply\x1b")
            with self.rollout.open("a") as history:
                history.write(update.rstrip("\n"))
                history.flush()
                for viewer in (first, second):
                    self.assertIsNone(viewer.poll())
                history.write("\n")
            live_path.unlink()
            for viewer in (first, second):
                self.assertEqual("Codex: Synthetic reply", self.finish(viewer).strip())
            self.assertEqual(self.initial + update, self.rollout.read_text())

    def test_archived_transcript_remains_readable_after_workspace_cleanup(self):
        archive = self.home / "codex/archived_sessions" / self.rollout.name
        archive.parent.mkdir()
        self.rollout.rename(archive)
        self.assertEqual("User: Synthetic worker turn", self.finish(self.open_session()).strip())
        self.assertFalse((self.card / "run.lock").exists())
        (self.card / "worker-settings.json").write_text(json.dumps({"developer": {"unsafe": True}}))
        self.assertIn("./workflow worker view", self.finish(self.open_session("--take"), 1))
        self.assertEqual("User: Synthetic worker turn", self.finish(self.open_session()).strip())
        self.assertFalse(self.resume_request.exists())
        self.assertFalse(self.server_config.exists())
        self.assertFalse(self.rollout.exists())
        self.assertFalse(self.workspace.exists())
        self.assertEqual(self.initial, archive.read_text())

    def test_saved_takeover_uses_the_same_managed_policy_and_app_before_and_after_cleanup(self):
        (self.project / "codex-sandbox.yaml").write_text(
            'version: 1\nfilesystem: workspace\nnetwork:\n  enabled: true\n'
            '  domains: {github.com: allow, api.github.com: allow}\n')
        (self.project / "github-app.yaml").touch()
        self.workspace.mkdir(parents=True)
        marker = self.workspace / "old-checkout"
        marker.touch()
        requests = []
        configs = []
        for cleaned in (False, True):
            with self.subTest(cleaned=cleaned):
                if cleaned:
                    shutil.rmtree(self.workspace)
                    self.payload["task"]["workspace_path"] = None
                    self.card_data.write_text(json.dumps(self.payload))
                controller = self.open_session("--take")
                command = shlex.split(self.await_line(controller))
                self.assertEqual(["--remote", f"unix://{self.worker / 'operator.sock'}", "resume", THREAD], command)
                requests.append(json.loads(self.resume_request.read_text()))
                configs.append(json.loads(self.server_config.read_text()))
                self.assertEqual(str(self.workspace), requests[-1]["cwd"])
                self.assertTrue(self.workspace.is_dir())
                self.assertEqual(not cleaned, marker.exists())
                self.assertEqual({"app": True, "scoped": False, "git_helper": True},
                                 json.loads(self.server_auth.read_text()))
                with (self.card / "run.lock").open("a") as lease:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if cleaned:
                    self.assertIn("session is busy", self.finish(self.open_session("--take"), 1, timeout=20))
                self.assertEqual("User: Synthetic worker turn", self.finish(self.open_session()).strip())
                self.finish(controller)
                with (self.card / "run.lock").open("a") as lease:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(requests[0], requests[1])
        self.assertEqual(configs[0], configs[1])
        self.assertIn('approval_policy="never"', configs[0])
        self.assertIn("features.network_proxy=true", configs[0])
        profile = "\n".join(configs[0])
        self.assertIn('extends" = ":workspace"', profile)
        self.assertIn(f'"{self.workspace / ".git"}" = "write"', profile)
        self.assertIn(f'"{self.home / "kanban.db"}" = "deny"', profile)
        self.assertIn('"api.github.com" = "allow"', profile)
        self.assertEqual(self.initial, self.rollout.read_text())

    def test_cleaned_takeover_preserves_scratch_repository_credential_scope(self):
        (self.project / "github-app.yaml").touch()
        (self.project / "scratch-credentials.yaml").write_text("repository: example/service\n")
        self.finish(self.open_session("--take"))
        self.assertEqual({"app": False, "scoped": True, "git_helper": True},
                         json.loads(self.server_auth.read_text()))

    def test_cleaned_takeover_refuses_unavailable_required_app(self):
        metadata = self.worker / "thread.json"
        metadata.write_text(json.dumps({**json.loads(metadata.read_text()), "github_app_required": True}))
        self.env["REFUSE_APP"] = "1"
        self.assertIn("Synthetic App authentication failure", self.finish(self.open_session("--take"), 1))
        self.assertFalse(self.workspace.exists())
        self.assertFalse(self.resume_request.exists())

    def test_takeover_defers_under_memory_pressure_before_workspace_recreation(self):
        self.env["DEFER_STARTUP"] = "1"
        result = json.loads(self.finish(self.open_session("--take"), os.EX_TEMPFAIL))
        self.assertEqual("host_resource_pressure", result["status"])
        self.assertEqual("available_mib", result["failed_threshold"]["metric"])
        self.assertFalse(self.workspace.exists())
        self.assertFalse(self.server_config.exists())
        self.assertEqual("User: Synthetic worker turn", self.finish(self.open_session()).strip())

    def test_workflow_take_requires_force_during_startup_cooldown(self):
        take = (self.workflow_launcher, "worker", "take", "developer", "t_123", "--board", "fixture")
        self.finish(self.open_command(*take), timeout=15)
        self.env["STARTUP_COOLDOWN"] = "1"
        deferred = json.loads(self.finish(self.open_command(*take), os.EX_TEMPFAIL, timeout=15))
        self.assertEqual("seconds_since_startup", deferred["failed_threshold"]["metric"])
        self.env["DEFER_STARTUP"] = "1"
        forced = self.finish(self.open_command(*take, "--force"), timeout=15)
        self.assertIn(f"--remote unix://{self.worker / 'operator.sock'} resume {THREAD}", forced)
        deferred = json.loads(self.finish(self.open_command(*take), os.EX_TEMPFAIL, timeout=15))
        self.assertEqual("seconds_since_startup", deferred["failed_threshold"]["metric"])

    def test_workflow_worker_view_forwards_the_board_and_rejects_force(self):
        view = (self.workflow_launcher, "worker", "view", "developer", "t_123", "--board", "fixture")
        self.assertEqual("User: Synthetic worker turn", self.finish(self.open_command(*view)).strip())
        process = self.open_command(*view, "--force")
        stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(2, process.returncode, (stdout, stderr))
        self.assertIn("unrecognized arguments: --force", stderr)
        self.assertFalse((self.card / "run.lock").exists())

    def test_workflow_worker_can_forget_copilot_history_and_still_view_the_result(self):
        (self.worker / "copilot-run.json").write_text(json.dumps({"run_id": 1}))
        history = self.worker / "copilot-events.jsonl"
        history.write_text("synthetic event")
        run = self.card / "runs" / "1"
        run.mkdir(parents=True)
        (run / "worker-response.json").write_text("synthetic Copilot result")
        for action in ("view", "forget-copilot", "view"):
            output = self.finish(self.open_command(self.workflow_launcher, "worker", action,
                                                   "developer", "t_123", "--board", "fixture"))
            self.assertEqual("synthetic Copilot result" if action == "view" else "", output.strip())
        self.assertFalse(history.exists())

    def test_takeover_refuses_symlink_and_mismatched_saved_workspace(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.workspace.parent.mkdir(parents=True)
        self.workspace.symlink_to(outside, target_is_directory=True)
        self.assertIn("Hermes-managed scratch directory", self.finish(self.open_session("--take"), 1))
        self.workspace.unlink()
        metadata = self.worker / "thread.json"
        metadata.write_text(json.dumps({**json.loads(metadata.read_text()), "cwd": str(outside)}))
        self.assertIn("does not match", self.finish(self.open_session("--take"), 1))
        self.assertFalse(self.workspace.exists())
        self.assertFalse(self.resume_request.exists())

    def test_saved_session_uses_current_override_for_each_recorded_role(self):
        settings = self.card / "worker-settings.json"
        for run, role in enumerate(("developer", "reviewer"), 1):
            with self.subTest(role=role):
                directory = self.card / "workers" / role
                directory.mkdir(exist_ok=True)
                workspace = self.workspace if role == "developer" else self.workspace / ".review" / role
                (directory / "thread.json").write_text(json.dumps({
                    "thread_id": THREAD, "cwd": str(workspace), "run_id": run,
                    **({"role": role} if role == "reviewer" else {}),
                }))
                other = "reviewer" if role == "developer" else "developer"
                for configuration in ({role: {"unsafe": True}}, {other: {"unsafe": True}}):
                    settings.write_text(json.dumps(configuration))
                    controller = self.open_session("--take", worker=role)
                    stdout, stderr = controller.communicate(timeout=5)
                    self.assertEqual(0, controller.returncode, (stdout, stderr))
                    request = json.loads(self.resume_request.read_text())
                    self.assertEqual(str(workspace), request["cwd"])
                    instructions = request["developer_instructions"]
                    self.assertIn(f"Profile: {role}", instructions)
                    self.assertNotIn("Work unattended", instructions)
                    if role in configuration:
                        self.assertEqual("danger-full-access", request["sandbox"])
                        self.assertIn("Unsafe (dangerFullAccess)", stderr)
                    else:
                        self.assertTrue(request["permissions"].startswith("hermes_kanban_"))
                        self.assertIn("managed", stderr)

    def test_saved_session_reports_rejected_unsafe_without_opening_terminal(self):
        (self.worker / "thread.json").write_text(json.dumps({
            "thread_id": THREAD, "cwd": str(self.workspace), "role": "developer",
        }))
        (self.card / "worker-settings.json").write_text(json.dumps({"developer": {"unsafe": True}}))
        self.env["REFUSE_UNSAFE"] = "1"
        result = self.finish(self.open_session("--take"), 1)
        self.assertIn("Expected dangerFullAccess", result)
        self.assertIn("workspaceWrite", result)
        self.assertNotIn("--remote", result)

    def test_cleaned_takeover_honors_the_approved_codex_preset_and_card_overrides(self):
        preset = {"agent": "codex", "model": "fixture", "unsafe": True}
        path = self.project / "developer/worker.yaml"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(preset))
        settings = self.card / "worker-settings.json"
        for approved, override, unsafe in (
            (False, {}, False),
            (True, {}, True),
            (True, {"unsafe": False}, False),
            (True, {"agent": "copilot"}, False),
        ):
            with self.subTest(approved=approved, override=override):
                if approved:
                    worker_settings.record_unsafe_grant(self.home, self.project, "developer", preset)
                settings.write_text(json.dumps({"developer": override}))
                self.assertFalse(self.workspace.exists())
                self.finish(self.open_session("--take"))
                request = json.loads(self.resume_request.read_text())
                self.assertEqual(unsafe, request.get("sandbox") == "danger-full-access")
                if not unsafe:
                    self.assertTrue(request["permissions"].startswith("hermes_kanban_"))
                shutil.rmtree(self.workspace)

    def test_saved_session_refuses_unexpected_approval_policy(self):
        self.env["REFUSE_APPROVAL_POLICY"] = "1"
        result = self.finish(self.open_session("--take"), 1)
        self.assertIn("Expected Codex approval policy 'never'", result)
        self.assertNotIn("--remote", result)

    def test_missing_history_diagnostic_without_creating_locks(self):
        self.rollout.unlink()
        self.assertIn("restore its saved history", self.finish(self.open_session(), 1))
        (self.worker / "thread.json").unlink()
        self.assertIn("Check the board, card, and worker", self.finish(self.open_session(), 1))
        self.assertFalse((self.card / "run.lock").exists())

    def test_abbreviated_take_is_rejected_before_taking_control(self):
        process = self.open_session("--t")
        stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(2, process.returncode, (stdout, stderr))
        self.assertIn("unrecognized arguments: --t", stderr)
        self.assertFalse((self.card / "run.lock").exists())
        self.assertFalse((self.worker / "operator.lock").exists())
        self.assertFalse((self.home / "kanban/operator-workspaces").exists())
