"""Install a disposable native dashboard and exercise Workflow Settings and Cards."""

import argparse
import hashlib
import json
import os
import shlex
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

from card_attention import board_event, coordinator_decision, preserve_legacy_holds
from project_branches import configure_branch
from runtime_packages import deploy, prepare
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cards-only", action="store_true", help="Check card attention without editing Settings")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="workflow-settings-browser-") as directory:
        root = Path(directory)
        home, project = install(root / "first")
        other, _ = install(root / "second")
        (root / "user").mkdir()
        hermes = [shutil.which("hermes")]
        env = {"HOME": str(root / "user"), "PATH": os.environ["PATH"], "HERMES_HOME": str(home),
               "HERMES_KANBAN_HOME": str(home), "HERMES_ENABLE_PROJECT_PLUGINS": "0",
               "HERMES_KANBAN_DISPATCH_IN_GATEWAY": "0"}
        if interpreter := os.environ.get("WORKFLOW_HERMES_PYTHON"):
            hermes = [interpreter, "-B", "-m", "hermes_cli.main"]
            env.update(PYTHONPATH=os.environ["WORKFLOW_HERMES_SOURCE"], HERMES_INSTALL_STATE_DIR=str(root / "install-state"))
        for key in ("HERMES_PROJECT_HEAVY_FIXTURE_ID", "NODE_PATH"):
            if key in os.environ:
                env[key] = os.environ[key]
        subprocess.run([*hermes, "-p", "default", "kanban", "list", "--json"], cwd=root, env=env, check=True,
                       stdout=subprocess.DEVNULL)
        database = home / "kanban.db"
        assert database.is_file()
        preserve_legacy_holds(database)
        with sqlite3.connect(database) as db:
            # Marker state in the Cards DB stands in for an active turn without starting a worker.
            db.execute("INSERT INTO tasks (id, title, status, assignee, claim_lock, created_at) "
                       "VALUES ('t_142', 'Synthetic active turn', 'running', 'developer', 'fixture-lease', 0)")
            run = db.execute("INSERT INTO task_runs (task_id, profile, status, claim_lock, started_at) "
                             "VALUES ('t_142', 'developer', 'running', 'fixture-lease', 0)").lastrowid
            db.execute("UPDATE tasks SET current_run_id = ? WHERE id = 't_142'", (run,))
            db.execute("INSERT INTO tasks (id, title, status, created_at) VALUES "
                       "('t_126a', 'Synthetic recovery', 'blocked', 0), "
                       "('t_126b', 'Synthetic policy choice', 'triage', 0), "
                       "('t_126c', 'Synthetic permission', 'ready', 0)")
            board_event(db, "t_126a", "blocked", {"reason": "Synthetic fixture unavailable"})
        coordinator_decision(database, "t_126b", "coordinator", "escalate", action="Select a policy",
                             reason="Synthetic policy options conflict", next_step="Resume the synthetic review")
        coordinator_decision(database, "t_126c", "coordinator", "escalate", action="Confirm permission",
                             reason="Synthetic permission is required", next_step="Resume implementation")
        watched = [database, home / ".env", home / "config.yaml", home / "kanban-workflow/code/board.yaml",
                   project / "developer/worker.yaml", project / "reviewer/prompt.md"]
        baseline = {path: hashlib.sha256(path.read_bytes()).digest() for path in watched}
        original_status = subprocess.check_output(["git", "-C", project, "status", "--porcelain"])
        foreign = run_code(other, "import dashboard_settings as s,json; print(json.dumps(s.workflow_settings(s.hermes_home())))")
        fixture = {"home": str(home), "checkout": str(project), "python": sys.executable,
                   "foreignVersion": foreign["routing"]["version"], "secret": SENTINEL,
                   "originalPrompt": DEFAULT_PROMPTS["developer"], "replacement": REPLACEMENT}
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        fixture["url"] = f"http://127.0.0.1:{port}"
        (root / "fixture.json").write_text(json.dumps(fixture))
        with (root / "dashboard.log").open("w+") as log:
            server = subprocess.Popen([*hermes, "-p", "default", "dashboard", "--isolated", "--host", "127.0.0.1",
                                       "--port", str(port), "--skip-build", "--no-open"], cwd=root, env=env, stdout=log, stderr=log)
            try:
                for _ in range(150):
                    if server.poll() is not None:
                        raise RuntimeError(f"Native dashboard exited with {server.returncode}")
                    try:
                        with urlopen(fixture["url"] + "/workflow", timeout=1):
                            break
                    except OSError:
                        time.sleep(.2)
                else:
                    raise RuntimeError("The native dashboard was not ready after 30 seconds")
                subprocess.run(["node", str(Path(__file__).with_suffix(".cjs")), str(root / "fixture.json"),
                                os.environ["WORKFLOW_CHROMIUM"], *(["--cards-only"] if args.cards_only else [])],
                               check=True, env=env, timeout=100)
            except Exception:
                log.seek(0)
                print(log.read(), file=sys.stderr)
                raise
            finally:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
        changed = [path for path in watched if hashlib.sha256(path.read_bytes()).digest() != baseline[path]]
        assert not changed, changed
        assert subprocess.check_output(["git", "-C", project, "status", "--porcelain"]) == original_status
        if args.cards_only:
            print("Installed browser verified Coordinator attention and operator escalation in Cards.")
        else:
            print("Installed browser verified Settings edits, restoration, and Cards attention.")


if __name__ == "__main__":
    main()
