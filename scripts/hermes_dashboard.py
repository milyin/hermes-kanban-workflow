"""Start the workspace's loopback-only dashboard and show how to connect."""

import argparse
import errno
import getpass
import http.client
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys

from deployment import configured_board, deployment_home, environment
from workprompts import recorded_repository


HOST = "127.0.0.1"
PORT_ENV = "HERMES_DASHBOARD_PORT"
AUTOSTART_ENV = "HERMES_DASHBOARD_AUTOSTART"
LOCK_BUSY = 75


class DashboardPortInUse(RuntimeError):
    pass


def read_dashboard_settings(path):
    try:
        contents = path.read_text()
    except FileNotFoundError:
        return {}

    settings = {}
    for number, line in enumerate(contents.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, value = line.partition("=")
        name = name.rstrip()
        if not separator or not re.fullmatch(r"HERMES_DASHBOARD_[A-Z0-9_]+", name):
            raise ValueError(f"{path}:{number}: expected a HERMES_DASHBOARD_* setting")
        try:
            values = shlex.split(value, comments=True)
        except ValueError as error:
            raise ValueError(f"{path}:{number}: {error}") from error
        if len(values) > 1:
            raise ValueError(f"{path}:{number}: quote values that contain spaces")
        settings[name] = values[0] if values else ""
    return settings


def parse_port(value):
    try:
        port = int(value)
        if 1 <= port <= 65535:
            return port
    except ValueError:
        pass
    raise ValueError("Port must be an integer from 1 to 65535.")


def dashboard_home(port):
    connection = http.client.HTTPConnection(HOST, port, timeout=0.5)
    try:
        connection.request("GET", "/api/status")
        response = connection.getresponse()
        if response.status == 200:
            status = json.loads(response.read(65536))
            if isinstance(status, dict):
                return status.get("hermes_home")
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        connection.close()


def dashboard_running(home, port):
    try:
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((HOST, port))
    except OSError as error:
        if error.errno != errno.EADDRINUSE:
            raise
        if dashboard_home(port) == str(home.resolve()):
            return True
        raise DashboardPortInUse(f"{HOST}:{port} is in use.") from error
    return False


def start_dashboard(workspace, home, port, log):
    if dashboard_running(home, port):
        return

    env = environment(workspace, home=home)
    board = os.environ.get("HERMES_KANBAN_BOARD") or configured_board(home)
    if board:
        env["HERMES_KANBAN_BOARD"] = board
    env["HERMES_DASHBOARD_FILES_ROOT"] = str(recorded_repository(home) or workspace)
    log.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab") as output:
        # Keep direnv's export pipe out of the guarded dashboard and its backend.
        launch = subprocess.Popen(
            ["flock", "-n", "-E", str(LOCK_BUSY), "-o", str(log.parent / "dashboard.lock"),
             sys.executable, "-B", str(Path(__file__).resolve()), "--deployment-root", str(workspace),
             "--serve", str(port)],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            cwd=workspace,
            env=env,
            close_fds=True,
            start_new_session=True,
        )
    try:
        code = launch.wait(timeout=0.2)
    except subprocess.TimeoutExpired:
        return
    if code == LOCK_BUSY:
        raise RuntimeError(f"A dashboard for this checkout is running or starting. See {log}.")
    raise RuntimeError(f"Hermes exited with status {code}. See {log}.")


def ssh_defaults():
    connection = os.environ.get("SSH_CONNECTION", "").split()
    host, port = connection[2:] if len(connection) == 4 else (socket.getfqdn(), "22")
    return host, port, getpass.getuser()


def dashboard_autostart(settings):
    return settings.get(AUTOSTART_ENV) != "0"


def dashboard_access(port, settings):
    if settings.get("HERMES_DASHBOARD_ACCESS") == "local":
        return f"http://{HOST}:{port}/kanban", None

    host, ssh_port, user = ssh_defaults()
    host = settings.get("HERMES_DASHBOARD_SSH_HOST") or host
    ssh_port = parse_port(settings.get("HERMES_DASHBOARD_SSH_PORT") or ssh_port)
    user = settings.get("HERMES_DASHBOARD_SSH_USER") or user
    forward_port = parse_port(settings.get("HERMES_DASHBOARD_FORWARD_PORT") or port)
    tunnel = shlex.join([
        "ssh", "-N", "-o", "ExitOnForwardFailure=yes", "-p", str(ssh_port),
        "-L", f"{HOST}:{forward_port}:{HOST}:{port}", f"{user}@{host}",
    ])
    return f"http://{HOST}:{forward_port}/kanban", tunnel


def dashboard_context(template, root=None):
    if root is None:
        configured = os.environ.get("HERMES_KANBAN_HOME") or os.environ.get("HERMES_HOME")
        root = Path(configured).expanduser().resolve().parent if configured else template.parent
    root = Path(root).resolve()
    return root, deployment_home(root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export-settings", type=Path, help="print dashboard settings as Bash exports")
    parser.add_argument("--deployment-root", type=Path, help="Hermes installation directory")
    parser.add_argument("--serve", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.export_settings is not None:
        try:
            settings = read_dashboard_settings(args.export_settings)
        except (OSError, ValueError) as error:
            print(error, file=sys.stderr)
            return 1
        for name, value in settings.items():
            if name != PORT_ENV:
                print(f"export {name}={shlex.quote(value)}")
        return 0

    try:
        workspace, home = dashboard_context(Path(__file__).resolve().parents[1], args.deployment_root)
        settings = {**read_dashboard_settings(home / "dashboard.env"), **os.environ}
    except (OSError, ValueError) as error:
        print(f"Hermes dashboard not started: {error}", file=sys.stderr)
        return 1

    if args.serve is not None:
        try:
            from service_guard import supervise

            return supervise(workspace, home,
                             ["hermes", "-p", "default", "dashboard", "--isolated", "--host", HOST,
                              "--port", str(args.serve), "--no-open"], os.environ)
        except (OSError, RuntimeError, ValueError) as error:
            print(f"Hermes dashboard not started: {error}", file=sys.stderr)
            return 1

    port_value = settings.get(PORT_ENV)
    if port_value is None:
        return 0
    try:
        port = parse_port(port_value)
    except ValueError:
        print(f"Hermes dashboard not started: {PORT_ENV} must be an integer from 1 to 65535.", file=sys.stderr)
        return 1

    try:
        url, tunnel = dashboard_access(port, settings)
    except ValueError:
        print("Hermes dashboard not started: HERMES_DASHBOARD_SSH_PORT and HERMES_DASHBOARD_FORWARD_PORT "
              "must be ports from 1 to 65535.", file=sys.stderr)
        return 1

    log = home / "cache" / "dashboard.log"
    autostart = dashboard_autostart(settings)
    try:
        if autostart:
            path = environment(workspace, home=home)["PATH"]
            if not all(shutil.which(command, path=path) for command in ("hermes", "flock")):
                raise RuntimeError("hermes and flock are required")
            start_dashboard(workspace, home, port, log)
        else:
            dashboard_running(home, port)
    except DashboardPortInUse as error:
        print(f"Hermes dashboard not started: {error} Choose a free port by setting {PORT_ENV} "
              "before opening the shell.", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Hermes dashboard not started: {error}", file=sys.stderr)
        return 1

    if tunnel:
        print(f"For remote access, run this on your client and keep SSH running.\n  {tunnel}", file=sys.stderr)
    label = "Hermes dashboard URL" if autostart else "Configured Hermes dashboard URL"
    print(f"{label} {url} (server log: {log})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
