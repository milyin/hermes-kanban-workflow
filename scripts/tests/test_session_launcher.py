from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import select
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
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
        temporary = TemporaryDirectory(dir="/tmp")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / ".hermes-local"
        runtime_packages.deploy(runtime_packages.prepare(TEMPLATE, self.home))
        self.launcher = install.install_root_launcher(self.home, script="session.sh")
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
host_admission.SETTLE_SECONDS = 0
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
        self.env = {"PATH": f"{binaries}{os.pathsep}{os.defpath}", "HOME": str(self.root),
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

    def finish(self, process, expected=0, timeout=5):
        stdout, stderr = process.communicate(timeout=timeout)
        self.assertEqual(expected, process.returncode, (stdout, stderr))
        return stdout

    def copilot_board(self):
        database = self.home / "kanban/boards/fixture/kanban.db"
        database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(database)) as db, db:
            db.executescript("""
                CREATE TABLE tasks (id TEXT, status TEXT, assignee TEXT, current_run_id INTEGER, claim_lock TEXT);
                CREATE TABLE task_runs (id INTEGER, task_id TEXT, profile TEXT, status TEXT, error TEXT, ended_at INTEGER);
                CREATE TABLE task_events (id INTEGER, task_id TEXT, run_id INTEGER, kind TEXT, payload TEXT);
                INSERT INTO tasks VALUES ('t_123', 'running', 'developer', 3, 'fixture-claim');
                INSERT INTO task_runs VALUES (3, 't_123', 'developer', 'running', NULL, NULL);
                INSERT INTO task_events VALUES (1, 't_123', 3, 'claimed', '{"source_status":"ready"}');
            """)
        (self.card / "worker-settings.json").write_text('{"developer":{"agent":"copilot"}}')
        return database

    def read_until(self, viewer, expected):
        output = b""
        deadline = time.monotonic() + 8
        while expected.encode() not in output:
            self.assertTrue(select.select([viewer.stdout], [], [], max(0, deadline - time.monotonic()))[0], output)
            chunk = os.read(viewer.stdout.fileno(), 65536)
            self.assertTrue(chunk, output)
            output += chunk
        return output.decode()

    def test_copilot_view_follows_managed_events_without_changing_the_claim(self):
        database = self.copilot_board()
        run = self.card / "runs/3"
        viewer = self.open_session()
        self.assertIn("Copilot run 3 is starting.", self.read_until(viewer, "is starting."))
        self.assertFalse(run.exists())
        self.assertFalse((self.card / "run.lock").exists())

        provider = self.root / "copilot"
        provider.write_text(f"""#!{sys.executable}
import json
import os
from pathlib import Path
import sys
import time

root = Path({str(self.root)!r})
session = next(arg.split("=", 1)[1] for arg in sys.argv if arg.startswith("--session-id="))
events = Path(os.environ["COPILOT_HOME"]) / "session-state" / session / "events.jsonl"
events.parent.mkdir(parents=True)

def event(kind, **data):
    return json.dumps({{"type": kind, "timestamp": "2026-12-17T15:00:00Z", "data": data}})

def gate(name):
    deadline = time.monotonic() + 20
    while not (root / name).exists():
        if time.monotonic() > deadline:
            raise RuntimeError(f"Fixture gate expired: {{name}}")
        time.sleep(0.02)

with events.open("w", buffering=1) as journal:
    journal.write(event("session.start", sessionId=session) + "\\n")
    journal.write(event("user.message", content="private fixture prompt") + "\\n")
    journal.write(event("assistant.message", content="Working caf\\u00e9 " + os.environ["COPILOT_GITHUB_TOKEN"]
                        + " private fixture prompt"))
    journal.flush()
    gate("release-partial")
    journal.write("\\n")
    journal.write(event("tool.execution_start", toolCallId="fixture-tool", toolName="bash",
                        arguments={{"command": "private fixture command"}}) + "\\n")
    gate("release-tool")
    journal.write(event("tool.execution_complete", toolCallId="fixture-tool", success=True,
                        result={{"content": "private fixture output"}}) + "\\n")
    gate("release-worker")
print(event("assistant.message", content=json.dumps({{"status": "ready", "links": None, "reason": None}})))
""")
        provider.chmod(0o700)
        runtime = self.home / "kanban-workflow"
        runner = self.root / "run_copilot.py"
        runner.write_text(f"""
from contextlib import closing, nullcontext
from pathlib import Path
import sqlite3
import sys
import time
sys.path.insert(0, {str(runtime)!r})
import copilot_runner
import kanban
from worker_contract import WorkerBudget

copilot_runner.admit_startup = lambda **_: nullcontext()
copilot_runner.require_unsafe_host_mode = lambda: None
copilot_runner.check_cli = lambda *_args, **_kwargs: {str(provider)!r}
run = Path({str(run)!r})
kanban.save(run / "worker-started.json", {{"worker": "developer", "started": int(time.time())}})
with kanban.lock(Path({str(self.card / 'run.lock')!r})) as lease:
    result, raw = copilot_runner.run_copilot(
        Path({str(self.root)!r}), "private fixture prompt", "auto", run, lease, policy=None, private_paths=(),
        environment={{}}, token="opaque-fixture-credential", role="developer", budget=WorkerBudget(15, 30))
    kanban.write_file(run / "worker-response.json", raw)
    with closing(sqlite3.connect({str(database)!r})) as db, db:
        db.execute("UPDATE task_runs SET status = 'done', ended_at = ?", (int(time.time()),))
        db.execute("UPDATE tasks SET status = 'done', current_run_id = NULL, claim_lock = NULL")
    kanban.save(run / "worker-result.json", result)
""")
        process = subprocess.Popen([sys.executable, str(runner)], env=self.env, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.close_process, process)
        initial = self.read_until(viewer, "no Copilot output yet")
        self.assertNotIn("Working", initial)
        self.assertFalse((run / "copilot.log").exists())
        (self.root / "release-partial").touch()
        update = self.read_until(viewer, "Tool started (shell)")
        self.assertIn("[2026-12-17T15:00:00+00:00] Copilot: Working café [redacted]", update)
        self.assertIn("run 3 is running, waiting on shell", update)
        self.assertIsNone(process.poll())

        reconnect = self.open_session()
        concurrent = self.open_session()
        for observer in (reconnect, concurrent):
            recent = self.read_until(observer, "Tool started (shell)")
            self.assertIn("Working café [redacted]", recent)
            self.assertIn("Last Copilot progress at 2026-12-17T15:00:00+00:00", recent)
        viewer.send_signal(signal.SIGINT)
        self.finish(viewer, 130)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("SELECT status, current_run_id, claim_lock FROM tasks").fetchone(),
                             ("running", 3, "fixture-claim"))
            self.assertEqual(db.execute("SELECT kind FROM task_events").fetchall(), [("claimed",)])
        with (self.card / "run.lock").open("rb") as lease:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)

        (self.root / "release-tool").touch()
        for observer in (reconnect, concurrent):
            self.assertIn("Tool completed (shell)", self.read_until(observer, "Tool completed (shell)"))
        self.assertIsNone(process.poll())
        (self.root / "release-worker").touch()
        self.finish(process)
        for observer in (reconnect, concurrent, self.open_session()):
            final = self.finish(observer)
            self.assertIn("run 3 is settled (done)", final)
            self.assertIn('Final Copilot response\n{"status": "ready", "links": null, "reason": null}', final)
        projection = (run / "worker-copilot-view.json").read_text()
        for private in ("opaque-fixture-credential", "private fixture prompt",
                        "private fixture command", "private fixture output"):
            self.assertNotIn(private, projection)

    def test_copilot_view_pins_its_run_and_reports_settled_failure_without_history(self):
        database = self.copilot_board()
        viewer = self.open_session()
        self.read_until(viewer, "run 3 is starting")
        with closing(sqlite3.connect(database)) as db, db:
            db.executescript("""
                UPDATE task_runs SET status = 'blocked' WHERE id = 3;
                INSERT INTO task_events VALUES (2, 't_123', 3, 'blocked', '{"reason":"Synthetic provider startup failure"}');
                INSERT INTO task_runs VALUES (4, 't_123', 'developer', 'running', NULL, NULL);
                UPDATE tasks SET current_run_id = 4;
            """)
        output = self.finish(viewer)
        self.assertIn("run 3 is settled (blocked)", output)
        self.assertIn("Synthetic provider startup failure", output)
        self.assertIn("settled without a Copilot transcript", output)
        self.assertIn("A newer run exists", output)
        self.assertNotIn("copilot.log", output)
        self.assertNotIn("run 4", output)
        newer = self.open_session()
        self.read_until(newer, "run 4 is starting")
        newer.send_signal(signal.SIGINT)
        self.finish(newer, 130)

    def test_copilot_saved_response_remains_viewable_after_forgetting_history(self):
        (self.worker / "copilot-run.json").write_text('{"run_id":1}')
        history = self.worker / "copilot-events.jsonl"
        history.write_text("synthetic private conversation")
        run = self.card / "runs/1"
        run.mkdir(parents=True)
        (run / "worker-response.json").write_text("Synthetic saved response")
        self.finish(self.open_session("--forget-copilot"))
        self.assertFalse(history.exists())
        viewer = self.open_session()
        response, status = viewer.communicate(timeout=5)
        self.assertEqual(0, viewer.returncode, status)
        self.assertEqual("Synthetic saved response", response.strip())
        self.assertIn("Copilot run 1 is settled (saved)", status)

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

    def test_archived_transcript_remains_readable_after_workspace_cleanup(self):
        archive = self.home / "codex/archived_sessions" / self.rollout.name
        archive.parent.mkdir()
        self.rollout.rename(archive)
        self.assertEqual("User: Synthetic worker turn", self.finish(self.open_session()).strip())
        self.assertFalse((self.card / "run.lock").exists())
        (self.card / "worker-settings.json").write_text(json.dumps({"developer": {"unsafe": True}}))
        self.assertIn("without --take", self.finish(self.open_session("--take"), 1))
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
