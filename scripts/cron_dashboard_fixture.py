#!/usr/bin/env python3
"""Exercise the installed Cron dashboard against a disposable native Hermes gateway."""
import argparse
from contextlib import ExitStack, contextmanager
from importlib.util import find_spec
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import tempfile
from urllib.error import URLError
from urllib.request import urlopen

import yaml

from hermes_fixture import (
    CONTEXT_LENGTH, MODEL, PROBE, PROBE_REPLY, SCHEDULE_MARKER, local_provider, stop_gateway, wait_for,
)
from runtime_packages import deploy, prepare
from workprompts import initialize, register


ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def process(args, root, env, name):
    with (root / f"{name}.log").open("w+") as output:
        child = subprocess.Popen(args, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                 stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            yield child
        except Exception:
            output.seek(0)
            print(f"{name} fixture log:\n{output.read()[-4000:]}", file=sys.stderr)
            raise
        finally:
            stop_gateway(child)


def install(root, binary, env, provider):
    home = root / ".hermes-local"
    project = initialize(root / "project-workflow")
    register(home, project)
    deploy(prepare(ROOT, home))

    venv = home / "workflow-venv/bin"
    venv.mkdir(parents=True)
    python = venv / "python"
    python.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
    python.chmod(0o700)

    # The installed dashboard helper starts with a scrubbed environment.
    # Pin its native Hermes commands to the same disposable user as the dashboard.
    launch = home / "bin/hermes"
    launch.parent.mkdir(exist_ok=True)
    pinned = {key: env[key] for key in ("HOME", "HERMES_INSTALL_STATE_DIR")}
    launch.write_text("#!/bin/sh\nexport " + " ".join(
        f"{key}={shlex.quote(value)}" for key, value in pinned.items()
    ) + "\nexec " + shlex.quote(binary) + ' "$@" 2>> ' + shlex.quote(str(root / "hermes-cli.log")) + "\n")
    launch.chmod(0o700)

    config = {
        "timezone": "Etc/UTC",
        "plugins": {"enabled": ["hermes-kanban-workflow"]},
        "kanban": {"dispatch_in_gateway": False},
        "model": {
            "provider": "custom", "default": MODEL, "context_length": CONTEXT_LENGTH,
            "api_key": "synthetic-fixture-key", "base_url": f"http://127.0.0.1:{provider.server_port}/v1",
        },
        "model_catalog": {"enabled": False},
    }
    for profile in (home, home / "profiles/architect"):
        profile.mkdir(exist_ok=True, parents=True)
        (profile / "config.yaml").write_text(yaml.safe_dump(config))
    return home, project


def available_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def reachable(url):
    try:
        with urlopen(url, timeout=1) as response:
            return response.status == 200
    except (OSError, URLError):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium", type=Path, required=True)
    parser.add_argument("--playwright", type=Path, required=True, help="path to the playwright-core package")
    parser.add_argument("--web-dist", type=Path, help="directory with the prebuilt native dashboard")
    args = parser.parse_args()
    if sys.prefix == sys.base_prefix:
        parser.error("Run this fixture with a provisioned Hermes Python environment.")
    spec = find_spec("hermes_cli")
    web_dist = args.web_dist or (Path(spec.origin).parent / "web_dist" if spec and spec.origin else None)
    if web_dist is None or not (web_dist / "index.html").is_file():
        parser.error("Provide the native dashboard build using --web-dist.")
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="workflow-cron-", dir="/tmp")))
        provider = stack.enter_context(local_provider())
        receipts = []
        # Count provider requests carrying the fixture marker without retaining their contents.
        original_set = provider.scheduled.set

        def receipt():
            receipts.append(SCHEDULE_MARKER)
            original_set()

        provider.scheduled.set = receipt
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(root / "user"),
            "HERMES_INSTALL_STATE_DIR": str(root / "launcher"),
            "HERMES_KANBAN_DISPATCH_IN_GATEWAY": "0",
            "HERMES_GATEWAY_NO_SUPERVISE": "1",
            "HERMES_WEB_DIST": str(web_dist.resolve()),
            "HERMES_TIMEZONE": "Etc/UTC",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        Path(env["HOME"]).mkdir()
        binary = str(root / "hermes")
        launcher = Path(binary)
        launcher.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) +
                            " -B -m hermes_cli.main " + ' "$@"\n')
        launcher.chmod(0o700)
        home, project = install(root / "first", binary, env, provider)
        other, other_project = install(root / "second", binary, env, provider)
        other_config = other_project / "cron.yaml"
        other_config.write_text("jobs: {}\n")
        config = project / "cron.yaml"
        config.write_text("""check_quota: false
modes:
  fixture: [toolset:skills]
  fixture-unavailable: [toolset:missing_fixture_tools]
jobs:
  strategic:
    elements:
      architect-memory: {enabled: false}
      coordinator-memory: {enabled: false}
      developer-memory: {enabled: false}
      reviewer-memory:
        profile: architect
        mode: fixture
        prompts: [fixture.md]
  tactical: {enabled: false}
  operational: {enabled: false}
""")
        (project / "fixture.md").write_text(SCHEDULE_MARKER + "\n")
        runtime = home / "kanban-workflow"
        default_bytes = (runtime / "code/cron.yaml").read_bytes()
        state = runtime / "proxy-cron-state.json"
        state.write_text('{"strategic": 1}\n')
        native_state = home / "cron/jobs.json"
        native_state.parent.mkdir(exist_ok=True)
        native_state.write_text('{"jobs": [{"id": "fixture-pause", "enabled": false, "state": "paused"}]}\n')
        env.update(HERMES_HOME=str(home), HERMES_KANBAN_HOME=str(home))
        from gateway.control_socket import identify_gateway

        gateway = stack.enter_context(process(
            [binary, "gateway", "run", "--sessions-only"], root, env, "gateway"))
        wait_for(lambda: (identify_gateway(home, timeout=1) or {}).get("state") == "ready",
                 gateway, 60, "gateway readiness")
        probe = subprocess.run(
            [binary, "-p", "architect", "chat", "--oneshot", "--format", "stream-json", "-q", PROBE],
            env=env, cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=70,
        )
        assert probe.returncode == 0 and PROBE_REPLY in probe.stdout, (probe.returncode, probe.stdout, probe.stderr)
        port = available_port()
        dashboard_code = (
            "from hermes_cli.web_server import start_server; "
            f"start_server(host='127.0.0.1', port={port}, open_browser=False, isolated=True)"
        )
        dashboard = stack.enter_context(process(
            [sys.executable, "-B", "-c", dashboard_code], root, env, "dashboard"))
        url = f"http://127.0.0.1:{port}"
        wait_for(lambda: reachable(url + "/"), dashboard, 75, "dashboard readiness")
        before = native_state.read_bytes()
        local = json.loads(subprocess.check_output(
            [sys.executable, "-B", str(runtime / "code/dashboard_cron.py")],
            env=env, cwd=root, timeout=20))
        assert "revision" in local, local
        # Even with first's home exported, the second helper stays bound to its installed copy.
        isolated = json.loads(subprocess.check_output(
            [sys.executable, "-B", str(other / "kanban-workflow/code/dashboard_cron.py")],
            env=env, cwd=root, timeout=20))
        assert isolated["project_path"] == str(other_config), isolated
        try:
            subprocess.run(["node", str(ROOT / "scripts/cron_dashboard_fixture.cjs"),
                            str(args.playwright), str(args.chromium), url, str(runtime), isolated["revision"]],
                           env=env, cwd=root, check=True, timeout=180)
        except subprocess.SubprocessError:
            cli_log = home.parent / "hermes-cli.log"
            if cli_log.exists():
                print(cli_log.read_text()[-4000:], file=sys.stderr)
            raise
        assert receipts == [SCHEDULE_MARKER], receipts
        assert state.read_bytes() == b'{"strategic": 1}\n'
        assert native_state.read_bytes() == before
        assert (runtime / "code/cron.yaml").read_bytes() == default_bytes
        assert other_config.read_text() == "jobs: {}\n"
        assert not (other / "kanban-workflow/proxy-cron-state.json").exists()
        # The real proxy takes the next due slot and invokes the selected profile again.
        result = subprocess.run([sys.executable, "-B", str(runtime / "code/proxy_cron.py")],
                                env=env, cwd=root, text=True, capture_output=True, timeout=60, check=True)
        assert "strategic/plan (architect)" in result.stdout, result.stdout
        assert "strategic/reviewer-memory (architect)" in result.stdout, result.stdout
        assert json.loads(state.read_bytes())["strategic"] > 1
        assert receipts == [SCHEDULE_MARKER] * 3, receipts
        assert native_state.read_bytes() == before
        settings = yaml.safe_load(config.read_bytes())
        assert settings["modes"]["fixture"] == ["toolset:skills"]
        assert settings["check_quota"] is False
        print("One selected synthetic receipt, unchanged schedule bookkeeping, and a normal next proxy tick verified.")


if __name__ == "__main__":
    main()
