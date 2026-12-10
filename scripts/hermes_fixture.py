#!/usr/bin/env python3
"""Run native Hermes against a deterministic local model in a disposable installation."""

import argparse
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time

import yaml


MODEL = "fixture-model"
CONTEXT_LENGTH = 64_000
PROBE = "Synthetic Hermes connectivity check."
PROBE_REPLY = "Synthetic provider reachable."
SCHEDULE_MARKER = "HERMES_FIXTURE_SCHEDULE"
SCHEDULE_ACTION = "strategic/plan (architect)"
SCHEDULE_REPLY = "Synthetic Architect scheduled turn finished."
PROFILE = Path("profiles/architect/config.yaml")


class Provider(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def send_json(self, value, *, status=200):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path not in {"/v1/models", "/api/v1/models"}:
            self.send_error(404)
            return
        self.send_json({"object": "list", "data": [{"id": MODEL, "object": "model"}]})

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        try:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompts = [str(message.get("content")) for message in request["messages"]
                       if message.get("role") == "user"]
        except (KeyError, TypeError, ValueError):
            self.send_error(400)
            return
        scheduled = any(SCHEDULE_MARKER in prompt for prompt in prompts)
        reply = SCHEDULE_REPLY if scheduled else PROBE_REPLY
        if scheduled:
            self.server.scheduled.set()
        common = {"id": "chatcmpl-hermes-fixture", "created": int(time.time()), "model": MODEL}
        if not request.get("stream"):
            choice = {"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}
            self.send_json({**common, "object": "chat.completion", "choices": [choice]})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for delta, reason in [({"role": "assistant", "content": reply}, None), ({}, "stop")]:
            choice = {"index": 0, "delta": delta, "finish_reason": reason}
            event = {**common, "object": "chat.completion.chunk", "choices": [choice]}
            self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


@contextmanager
def local_provider():
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        server.scheduled = Event()
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def wait_for(check, gateway, timeout, description):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if gateway.poll() is not None:
            raise RuntimeError(f"Gateway exited {gateway.returncode} while waiting for {description}")
        if check():
            return
        time.sleep(0.5)
    raise RuntimeError(f"Timed out waiting for {description}")


def stop_gateway(gateway):
    if gateway.poll() is None:
        os.killpg(gateway.pid, signal.SIGINT)
        try:
            gateway.wait(timeout=20)
        except subprocess.TimeoutExpired:
            os.killpg(gateway.pid, signal.SIGKILL)
            gateway.wait()


def settings(path):
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def completed_architect_run(result, previous, output_dir, existing_receipts):
    completed = result.get("last_run_at")
    if result.get("last_status") != "ok" or not completed or completed == previous:
        return False
    completed_at = datetime.fromisoformat(completed).timestamp()
    receipts = [path for path in output_dir.glob("*.md") if path not in existing_receipts]
    if not receipts:
        return False
    latest = max(receipts, key=lambda path: path.name)
    if latest.stat().st_mtime > completed_at:
        return False
    receipt = latest.read_text(encoding="utf-8")
    return (f"**Job ID:** {result['id']}\n" in receipt
            and f"\n{SCHEDULE_ACTION}\n{SCHEDULE_REPLY}\n" in receipt)


def run(home, binary, scheduled, timeout):
    if home.name != ".hermes-local" or any((path / ".git").exists() for path in (home, *home.parents)):
        raise ValueError("Use a disposable .hermes-local installation outside Git checkouts")
    if (home / "gateway.pid").exists() or (home / ".test-github-session.json").exists():
        raise ValueError("Stop the fixture gateway and finish any scratch credential session first")
    if settings(home / "config.yaml").get("kanban", {}).get("dispatch_in_gateway") is not False:
        raise ValueError("Set kanban.dispatch_in_gateway to false in the fixture")
    registry = home / "cron/jobs.json"

    def jobs():
        return json.loads(registry.read_text(encoding="utf-8"))["jobs"]

    (proxy,) = jobs()
    if proxy.get("enabled") or proxy.get("script") != "hermes-kanban-proxy.sh" or not proxy.get("no_agent"):
        raise ValueError("Pause the fixture's sole script-only Kanban Schedule Proxy before running")
    profile = home / PROFILE
    original = profile.read_bytes()
    config = yaml.safe_load(original) or {}
    root = home.parent

    with tempfile.TemporaryDirectory(prefix="hermes-fixture-", dir=root) as user, local_provider() as provider:
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": user,
            "HERMES_HOME": str(home),
            "HERMES_KANBAN_HOME": str(home),
            "CODEX_HOME": str(home / "codex"),
            "HERMES_ENABLE_PROJECT_PLUGINS": "0",
            "HERMES_KANBAN_DISPATCH_IN_GATEWAY": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if os.environ.get("HERMES_INSTALL_STATE_DIR"):
            env["HERMES_INSTALL_STATE_DIR"] = os.environ["HERMES_INSTALL_STATE_DIR"]

        def cli(*args):
            result = subprocess.run([binary, *args], cwd=root, env=env, text=True, capture_output=True,
                                    timeout=timeout, check=False)
            if result.returncode:
                raise RuntimeError(f"Hermes {' '.join(args[:3])} exited {result.returncode}: "
                                   f"{result.stderr.strip()}\n{result.stdout.strip()}")
            return result.stdout

        config["model"] = {
            "provider": "custom", "default": MODEL, "context_length": CONTEXT_LENGTH,
            "api_key": "synthetic-fixture-key", "base_url": f"http://127.0.0.1:{provider.server_port}/v1",
        }
        config["model_catalog"] = {"enabled": False}
        gateway_log = home / "logs/gateway.log"
        offset = gateway_log.stat().st_size if gateway_log.is_file() else 0
        output_path = root / "hermes-fixture-gateway.log"
        gateway = None
        resumed = False
        try:
            profile.write_text(yaml.safe_dump(config), encoding="utf-8")
            with output_path.open("w", encoding="utf-8") as output:
                gateway = subprocess.Popen([binary, "gateway", "run"], cwd=root, env=env,
                                           stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
                wait_for(lambda: gateway_log.is_file()
                         and b"Cron scheduler will tick" in gateway_log.read_bytes()[offset:],
                         gateway, timeout, f"gateway readiness (see {output_path})")
                probe = cli("-p", "architect", "chat", "--oneshot", "--format", "stream-json", "-q", PROBE)
                if PROBE_REPLY not in probe:
                    raise RuntimeError("Architect did not return the synthetic connectivity reply")
                print(PROBE_REPLY, flush=True)
                if scheduled:
                    output_dir = home / "cron/output" / proxy["id"]
                    existing_receipts = set(output_dir.glob("*.md"))
                    resumed = True
                    cli("-p", "default", "cron", "resume", proxy["id"])
                    wait_for(provider.scheduled.is_set, gateway, timeout, "scheduled Architect model request")
                    wait_for(lambda: completed_architect_run(
                        jobs()[0], proxy.get("last_run_at"), output_dir, existing_receipts),
                        gateway, timeout, "completed native Architect receipt")
                    result = jobs()[0]
                    print(f"{SCHEDULE_REPLY} Cron {result['id']} reported ok at {result['last_run_at']}.")
        finally:
            with defer_sigterm():
                try:
                    if resumed:
                        cli("-p", "default", "cron", "pause", proxy["id"])
                finally:
                    try:
                        if gateway is not None:
                            stop_gateway(gateway)
                    finally:
                        profile.write_bytes(original)


@contextmanager
def defer_sigterm():
    interrupted = False

    def remember(_signum, _frame):
        nonlocal interrupted
        interrupted = True

    previous = signal.signal(signal.SIGTERM, remember)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)
    if interrupted:
        raise KeyboardInterrupt


def terminate(_signum, _frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True, type=Path, help="disposable installed .hermes-local")
    parser.add_argument("--hermes", default="hermes", help="native Hermes launcher")
    parser.add_argument("--scheduled", action="store_true", help="wait for a due Architect fixture job")
    parser.add_argument("--timeout", type=int, default=420, help="seconds allowed per check")
    args = parser.parse_args()
    binary = shutil.which(args.hermes)
    if not binary or args.timeout < 1:
        parser.error("provide an executable Hermes launcher and positive timeout")
    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        run(args.home.resolve(), str(Path(binary).absolute()), args.scheduled, args.timeout)
    except KeyboardInterrupt:
        parser.exit(130, "Hermes fixture: cancelled\n")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Hermes fixture: {error}\n")
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    main()
