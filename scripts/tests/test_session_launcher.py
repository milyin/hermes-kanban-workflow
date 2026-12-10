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
        self.write_executable(self.home / "workflow-venv/bin/python", f'exec {shlex.quote(sys.executable)} "$@"\n')
        # A terminal client records its argv and waits for the operator to exit.
        binaries = self.root / "fixture-bin"
        self.write_executable(binaries / "codex", 'printf "%s " "$@"; printf "\\n"; exec cat >/dev/null\n')
        payload = json.dumps({"task": {"body": "## Worker links\n\n"
            "- Issue: [example/service#1](<https://github.com/example/service/issues/1>)\n"}})
        boards = json.dumps([{"slug": "fixture", "db_path": str(self.home / "kanban.db")}])
        self.write_executable(self.home / "bin/hermes",
                              f'if [ "$4" = boards ]; then printf "%s\\n" {shlex.quote(boards)}\n'
                              f'else printf "%s\\n" {shlex.quote(payload)}; fi\n')
        self.env = {"PATH": f"{binaries}{os.pathsep}{os.defpath}", "HOME": str(self.root)}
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

    def open_session(self, *args):
        process = subprocess.Popen([str(self.launcher), "developer", "t_123", "--board", "fixture", *args],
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
            live = {"thread_id": THREAD, "socket": str(address), "accepting": True}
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
            controller = self.open_session("--take")
            command = f"--remote unix://{address} resume {THREAD}"
            self.assertEqual(command, self.await_line(controller))
            self.assertIn("already attached", self.finish(self.open_session("--take"), 1))
            self.assertTrue(json.loads(live_path.read_text())["operator_attached"])
            self.finish(controller)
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

    def test_archived_view_and_saved_controller_do_not_send_a_turn(self):
        archive = self.home / "codex/archived_sessions" / self.rollout.name
        archive.parent.mkdir()
        self.rollout.rename(archive)
        for _ in range(2):
            self.assertEqual("User: Synthetic worker turn", self.finish(self.open_session()).strip())
        self.assertFalse((self.card / "run.lock").exists())
        operator_workspace = self.home / "kanban/operator-workspaces/fixture/t_123/developer"
        self.assertFalse(operator_workspace.exists())
        controller = self.open_session("--take")
        command = shlex.split(self.await_line(controller))
        self.assertEqual(["resume", "--no-daemon"], command[:2])
        self.assertEqual(["-C", str(operator_workspace), THREAD], command[-3:])
        self.assertTrue(operator_workspace.is_dir())
        with (self.card / "run.lock").open("a") as lease:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual("User: Synthetic worker turn", self.finish(self.open_session()).strip())
        self.finish(controller)
        with (self.card / "run.lock").open("a") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(self.initial, archive.read_text())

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
