"""Saved-session handoff with a disposable board and a local synthetic model."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import pty
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import install
import runtime_packages
import workprompts

try:
    from hermes_cli import kanban_db as board, kanban_db_connect
except ImportError:
    board = None


TEMPLATE = Path(__file__).resolve().parents[2]
COPILOT = shutil.which("copilot")
CONTEXT = "synthetic blue notebook"
RECALLED = "Recalled the synthetic notebook"
BLOCKED = {"status": "blocked", "links": None, "reason": "Synthetic dispatch blocker"}
BODY = (
    "## Worker links\n\n"
    "- Issue: [Synthetic issue](<https://github.com/example/project/issues/1>)\n"
)


class Model(BaseHTTPRequestHandler):
    def do_POST(self):
        if not self.server.release_dispatch.wait(timeout=45):
            self.send_error(503, "Synthetic dispatch gate timed out")
            return
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = message["messages"]
        if "recall the notebook" in str(messages[-1]):
            reply = RECALLED if any(CONTEXT in str(turn) for turn in messages[:-1]) else "Context missing"
        else:
            reply = json.dumps(self.server.result)
        if message.get("stream"):
            def chunk(delta, reason=None):
                return {"id": "test", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4.1",
                        "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}

            payload = "".join("data: " + json.dumps(item) + "\n\n" for item in
                              (chunk({"role": "assistant", "content": reply}), chunk({}, "stop")))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write((payload + "data: [DONE]\n\n").encode())
        else:
            payload = {"id": "test", "object": "chat.completion", "created": 1, "model": "gpt-4.1",
                       "choices": [{"index": 0, "message": {"role": "assistant", "content": reply},
                                    "finish_reason": "stop"}],
                       "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

    def log_message(self, *_):
        pass


@unittest.skipUnless(os.environ.get("TEST_COPILOT_TAKEOVER") == "1" and COPILOT and board,
                     "Set TEST_COPILOT_TAKEOVER=1 on a host with Hermes and Copilot CLI")
class CopilotTakeoverTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / ".hermes-local"
        runtime_packages.deploy(runtime_packages.prepare(TEMPLATE, self.home))
        self.launcher = install.install_root_launcher(self.home, script="session.sh")
        self.runtime = self.home / "kanban-workflow"
        config = workprompts.initialize(self.root / "project-workflow")
        workprompts.register(self.home, config)
        (config / "board.yaml").write_text("review_profile: reviewer\n")
        (config / "developer/worker.yaml").write_text(f"agent: copilot\nmodel: gpt-4.1\nprompt: Remember {CONTEXT}.\n")
        self.executable(self.home / "workflow-venv/bin/python", f'exec {shlex.quote(sys.executable)} "$@"\n')
        hermes_source = Path(board.__file__).resolve().parents[1]
        self.executable(self.home / "bin/hermes", f'export PYTHONPATH={shlex.quote(str(hermes_source))}\n'
                        f'exec {shlex.quote(sys.executable)} -m hermes_cli.main "$@"\n')

        self.model = model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        model.result = BLOCKED
        model.release_dispatch = threading.Event()
        self.addCleanup(model.server_close)
        self.addCleanup(model.shutdown)
        threading.Thread(target=model.serve_forever, daemon=True).start()
        self.executable(self.home / "bin/copilot",
                        "unset COPILOT_GITHUB_TOKEN\n"
                        f"export COPILOT_PROVIDER_BASE_URL=http://127.0.0.1:{model.server_port}/v1\n"
                        f'exec {shlex.quote(COPILOT)} "$@"\n')
        self.env = {"PATH": f"{self.home / 'bin'}:{os.defpath}", "HOME": str(self.root),
                    "HERMES_HOME": str(self.home), "HERMES_KANBAN_HOME": str(self.home),
                    "TERM": "xterm-256color", "COPILOT_GITHUB_TOKEN": "synthetic-test-token",
                    # This fixture runs one CLI with a loopback model and no gateway.
                    "HERMES_KANBAN_MIN_AVAILABLE_MIB": "512"}
        self.database = self.home / "kanban.db"
        with kanban_db_connect.connect_closing(db_path=self.database) as db:
            self.card = board.create_task(db, title="Synthetic takeover", body=BODY, assignee="developer",
                                          workspace_kind="scratch")
            self.workspace = self.home / "kanban/workspaces" / self.card
            self.workspace.mkdir(parents=True, exist_ok=True)
            db.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (str(self.workspace), self.card))
            db.commit()
            self.run_id = board.claim_task(db, self.card).current_run_id
        self.card_dir = self.runtime / "cards/default" / self.card
        self.card_dir.mkdir(parents=True)
        (self.card_dir / "worker-settings.json").write_text('{"developer":{"unsafe":true}}')
        self.history = self.card_dir / "workers/developer/copilot-events.jsonl"
        self.worker_command = [sys.executable, str(self.runtime / "worker.py"), "run", "developer", self.card]
        self.dispatch_env = {**self.env, "HERMES_KANBAN_DB": str(self.database), "HERMES_KANBAN_TASK": self.card,
                             "HERMES_KANBAN_RUN_ID": str(self.run_id), "HERMES_KANBAN_BOARD": "default"}

    def executable(self, path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o700)

    def invoke(self, command, *, env=None):
        return subprocess.run(command, env=env or self.env, cwd=self.root, capture_output=True, text=True, timeout=45)

    def session_command(self, *options):
        return [str(self.launcher), "developer", self.card, "--board", "default", *options]

    @contextmanager
    def terminal(self):
        terminal, slave = pty.openpty()
        try:
            termios.tcsetwinsize(slave, (30, 120))
            controlling_terminal = (
                "import fcntl, os, sys, termios; "
                "fcntl.ioctl(0, termios.TIOCSCTTY, 0); "
                "os.execv(sys.argv[1], sys.argv[1:])"
            )
            with subprocess.Popen([sys.executable, "-c", controlling_terminal, *self.session_command("--take")],
                                  cwd=self.root, env=self.env, stdin=slave, stdout=slave, stderr=slave,
                                  start_new_session=True) as process:
                try:
                    yield process, terminal
                finally:
                    if process.poll() is None:
                        process.send_signal(signal.SIGHUP)
        finally:
            os.close(slave)
            os.close(terminal)

    def wait_text(self, terminal, text):
        output = bytearray()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if select.select([terminal], [], [], 0.1)[0]:
                try:
                    output.extend(os.read(terminal, 65536))
                except OSError:
                    break
                if text.encode() in output:
                    return
        self.fail(f"Missing {text!r} in terminal output: {output[-4000:]!r}")

    def test_resume_real_cli_and_hold_disposable_board_until_operator_requeues(self):
        with subprocess.Popen([*self.worker_command, str(self.run_id)], env=self.dispatch_env, cwd=self.root,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as dispatch:
            try:
                marker = self.history.with_name("copilot-run.json")
                deadline = time.monotonic() + 30
                while not marker.exists() and dispatch.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                if not marker.exists():
                    output, errors = dispatch.communicate(timeout=30)
                    self.fail(f"Copilot dispatch did not start: {output} {errors}")
                self.assertIn("active worker or operator session", self.invoke(self.session_command("--take")).stdout)
                self.model.release_dispatch.set()
                output, errors = dispatch.communicate(timeout=45)
                self.assertEqual(0, dispatch.returncode, (output, errors))
                self.assertEqual(BLOCKED, json.loads(output))
            finally:
                self.model.release_dispatch.set()
                if dispatch.poll() is None:
                    dispatch.terminate()
        self.assertIn(CONTEXT, self.history.read_text())
        self.assertEqual(0, self.history.stat().st_mode & 0o077)
        self.assertEqual(BLOCKED, json.loads(self.invoke(self.session_command()).stdout))

        synthetic_credential = "opaque-fixture-credential"
        with self.terminal() as (process, terminal):
            self.wait_text(terminal, "Use it as the shell working directory")
            self.assertIn("active worker or operator session", self.invoke(self.session_command("--take")).stdout)
            rejected = self.invoke([*self.worker_command, str(self.run_id)], env=self.dispatch_env)
            self.assertIn("active worker or operator session", rejected.stdout)
            with kanban_db_connect.connect_closing(db_path=self.database) as db:
                self.assertIsNone(board.claim_task(db, self.card))
            self.wait_text(terminal, "Disabled tools:")
            os.write(terminal, f"recall the notebook --token {synthetic_credential}".encode())
            self.wait_text(terminal, "recall the notebook")
            os.write(terminal, b"\r")
            self.wait_text(terminal, RECALLED)
            os.write(terminal, b"/exit\r")
            process.wait(timeout=15)

        retained = self.history.read_text()
        self.assertIn(RECALLED, retained)
        self.assertIn("recall the notebook --token [redacted]", retained)
        self.assertNotIn(synthetic_credential, retained)
        with self.terminal() as (process, terminal):
            self.wait_text(terminal, "Manual Approval")
            process.send_signal(signal.SIGHUP)
            process.wait(timeout=15)

        self.workspace.rename(self.workspace.with_suffix(".old"))
        self.assertIn("workspace is unavailable", self.invoke(self.session_command("--take")).stdout)
        self.workspace.mkdir()
        self.assertIn("workspace changed", self.invoke(self.session_command("--take")).stdout)
        self.workspace.rmdir()
        self.workspace.with_suffix(".old").rename(self.workspace)
        self.assertEqual(0, self.invoke(self.session_command("--forget-copilot")).returncode)
        self.assertIn("conversation is missing", self.invoke(self.session_command("--take")).stdout)
        self.workspace.rmdir()
        self.workspace.mkdir()
        self.assertIn("workspace changed", self.invoke(self.session_command("--take")).stdout)
        with kanban_db_connect.connect_closing(db_path=self.database) as db:
            self.assertEqual("blocked", board.get_task(db, self.card).status)
            events = [event.kind for event in board.list_events(db, self.card)]
            self.assertEqual(2, events.count("operator_intervened"))
            self.assertNotIn("completed", events)
            self.assertTrue(board.unblock_task(db, self.card))
            next_run = board.claim_task(db, self.card).current_run_id
        self.model.result = {"status": "ready", "links": None, "reason": None}
        relaunched = self.invoke([*self.worker_command, str(next_run)],
                                 env={**self.dispatch_env, "HERMES_KANBAN_RUN_ID": str(next_run)})
        self.assertEqual(self.model.result, json.loads(relaunched.stdout))
        self.assertNotIn(RECALLED, self.history.read_text())
        with kanban_db_connect.connect_closing(db_path=self.database) as db:
            task = board.get_task(db, self.card)
            self.assertEqual(("review", "reviewer"), (task.status, task.assignee))
