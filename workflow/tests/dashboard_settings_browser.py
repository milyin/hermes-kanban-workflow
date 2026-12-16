"""Install a disposable native dashboard and exercise the Workflow Settings browser journey."""

import fcntl
import hashlib
import json
import os
import shlex
from pathlib import Path
import pty
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

from project_branches import configure_branch
from runtime_packages import deploy, prepare
from test_model_choices import TOOL
from workprompts import DEFAULT_PROMPTS, initialize, register


ROOT = Path(__file__).resolve().parents[2]
SENTINEL = "PRIVATE_SYNTHETIC_142_SENTINEL"
REPLACEMENT = "Use synthetic fixture data in new developer turns.\n"


def install(root):
    root.mkdir()
    home = root / ".hermes-local"
    project = initialize(root / "project-workflow", templates={"reviewer": SENTINEL + "\n"})
    register(home, project)
    configure_branch(project, home)
    deploy(prepare(ROOT, home))
    (home / "workflow-venv/bin").mkdir(parents=True)
    launcher = home / "workflow-venv/bin/python"
    launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    launcher.chmod(0o700)
    (home / "config.yaml").write_text(f"""
kanban:
  dispatch_in_gateway: false
dashboard:
  sessions: legacy
plugins:
  enabled: [hermes-kanban-workflow]
custom_private: {SENTINEL}
""")
    (home / ".env").write_text(f"FIXTURE_PRIVATE={SENTINEL}\n")
    for profile in ("developer", "reviewer", "coordinator"):
        location = home / "profiles" / profile
        location.mkdir(parents=True, exist_ok=True)
        (location / "config.yaml").write_text("model: synthetic\n")
        (location / "SOUL.md").write_text(SENTINEL)
    (project / "developer/worker.yaml").write_text(f"prompt: {SENTINEL}\n")
    (home / "kanban-workflow/default-codex-model").write_text("fixture-default\n")
    return home, project


def run_code(home, code):
    return json.loads(subprocess.check_output([sys.executable, "-B", "-c", code],
        cwd=home / "kanban-workflow/code", env={"PATH": os.defpath}))


def seed_graph_replay(database, now):
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO tasks (id, title, body, status, created_at) VALUES (?, ?, ?, ?, ?)",
                   ("t_207", "Synthetic #207 replay", SENTINEL, "blocked", now - 2400))
        db.execute("INSERT INTO tasks (id, title, status, created_at) VALUES (?, ?, ?, ?)",
                   ("t_217", "Synthetic completed task", "done", now - 2200))
        events = [
            ("t_207", "created", 2400, None, {"status": "ready"}),
            ("t_207", "claimed", 2100, 638, {}),
            ("t_207", "spawned", 2000, 638, {"pid": 42}),
            ("t_207", "claimed", 1500, 640, {}),
            ("t_207", "operator_intervened", 300, None, {}),
            ("t_217", "provider_started", 900, 665, {}),
            ("t_217", "review_requested", 700, 665, {}),
            ("t_217", "completed", 600, 666, {}),
        ]
        for ago, run, available in ((1900, 638, 605.75), (1300, 640, 811.04)):
            events.append(("t_207", "host_resource_pressure", ago, run, {
                "measurements": {"available_mib": available, "unrelated": SENTINEL},
                "failed_threshold": {"metric": "available_mib", "minimum": 1024},
            }))
        db.executemany("INSERT INTO task_events (task_id, kind, created_at, run_id, payload) VALUES (?, ?, ?, ?, ?)",
                       ((card, kind, now - ago, run, json.dumps(payload)) for card, kind, ago, run, payload in events))


def main():
    worker_progress_only = sys.argv[1:] == ["--worker-progress-only"]
    graphs_only = sys.argv[1:] == ["--graphs-only"]
    if sys.argv[1:] and not (worker_progress_only or graphs_only):
        raise SystemExit("usage: dashboard_settings_browser.py [--worker-progress-only | --graphs-only]")
    with tempfile.TemporaryDirectory(prefix="workflow-settings-browser-") as directory:
        root = Path(directory)
        home, project = install(root / "first")
        other, _ = install(root / "second")
        (root / "user").mkdir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        catalog_tool = bin_dir / "codex"
        catalog_tool.write_text(TOOL.format(python=sys.executable))
        catalog_tool.chmod(0o700)
        hermes = [shutil.which("hermes")]
        env = {"HOME": str(root / "user"), "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "HERMES_HOME": str(home),
               "HERMES_KANBAN_HOME": str(home), "HERMES_ENABLE_PROJECT_PLUGINS": "0",
               "HERMES_KANBAN_DISPATCH_IN_GATEWAY": "0"}
        if interpreter := os.environ.get("WORKFLOW_HERMES_PYTHON"):
            hermes = [interpreter, "-B", "-m", "hermes_cli.main"]
            env.update(PYTHONPATH=os.environ["WORKFLOW_HERMES_SOURCE"], HERMES_INSTALL_STATE_DIR=str(root / "install-state"))
        for key in ("HERMES_PROJECT_HEAVY_FIXTURE_ID", "NODE_PATH"):
            if key in os.environ:
                env[key] = os.environ[key]
        if browser_tmp := os.environ.get("WORKFLOW_BROWSER_TMPDIR"):
            env["TMPDIR"] = browser_tmp
        subprocess.run([*hermes, "-p", "default", "kanban", "list", "--json"], cwd=root, env=env, check=True,
                       stdout=subprocess.DEVNULL)
        database = home / "kanban.db"
        assert database.is_file()
        with sqlite3.connect(database) as db:
            # Marker state in the Cards DB stands in for an active turn without starting a worker.
            db.execute("INSERT INTO tasks (id, title, status, assignee, claim_lock, created_at) "
                       "VALUES ('t_142', 'Synthetic active turn', 'running', 'developer', 'fixture-lease', 0)")
            run = db.execute("INSERT INTO task_runs (task_id, profile, status, claim_lock, started_at) "
                             "VALUES ('t_142', 'developer', 'running', 'fixture-lease', 0)").lastrowid
            db.execute("UPDATE tasks SET current_run_id = ? WHERE id = 't_142'", (run,))
        card_dir = home / "kanban-workflow/cards/default/t_142"
        run_dir = card_dir / "runs" / str(run)
        run_dir.mkdir(parents=True)
        now = int(time.time())
        if graphs_only:
            seed_graph_replay(database, now)
        (run_dir / "worker-progress.json").write_text(json.dumps({
            "run_id": run, "agent": "copilot", "started": now - 2500, "warning_seconds": 2400,
            "last_progress": {"kind": "command_active", "at": now - 2, "private": SENTINEL},
            "command": SENTINEL,
        }))
        watched = [home / ".env", home / "config.yaml", home / "kanban-workflow/code/board.yaml",
                   project / "developer/worker.yaml", project / "reviewer/prompt.md"]
        baseline = {path: hashlib.sha256(path.read_bytes()).digest() for path in watched}
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
            board_before = list(db.iterdump())
        original_status = subprocess.check_output(["git", "-C", project, "status", "--porcelain"])
        foreign = run_code(other, "import dashboard_settings as s,json; print(json.dumps(s.workflow_settings(s.hermes_home())))")
        fixture = {"home": str(home), "checkout": str(project), "python": sys.executable,
                   "foreignVersion": foreign["routing"]["version"], "secret": SENTINEL,
                   "originalPrompt": DEFAULT_PROMPTS["developer"], "replacement": REPLACEMENT,
                   "runDir": str(run_dir), "runId": run, "workerProgressOnly": worker_progress_only,
                   "graphsOnly": graphs_only, "replayNow": now}
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        fixture["url"] = f"http://127.0.0.1:{port}"
        with (root / "dashboard.log").open("w+") as log:
            master, terminal = pty.openpty()
            os.set_blocking(master, False)
            try:
                server = subprocess.Popen([*hermes, "-p", "default", "dashboard", "--isolated", "--host", "127.0.0.1",
                                           "--port", str(port), "--skip-build", "--no-open"], cwd=root, env=env,
                                          stdout=terminal, stderr=log)
            finally:
                os.close(terminal)
            terminal_output = b""
            try:
                for _ in range(150):
                    if server.poll() is not None:
                        raise RuntimeError(f"Native dashboard exited with {server.returncode}")
                    try:
                        terminal_output += os.read(master, 16384)
                    except BlockingIOError:
                        pass
                    try:
                        with urlopen(fixture["url"] + "/workflow", timeout=1):
                            break
                    except OSError:
                        time.sleep(.2)
                else:
                    raise RuntimeError("The native dashboard was not ready after 30 seconds")
                # Newer native dashboards expose one-use browser sign-in links only on a terminal.
                for _ in range(25):
                    try:
                        terminal_output += os.read(master, 16384)
                    except BlockingIOError:
                        pass
                    link = re.search(rb"(?m)^  (" + re.escape(fixture["url"].encode()) + rb"/[^\s]+)", terminal_output)
                    if link:
                        fixture["launch"] = link[1].decode()
                        break
                    if b"one-use link" not in terminal_output:
                        break
                    time.sleep(.1)
                (root / "fixture.json").write_text(json.dumps(fixture))
                with (card_dir / "run.lock").open("a") as lease:
                    fcntl.flock(lease, fcntl.LOCK_EX)
                    subprocess.run(["node", str(Path(__file__).with_suffix(".cjs")), str(root / "fixture.json"),
                                    os.environ["WORKFLOW_CHROMIUM"]], check=True, env=env, timeout=100)
            except Exception:
                log.seek(0)
                print(log.read(), file=sys.stderr)
                raise
            finally:
                os.close(master)
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
        changed = [path.relative_to(root) for path in watched if hashlib.sha256(path.read_bytes()).digest() != baseline[path]]
        assert not changed, f"Unexpected changes in {changed}"
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
            assert list(db.iterdump()) == board_before, "Workflow warning or stop changed native board data"
        assert subprocess.check_output(["git", "-C", project, "status", "--porcelain"]) == original_status
        if graphs_only:
            print("Installed browser verified the #207 replay, graph controls and authenticated read-only access.")
        else:
            print("Installed browser verified worker warnings, reconnect, completion, and explicit stop.")
            if not worker_progress_only:
                print("Installed browser verified settings edits, runtime resolution, and restoration.")


if __name__ == "__main__":
    main()
