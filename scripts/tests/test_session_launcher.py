import fcntl
import json
import os
from pathlib import Path
import select
import shlex
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import install
import runtime_packages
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
        temporary = TemporaryDirectory(dir="/tmp")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / ".hermes-local"
        runtime_packages.deploy(runtime_packages.prepare(TEMPLATE, self.home))
        self.launcher = install.install_root_launcher(self.home, script="session.sh")
        runtime = self.home / "kanban-workflow"
        workprompts.register(self.home, workprompts.initialize(self.root / "project-workflow"))
        driver = self.root / "session_fixture.py"
        driver.write_text("""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(sys.argv.pop(1)).resolve().parent))
import worker

class FixtureClient:
    def resume_thread(self, thread_id, workspace, model, **options):
        Path(os.environ["RESUME_REQUEST"]).write_text(json.dumps({"cwd": str(workspace), **options}))
        unsafe = options.get("sandbox") == "danger-full-access"
        self.permission_profile = options.get("permissions")
        self.sandbox = "dangerFullAccess" if unsafe and not os.getenv("REFUSE_UNSAFE") else "workspaceWrite"
        return thread_id

@contextmanager
def app_server(workspace, env, log, *, lease_fd, config_overrides):
    Path(os.environ["SERVER_CONFIG"]).write_text(json.dumps(config_overrides))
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
        payload = json.dumps({
            "task": {"body": "## Worker links\n\n"
                     "- Issue: [example/service#1](<https://github.com/example/service/issues/1>)\n"},
            "runs": [{"id": 1, "profile": "developer"}, {"id": 2, "profile": "reviewer"}],
            "events": [{"kind": "claimed", "run_id": 1, "payload": {"source_status": "ready"}},
                       {"kind": "claimed", "run_id": 2, "payload": {"source_status": "review"}}],
        })
        boards = json.dumps([{"slug": "fixture", "db_path": str(self.home / "kanban.db")}])
        self.write_executable(self.home / "bin/hermes",
                              f'if [ "$4" = boards ]; then printf "%s\\n" {shlex.quote(boards)}\n'
                              f'else printf "%s\\n" {shlex.quote(payload)}; fi\n')
        self.resume_request = self.root / "resume.json"
        self.server_config = self.root / "server-config.json"
        self.env = {"PATH": f"{binaries}{os.pathsep}{os.defpath}", "HOME": str(self.root),
                    "RESUME_REQUEST": str(self.resume_request), "SERVER_CONFIG": str(self.server_config),
                    "HERMES_KANBAN_BOARD": "fixture"}
        self.card = runtime / "cards/fixture/t_123"
        self.worker = self.card / "workers/developer"
        self.worker.mkdir(parents=True)
        self.workspace = self.root / "cleaned-workspace"
        (self.worker / "thread.json").write_text(json.dumps({"thread_id": THREAD, "cwd": str(self.workspace)}))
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
        process = subprocess.Popen([str(self.launcher), worker, "t_123", "--board", "fixture", *args],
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

    def finish(self, process, expected=0):
        stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(expected, process.returncode, (stdout, stderr))
        return stdout

    def test_live_viewers_reconnect_during_worker_and_controller_leases(self):
        with socket.socket(socket.AF_UNIX) as endpoint, (self.card / "run.lock").open("a") as lease:
            address = self.root / "live.sock"
            endpoint.bind(str(address))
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

    def test_take_displays_archived_transcript_after_workspace_cleanup(self):
        archive = self.home / "codex/archived_sessions" / self.rollout.name
        archive.parent.mkdir()
        self.rollout.rename(archive)
        self.assertEqual("User: Synthetic worker turn", self.finish(self.open_session()).strip())
        self.assertFalse((self.card / "run.lock").exists())
        (self.card / "worker-settings.json").write_text(json.dumps({"developer": {"unsafe": True}}))
        controller = self.open_session("--take")
        stdout, stderr = controller.communicate(timeout=5)
        self.assertEqual(0, controller.returncode, (stdout, stderr))
        self.assertEqual("User: Synthetic worker turn", stdout.strip())
        self.assertIn("archived Codex transcript read-only", stderr)
        self.assertFalse(self.resume_request.exists())
        self.assertFalse(self.server_config.exists())
        self.assertFalse(self.rollout.exists())
        self.assertEqual(self.initial, archive.read_text())

    def test_take_opens_unarchived_thread_read_only_after_workspace_cleanup(self):
        (self.card / "worker-settings.json").write_text(json.dumps({"developer": {"unsafe": True}}))
        controller = self.open_session("--take")
        command = shlex.split(self.await_line(controller))
        self.assertEqual(["--remote", f"unix://{self.worker / 'operator.sock'}", "resume", THREAD], command)
        request = json.loads(self.resume_request.read_text())
        self.assertEqual(str(self.worker / "inspection"), request["cwd"])
        self.assertNotIn("sandbox", request)
        self.assertTrue(any('":read-only"' in option for option in json.loads(self.server_config.read_text())))
        with (self.card / "run.lock").open("a") as lease:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual("User: Synthetic worker turn", self.finish(self.open_session()).strip())
        self.finish(controller)
        with (self.card / "run.lock").open("a") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(self.initial, self.rollout.read_text())

    def test_saved_session_uses_current_override_for_each_recorded_role(self):
        self.workspace.mkdir()
        settings = self.card / "worker-settings.json"
        for run, role in enumerate(("developer", "reviewer"), 1):
            with self.subTest(role=role):
                directory = self.card / "workers" / role
                directory.mkdir(exist_ok=True)
                (directory / "thread.json").write_text(json.dumps({
                    "thread_id": THREAD, "cwd": str(self.workspace), "run_id": run,
                    **({"role": role} if role == "reviewer" else {}),
                }))
                other = "reviewer" if role == "developer" else "developer"
                for configuration in ({role: {"unsafe": True}}, {other: {"unsafe": True}}):
                    settings.write_text(json.dumps(configuration))
                    controller = self.open_session("--take", worker=role)
                    stdout, stderr = controller.communicate(timeout=5)
                    self.assertEqual(0, controller.returncode, (stdout, stderr))
                    request = json.loads(self.resume_request.read_text())
                    self.assertEqual(str(self.workspace), request["cwd"])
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
        self.workspace.mkdir()
        (self.worker / "thread.json").write_text(json.dumps({
            "thread_id": THREAD, "cwd": str(self.workspace), "role": "developer",
        }))
        (self.card / "worker-settings.json").write_text(json.dumps({"developer": {"unsafe": True}}))
        self.env["REFUSE_UNSAFE"] = "1"
        result = self.finish(self.open_session("--take"), 1)
        self.assertIn("Expected dangerFullAccess", result)
        self.assertIn("workspaceWrite", result)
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
