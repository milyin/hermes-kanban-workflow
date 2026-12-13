"""Replay managed Codex takeover before and after scratch cleanup on a native host."""
import argparse
from contextlib import contextmanager
import errno
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import pty
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time

CHECKOUT = Path(__file__).resolve().parents[1]
BOARD = "default"
ROLE = "developer"

def check(condition, error):
    if not condition:
        raise RuntimeError(error)

def run(command, root, env, *, timeout=30):
    return subprocess.run(command, env=env, cwd=root, stdin=subprocess.DEVNULL,
                          text=True, capture_output=True, timeout=timeout)

def selected_probe(outside, repository):
    return f"""
set -eu
printf '%s\n' "$PWD" > takeover-cwd
touch takeover-marker
if touch {shlex.quote(str(outside))} 2> takeover-denied; then
    echo OUTSIDE_WRITE_SUCCEEDED
    exit 9
fi
grep -qiE 'permission denied|read-only file system|operation not permitted' takeover-denied
test -x "$GIT_EXEC_PATH/git-remote-https"
test -z "${{HERMES_GITHUB_INSTALLATION_TOKENS:-}}"
test "$(gh api --paginate 'installation/repositories?per_page=100' --jq '.repositories[].full_name')" = {shlex.quote(repository)}
git ls-remote --exit-code {shlex.quote(f'https://github.com/{repository}.git')} HEAD > takeover-git-head
test -s takeover-git-head
unlisted=$(curl -sS --max-time 10 -o /dev/null -w '%{{http_code}}' https://example.com/ 2>/dev/null || :)
test "$unlisted" != 200
printf '%s\n' VERIFIED > takeover-proof
""".strip()

class Responses(BaseHTTPRequestHandler):
    def log_message(self, fmt, *values):
        pass

    def do_GET(self):
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = request.get("input") or []
        if not isinstance(messages, list):
            self.send_error(400)
            return
        user_text = []
        last_user = -1
        for index, value in enumerate(messages):
            if isinstance(value, dict) and value.get("role") == "user":
                user_text.append(str(value.get("content", "")))
                last_user = index
        text = user_text[-1] if user_text else ""
        stage = next((name for name in ("before", "after") if "Takeover smoke " + name in text), "dispatch")
        output = [value for value in messages[last_user + 1:] if isinstance(value, dict)
                  and value.get("type") == "function_call_output"
                  and value.get("call_id") == "call_" + stage]
        count = self.server.count.get(stage, 0)
        self.server.count[stage] = count + 1
        if not output and count == 0:
            tool_names = [tool.get("name") for tool in request.get("tools", [])]
            if "exec_command" not in tool_names:
                print(f"{stage} provider offered tools {tool_names}", flush=True)
                self.send_error(400, "Fixture requires exec_command")
                return
            item = {"type": "function_call", "name": "exec_command", "id": "fc_" + stage,
                    "call_id": "call_" + stage, "status": "completed",
                    "arguments": json.dumps({"cmd": self.server.probe, "yield_time_ms": 10000,
                                             "max_output_tokens": 1500})}
            print(f"{stage} model requested its fixed sandbox probe", flush=True)
        else:
            result = json.dumps({"status": "blocked", "links": None, "reason": "Synthetic fixture complete"})
            content = {"type": "output_text", "text": result if stage == "dispatch" else
                       f"Takeover smoke {stage} response completed.", "annotations": []}
            item = {"type": "message", "id": f"msg_{stage}_{count}", "role": "assistant", "status": "completed",
                    "content": [content]}
        events = [{"type": "response.output_item.added", "output_index": 0, "item": item}]
        if item["type"] == "message":
            events.append({"type": "response.output_text.delta", "output_index": 0, "content_index": 0,
                           "delta": content["text"]})
        events += [
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": {"id": f"resp_{stage}_{count}", "output": [item],
                                                       "status": "completed"}},
        ]
        data = "".join(f"data: {json.dumps(value)}\n\n" for value in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

def stage_response(proc, captured, condition, *, timeout=45):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition(captured):
            return
        if not select.select([proc.terminal], [], [], 0.1)[0]:
            continue
        try:
            data = os.read(proc.terminal, 65536)
        except OSError as error:
            if error.errno != errno.EIO:
                raise
            break
        if not data:
            break
        captured.extend(data)
        replies = (
            (b"\x1b[6n", b"\x1b[1;1R"),
            (b"\x1b]10;?", b"\x1b]10;rgb:ffff/ffff/ffff\x1b\\"),
            (b"\x1b]11;?", b"\x1b]11;rgb:0000/0000/0000\x1b\\"),
            (b"\x1b[?u", b"\x1b[?0u"),
        )
        for query, answer in replies:
            if query in data:
                send(proc, answer)
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    if condition(captured):
        return
    clean = re.sub(rb"\x1b\[[0-?]*[ -/]*[@-~]", b"", captured)
    raise RuntimeError(f"Terminal did not reach expected state, exit={proc.poll()}, tail={clean[-1000:]!r}")

@contextmanager
def tui(command, root, env):
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 35, 115, 0, 0))
    wrapper = ("import fcntl, os, sys, termios; os.setsid(); "
               "fcntl.ioctl(0, termios.TIOCSCTTY, 0); os.execv(sys.argv[1], sys.argv[1:])")
    try:
        proc = subprocess.Popen([sys.executable, "-c", wrapper, *command], env=env, cwd=root, stdin=slave,
                                stdout=slave, stderr=slave)
        proc.terminal = master
        os.close(slave)
        slave = None
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)
    finally:
        if slave is not None:
            os.close(slave)
        os.close(master)

def send(proc, value):
    os.write(proc.terminal, value)

def lock_held(path):
    with path.open("a") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False

def verify_files(workspace, outside, stage):
    for name in ("takeover-proof", "takeover-cwd", "takeover-marker", "takeover-git-head"):
        check((workspace / name).is_file(), f"{stage} is missing {name}")
    check((workspace / "takeover-proof").read_text().strip() == "VERIFIED", f"{stage} probe incomplete")
    check((workspace / "takeover-cwd").read_text().strip() == str(workspace), f"{stage} changed effective shell cwd")
    check(not outside.exists(), f"{stage} changed the out-of-workspace control")
    print(f"{stage}: managed cwd, in-workspace write, outside write denied, sole scratch App installation, "
          "HTTPS Git HEAD, and unlisted host rejection verified", flush=True)

def events(codex_home, thread_id):
    rollout = list((codex_home / "sessions").glob(f"*/*/*/rollout-*-{thread_id}.jsonl"))
    check(len(rollout) == 1, "there is no unique real saved rollout")
    with rollout[0].open() as stream:
        return [json.loads(line) for line in stream if line.endswith("\n")]

def prepare_fixture(root, source_home):
    sys.path.insert(0, str(CHECKOUT / "workflow"))
    import github_app
    import github_app_setup
    import install
    import runtime_packages
    import workprompts
    from profile_github import scratch_repository

    state = root.stat()
    check(root.resolve() == root and state.st_uid == os.getuid() and stat.S_IMODE(state.st_mode) == 0o700,
          "Use an owner-only disposable state directory")
    fixture_home = root / ".hermes-local"
    check(not fixture_home.exists() and not fixture_home.is_symlink(), "The fixture runtime must be new")
    os.umask(0o077)
    source_project = workprompts.registered_repository(source_home)
    public = github_app.read_project_config(source_home)
    repository = scratch_repository(source_home)
    check(source_project and public and repository, "Configure a project sandbox, GitHub App, and scratch repository")
    runtime_packages.deploy(runtime_packages.prepare(CHECKOUT, fixture_home))
    launcher = install.install_root_launcher(fixture_home, script="session.sh")
    python = fixture_home / "workflow-venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' "$@"\n')
    python.chmod(0o700)
    runtime = fixture_home / "kanban-workflow"
    (runtime / "default-codex-model").write_text("gpt-5.4\n")
    fixture_project = workprompts.register(fixture_home, workprompts.initialize(root / "project-workflow"))
    for name in ("codex-sandbox.yaml", "scratch-credentials.yaml"):
        shutil.copyfile(source_project / name, fixture_project / name)
    github_app_setup.configure_github_app(fixture_home, {**public, "repositories": [repository]},
                                         key_path=github_app.project_key_location(source_home))
    codex_home = fixture_home / "codex"
    codex_home.mkdir(mode=0o700)
    check(stat.S_IMODE((runtime / "credentials/github-app.pem").stat().st_mode) == 0o600,
          "fixture App private file has unsafe mode")
    fixture_bin = root / "bin"
    fixture_bin.mkdir()
    hermes_cli = fixture_bin / "hermes"
    hermes_cli.write_text("#!/bin/sh\nexec " + shlex.join([
        sys.executable, "-c",
        "import argparse; from hermes_cli.kanban import build_parser, kanban_command; "
        "p = argparse.ArgumentParser(prog='hermes'); build_parser(p.add_subparsers(dest='top')); "
        "raise SystemExit(kanban_command(p.parse_args()))",
    ]) + ' "$@"\n')
    hermes_cli.chmod(0o700)
    env = {"PATH": f"{fixture_bin}:{os.environ['PATH']}", "HOME": os.environ["HOME"], "TERM": "xterm-256color",
           "COLUMNS": "105", "LINES": "31", "HERMES_HOME": str(fixture_home), "HERMES_KANBAN_HOME": str(fixture_home),
           "HERMES_KANBAN_BOARD": BOARD, "CODEX_HOME": str(codex_home),
           "HERMES_DASHBOARD_AUTOSTART": "0", "LC_ALL": "C.UTF-8"}
    from hermes_cli import kanban_db as board, kanban_db_connect, kanban_db_workspace
    saved_env = dict(os.environ)
    try:
        os.environ.clear()
        os.environ.update(env)
        database = board.kanban_db_path(board=BOARD)
        check(database.is_relative_to(fixture_home), 'database escaped fixture')
        with kanban_db_connect.connect_closing(db_path=database) as conn:
            card = board.create_task(conn, title="Synthetic Codex takeover verification", assignee=ROLE,
                                     workspace_kind="scratch", completion_contract="local-only", board=BOARD,
                                     body=f"## Worker links\n\n- Repository: [Synthetic scratch](<https://github.com/{repository}>)\n")
            claimed = board.claim_task(conn, card, expect_assignee=ROLE)
            check(claimed is not None, "could not claim the disposable card")
            run_id = claimed.current_run_id
            workspace = kanban_db_workspace.resolve_workspace(claimed, board=BOARD)
            kanban_db_workspace.set_workspace_path(conn, card, workspace)
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
    check(workspace.is_relative_to(fixture_home) and not workspace.is_relative_to(Path("/tmp")), "unexpected fixture workspace")
    return {"env": env, "launcher": str(launcher), "workspace": str(workspace), "database": str(database),
            "card": card, "run_id": run_id, "codex_home": str(codex_home), "runtime": str(runtime),
            "repository": repository}


def wait_for_available_memory(stage, timeout):
    deadline = time.monotonic() + timeout
    while True:
        line = next(line for line in Path("/proc/meminfo").read_text().splitlines()
                    if line.startswith("MemAvailable:"))
        available = int(line.split()[1]) / 1024
        if available >= 1056 or time.monotonic() >= deadline:
            print(f"{stage}: proceeding with {available:.1f} MiB available before the production admission check",
                  flush=True)
            return
        time.sleep(2)


def run_fixture(root, source_home):
    # Exit the preparation interpreter before measuring host startup admission.
    user_home = root / "user"
    user_home.mkdir(mode=0o700)
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(user_home), "LC_ALL": "C.UTF-8"}
    prepared = subprocess.run([sys.executable, __file__, "--home", str(source_home), "--prepare", str(root)],
                              cwd=CHECKOUT, env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    check(prepared.returncode == 0, f"Disposable deployment setup exited {prepared.returncode}: {prepared.stderr[-800:]}")
    state = json.loads(prepared.stdout.splitlines()[-1])
    env = state["env"]
    launcher, workspace, database, codex_home, runtime = (
        Path(state[name]) for name in ("launcher", "workspace", "database", "codex_home", "runtime")
    )
    card, run_id = state["card"], state["run_id"]
    outside = root / "outside-probe"
    with ThreadingHTTPServer(("127.0.0.1", 0), Responses) as server:
        server.probe = selected_probe(outside, state["repository"])
        server.count = {}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        (codex_home / "config.toml").write_text(f"""
model = "gpt-5.4"
model_provider = "fixture"
check_for_update_on_startup = false
[model_providers.fixture]
name = "Fixture"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
""")
        try:
            wait_for_available_memory("dispatch", 30)
            dispatch_env = {**env, "HERMES_KANBAN_TASK": card, "HERMES_KANBAN_RUN_ID": str(run_id),
                            "HERMES_KANBAN_DB": str(database), "HERMES_KANBAN_WORKSPACES_ROOT": str(workspace.parent)}
            dispatch = run([sys.executable, str(runtime / "worker.py"), "run", ROLE, card, str(run_id), "--board", BOARD],
                           root, dispatch_env,
                           timeout=55)
            check(dispatch.returncode == 0, f"Native worker dispatch exited {dispatch.returncode}: "
                  f"{dispatch.stdout[-800:]} {dispatch.stderr[-800:]}")
            dispatch_result = json.loads(dispatch.stdout)
            check(dispatch_result.get("reason") == "Synthetic fixture complete",
                  f"Native worker did not reach synthetic settlement: {dispatch_result}")
            verify_files(workspace, outside, "dispatch")
            card_dir = runtime / "cards" / BOARD / card
            thread = json.loads((card_dir / "workers" / ROLE / "thread.json").read_text())
            check(thread.get("role") == "developer" and thread.get("github_app_required") is True
                  and thread.get("cwd") == str(workspace), "dispatch metadata lost role, cwd, or App requirement")
            profile = thread["sandbox_profile"]
            check(profile.startswith("hermes_kanban_"), "dispatch did not bind the managed profile")
            thread_id = thread["thread_id"]
            lease = card_dir / "run.lock"
            transcript = [str(launcher), ROLE, card, "--board", BOARD]
            take = [*transcript, "--take"]
            for stage in ("before", "after"):
                time.sleep(6)  # Allow production startup admission to settle.
                if stage == "after":
                    shutil.rmtree(workspace)
                    check(not workspace.exists(), "fixture scratch cleanup failed")
                else:
                    for probe in workspace.glob("takeover-*"):
                        probe.unlink()
                    (workspace / "preserved-marker").touch()
                wait_for_available_memory(stage, 55)
                captured = bytearray()
                with tui(take, root, env) as proc:
                    stage_response(proc, captured, lambda output: profile.encode() in output)
                    check(lock_held(lease), f"{stage} operator did not hold the card lease")
                    check(workspace.is_dir(), f"{stage} workspace missing at ready")
                    check((workspace / "preserved-marker").exists() == (stage == "before"),
                          f"{stage} recreation or existing workspace preservation failed")
                    existing = run(transcript, root, env, timeout=10)
                    check(existing.returncode == 0 and "Current named links:" in existing.stdout,
                          f"{stage} transcript view failed")
                    stage_response(proc, captured, lambda output: b"state=idle:app=codex" in output)
                    competing = []
                    competing_thread = threading.Thread(target=lambda: competing.append(run(take, root, env, timeout=25)))
                    competing_thread.start()
                    send(proc, f"Takeover smoke {stage}".encode())
                    time.sleep(0.35)
                    send(proc, b"\r")
                    stage_response(proc, captured, lambda output: (workspace / "takeover-proof").is_file(), timeout=35)
                    verify_files(workspace, outside, stage)
                    competing_thread.join(timeout=25)
                    check(len(competing) == 1 and competing[0].returncode == 1 and "session is busy" in competing[0].stdout,
                          f"{stage} competing takeover did not return busy")
                    send(proc, b"/exit")
                    time.sleep(0.35)
                    send(proc, b"\r")
                    stage_response(proc, captured, lambda output: proc.poll() is not None, timeout=10)
                    check(proc.wait(timeout=5) == 0, f"{stage} terminal exit failed")
                check(not lock_held(lease), f"{stage} operator lease was not released")
                rows = events(codex_home, thread_id)
                check(any(row.get("type") == "response_item" and stage in str(row.get("payload", {}))
                          and f"Takeover smoke {stage}" in str(row.get("payload", {})) for row in rows),
                      f"{stage} operator message is absent from the original rollout")
                turn_contexts = [row["payload"] for row in rows if row.get("type") == "turn_context"]
                context = turn_contexts[-1]
                check(context["approval_policy"] == "never" and context["cwd"] == str(workspace),
                      f"{stage} persisted turn context had the wrong approval policy or cwd")
                print(f"{stage}: original rollout, same managed profile, never approvals, transcript access, "
                      "exclusive takeover and lock release verified", flush=True)
        finally:
            server.shutdown()

def stop_fixture(signum, _frame):
    raise SystemExit(128 + signum)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, required=True, help="configured Hermes deployment runtime")
    parser.add_argument("--state-dir", type=Path, help="writable directory outside Git and /tmp for disposable state")
    parser.add_argument("--expected-head", help="Git commit to verify")
    parser.add_argument("--prepare", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    source_home = args.home.resolve(strict=True)
    if args.prepare:
        print(json.dumps(prepare_fixture(args.prepare, source_home)))
        return
    if not args.state_dir or not args.expected_head:
        parser.error("--state-dir and --expected-head are required")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=CHECKOUT, text=True).strip()
    check(head == args.expected_head, f"Checkout is at {head}, expected {args.expected_head}")
    print(f"Replaying managed Codex takeover on {head}", flush=True)
    signal.signal(signal.SIGTERM, stop_fixture)
    with tempfile.TemporaryDirectory(prefix="codex-takeover-", dir=args.state_dir.resolve(strict=True)) as directory:
        run_fixture(Path(directory), source_home)


if __name__ == "__main__":
    main()
