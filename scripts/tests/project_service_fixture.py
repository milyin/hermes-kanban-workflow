#!/usr/bin/env python3
"""Exercise guarded project servers and native cron with disposable Hermes homes."""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch
from uuid import uuid4

from gateway.control_socket import identify_gateway

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cron_dashboard_fixture import available_port, install
from deployment import environment
from hermes_dashboard import dashboard_home, start_dashboard
from hermes_fixture import local_provider
from project_service import REGISTRATION, control, scheduler_status, systemctl, unit_file, unit_text
from runtime_packages import CODE_ROOT
from service_guard import DELETED


def wait_for(predicate, seconds, description):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.25)
    raise RuntimeError(f"Timed out waiting for {description}")


def run_checked(command, *, env):
    result = subprocess.run(command, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                            timeout=30, text=True)
    if result.returncode:
        raise RuntimeError(f"{shlex.join(command)} exited {result.returncode}: {result.stderr.strip()}")
    return result.stdout


def port_closed(port):
    with socket.socket() as connection:
        connection.settimeout(.5)
        return connection.connect_ex(("127.0.0.1", port)) != 0


class FixtureProject:
    def __init__(self, base, name, launcher, provider, use_systemd, stack, *, sessions_only=False):
        self.root = base / name
        self.home, _ = install(self.root, str(launcher), {**os.environ, "HOME": str(base / "user")}, provider)
        # A script-only job needs just the default profile. Keep the two-server
        # fixture small enough for hosts that share memory with live projects.
        shutil.rmtree(self.home / "profiles")
        self.log = stack.enter_context((base / f"{name}.log").open("w+"))
        self.log_path = Path(self.log.name)
        self.receipts = base / f"{name}.receipts"
        self.port = available_port()
        self.use_systemd = use_systemd
        self.stack = stack
        self.env = environment(self.root, home=self.home)
        script = self.home / "scripts/fixture.sh"
        script.parent.mkdir(exist_ok=True)
        script.write_text("#!/bin/sh\nprintf '%s\\n' ran >> " + shlex.quote(str(self.receipts)) + "\n")
        script.chmod(0o700)
        run_checked(["hermes", "-p", "default", "cron", "create", "* * * * *",
                     "--script", script.name, "--no-agent", "--name", "synthetic repeat",
                     "--deliver", "local", "--workdir", str(self.root)], env=self.env)
        if sessions_only:
            owner = subprocess.Popen(
                ["hermes", "-p", "default", "gateway", "run", "--sessions-only", "--no-supervise"],
                env=self.env, stdout=self.log, stderr=subprocess.STDOUT, start_new_session=True,
            )
            stack.callback(self.stop_guard, owner)
            try:
                wait_for(lambda: (identify_gateway(self.home, timeout=1) or {}).get("state") == "ready",
                         40, "sessions-only gateway")
            except RuntimeError:
                self.diagnostics()
                raise
            assert "sessions only" in scheduler_status(self.home)[1]
            print("A live sessions-only gateway reports that cron is off.")
        self.marker = self.home / CODE_ROOT.parent / (REGISTRATION + uuid4().hex)
        self.marker.touch()
        if use_systemd:
            self.unit = unit_file(self.marker)
            stack.callback(self.remove_unit)
            control(self.root, self.home, "enable")
        else:
            unit = base / f"workflow-fixture-{name}.service"
            unit.write_text(unit_text(self.root, self.home, self.marker, self.home / "bin/hermes", self.env["PATH"]))
            run_checked(["systemd-analyze", "verify", str(unit)], env=self.env)
            self.launch()

    def remove_unit(self):
        if self.unit.is_file():
            systemctl("disable", "--now", self.unit.name)
            self.unit.unlink()
            systemctl("daemon-reload")

    def diagnostics(self):
        for path in (self.log_path, self.root / "hermes-cli.log", self.home / "cache/dashboard.log",
                     self.home / "logs/gateway.log", self.home / "cron/jobs.json",
                     self.home / "cron/ticker_heartbeat", self.home / "cron/ticker_last_success",
                     self.home / "cron/ticker_error"):
            if path.exists():
                print(path.read_text()[-8000:], file=sys.stderr)

    def launch(self):
        command = [sys.executable, "-B", str(self.home / CODE_ROOT / "project_service.py"), str(self.root),
                   self.marker.name, str(self.home / "bin/hermes")]
        self.guard = subprocess.Popen(command, env=self.env, stdout=self.log, stderr=subprocess.STDOUT)
        self.stack.callback(self.stop_guard, self.guard)

    @staticmethod
    def stop_guard(guard):
        if guard.poll() is None:
            guard.terminate()
            guard.wait(timeout=12)

    def gateway_pid(self):
        return json.loads((self.home / "gateway.pid").read_text())["pid"]

    def completed(self):
        try:
            records = json.loads((self.home / "cron/jobs.json").read_text())["jobs"]
            if records[0]["last_status"] == "ok" and not records[0].get("fire_claim"):
                return records[0]["last_run_at"], len(self.receipts.read_text().splitlines())
        except (FileNotFoundError, KeyError, IndexError):
            return None

    def check_cron(self, previous=None):
        wait_for(lambda: scheduler_status(self.home)[0], 170, f"{self.root.name} cron heartbeat")
        receipt = wait_for(lambda: (result := self.completed()) and (previous is None or result[1] > previous[1])
                           and result, 130, f"{self.root.name} scheduled receipt")
        print(f"{self.root.name} completed {receipt[1]} native scheduled runs.")
        return receipt

    def start_dashboard(self):
        with_env = self.home / "cache/dashboard.log"
        start_dashboard(self.root, self.home, self.port, with_env)
        wait_for(lambda: dashboard_home(self.port) == str(self.home), 45, "project dashboard")

    def crash(self):
        old_pid = self.gateway_pid()
        os.kill(old_pid, signal.SIGKILL)
        if not self.use_systemd:
            assert self.guard.wait(timeout=12) == 137, self.guard.returncode
            self.launch()
        return old_pid

    def delete(self):
        pid = self.gateway_pid()
        started = time.monotonic()
        shutil.rmtree(self.root)
        wait_for(lambda: not Path(f"/proc/{pid}").exists() and port_closed(self.port),
                 10, "deleted gateway and dashboard to stop")
        print(f"Deleted {self.root.name}: gateway and dashboard stopped in {time.monotonic() - started:.2f}s")
        assert not self.marker.exists()
        assert not (self.home / ".clean_shutdown").exists(), "The gateway wrote shutdown state after deletion"
        if self.use_systemd:
            systemctl("daemon-reload")
            systemctl("start", self.unit.name)
            assert systemctl("show", self.unit.name, "--property=MainPID", "--value", capture=True) == "0"
        else:
            assert self.guard.wait(timeout=2) == DELETED, self.guard.returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--systemd", action="store_true", help="use a disposable user's real systemd manager")
    args = parser.parse_args()
    if args.systemd:
        systemctl("show-environment", capture=True)
        main_state = systemctl("show", "hermes-gateway.service",
                               "--property=ActiveState,UnitFileState", capture=True)
        state = dict(line.split("=", 1) for line in main_state.splitlines())
        assert state["ActiveState"] == "inactive" and state["UnitFileState"] in ("", "disabled", "masked"), main_state
    with ExitStack() as stack:
        base = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="workflow-service-", dir="/tmp")))
        provider = stack.enter_context(local_provider())
        launcher = base / "hermes"
        pythonpath = os.environ.get("PYTHONPATH", "")
        launcher.write_text("#!/bin/sh\nexport PYTHONPATH=" + shlex.quote(pythonpath)
                            + "\nexec " + shlex.quote(sys.executable) + ' -B -m hermes_cli.main "$@"\n')
        launcher.chmod(0o700)

        # Native Hermes' main home is disposable and has no gateway enabled or started.
        allowed = ("PATH", "PYTHONPATH", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "DBUS_SESSION_BUS_ADDRESS",
                   "HERMES_PROJECT_HEAVY_FIXTURE_ID")
        env = {key: os.environ[key] for key in allowed if key in os.environ}
        env.update(HOME=os.environ["HOME"] if args.systemd else str(base / "user"),
                   HERMES_INSTALL_STATE_DIR=str(base / "launcher"), HERMES_KANBAN_DISPATCH_IN_GATEWAY="0",
                   NO_COLOR="1", HERMES_WEB_DIST=str(Path(__import__("hermes_cli").__file__).parent / "web_dist"))
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        (base / "user").mkdir()
        first = FixtureProject(base, "first", launcher, provider, args.systemd, stack, sessions_only=True)
        projects = [first]
        try:
            first.start_dashboard()
            before = first.check_cron()
            old_pid = first.crash()
            first.check_cron(before)
            assert first.gateway_pid() != old_pid
            print("The replacement gateway completed a scheduled job after SIGKILL.")
            second = FixtureProject(base, "second", launcher, provider, args.systemd, stack)
            projects.append(second)
            second.check_cron()
            first.delete()
            deleted_receipts = first.receipts.read_bytes()
            second.check_cron(second.completed())
            assert first.receipts.read_bytes() == deleted_receipts
            print("Deleting the first project stopped its scheduling while the second kept running.")
            if args.systemd:
                systemctl("stop", second.unit.name)
                shutil.rmtree(second.root)
                systemctl("daemon-reload")
                systemctl("start", second.unit.name)
                assert systemctl("show", second.unit.name, "--property=MainPID", "--value", capture=True) == "0"
                assert main_state == systemctl("show", "hermes-gateway.service",
                                               "--property=ActiveState,UnitFileState", capture=True)
                print("An installation removed while stopped also skipped activation. Main gateway state was unchanged.")
        except Exception:
            for project in projects:
                project.diagnostics()
            raise


if __name__ == "__main__":
    main()
