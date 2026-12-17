"""Install and control a systemd user gateway for one Workflow deployment."""

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid

from deployment import deployment_home, environment
from runtime_packages import CODE_ROOT, check_parents, info, read_file, write_atomic
from service_guard import DELETED, supervise


REGISTRATION = "gateway-enabled-"
UNIT_PREFIX = "hermes-workflow-"
UNIT_HEADER = "# Managed by Hermes Kanban Workflow\n"
MAX_TICK_AGE = 180


def registration(home):
    base = home / CODE_ROOT.parent
    check_parents(home, base / REGISTRATION)
    files = sorted(path for path in base.glob(f"{REGISTRATION}*")
                   if re.fullmatch(r"[a-f0-9]{32}", path.name[len(REGISTRATION):]))
    if len(files) > 1:
        raise ValueError(f"Multiple project gateway registrations in {base}")
    if files:
        check_parents(home, files[0])
        read_file(files[0])
        return files[0]
    return None


def unit_file(marker):
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    if not config.is_absolute():
        raise ValueError("XDG_CONFIG_HOME must be absolute for the project gateway.")
    return config / "systemd/user" / f"{UNIT_PREFIX}{marker.name[len(REGISTRATION):]}.service"


def unit_value(value):
    value = str(value)
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Project service paths and PATH cannot contain control characters.")
    return value.replace("%", "%%")


def unit_text(root, home, marker, executable, path):
    python = home / "workflow-venv/bin/python"
    script = home / CODE_ROOT / "project_service.py"
    args = (python, "-B", script, str(root), marker.name, executable)
    command = " ".join(json.dumps(unit_value(arg), ensure_ascii=False) for arg in args)
    return UNIT_HEADER + f"""[Unit]
Description=Hermes Kanban Workflow project gateway
ConditionPathExists={unit_value(marker)}
ConditionFileIsExecutable={unit_value(python)}
ConditionPathExists={unit_value(script)}
StartLimitIntervalSec=120
StartLimitBurst=5

[Service]
Type=exec
Environment={json.dumps(unit_value("PATH=" + path), ensure_ascii=False)}
ExecStart=:{command}
Restart=always
RestartSec=5
SuccessExitStatus={DELETED}
RestartPreventExitStatus={DELETED} 78
KillMode=mixed
TimeoutStopSec=10

[Install]
WantedBy=default.target
"""


def systemctl(*args, capture=False):
    command = ["systemctl", "--user", *args]
    result = subprocess.run(command, text=True, timeout=30,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if capture else None,
                            stderr=subprocess.PIPE)
    if result.returncode:
        raise RuntimeError(f"{shlex.join(command)} exited {result.returncode}: {result.stderr.strip()}")
    return result.stdout.strip() if capture else None


def owned_unit(unit, marker):
    if info(unit) is None:
        return False
    content = read_file(unit)[0].decode()
    if not content.startswith(UNIT_HEADER) or f"ConditionPathExists={unit_value(marker)}" not in content.splitlines():
        raise ValueError(f"Project service path is occupied: {unit}")
    return True


def gateway_command(env):
    launcher = shutil.which("hermes", path=env["PATH"])
    if not launcher:
        raise ValueError("Hermes is missing from the project gateway's PATH.")
    return [os.path.abspath(launcher), "-p", "default", "gateway", "run", "--no-supervise", "--external-supervisor"]


def check_gateway_command(command, env):
    result = subprocess.run([*command[:5], "--help"], check=True, capture_output=True, text=True,
                            env=env, stdin=subprocess.DEVNULL, timeout=30)
    if not all(flag in result.stdout for flag in command[5:]):
        raise ValueError("Upgrade Hermes for gateway run --no-supervise and --external-supervisor support.")


def enable(root, home, marker):
    if sys.platform != "linux":
        raise ValueError("The unattended project gateway requires a Linux systemd user manager.")
    env = environment(root, home=home)
    # A user manager does not inherit the launching terminal's tool search path.
    path = os.pathsep.join(entry for entry in env["PATH"].split(os.pathsep) if os.path.isabs(entry))
    env["PATH"] = path
    command = gateway_command(env)
    check_gateway_command(command, env)
    systemctl("show-environment", capture=True)
    if marker is None:
        marker = home / CODE_ROOT.parent / (REGISTRATION + uuid.uuid4().hex)
        check_parents(home, marker)
        write_atomic(marker, b"", 0o600)
    unit = unit_file(marker)
    if not owned_unit(unit, marker):
        write_atomic(unit, unit_text(root, home, marker, command[0], path).encode(), 0o644)
    systemctl("daemon-reload")
    check_fragment(unit)
    systemctl("enable", "--now", unit.name)
    print(f"Enabled {unit.name}. Check scheduler readiness with ./workflow setup service status.")


def check_fragment(unit):
    fragment = systemctl("show", unit.name, "--property=FragmentPath", "--value", capture=True)
    if not fragment or Path(fragment).resolve() != unit.resolve():
        raise ValueError(f"Expected user service {unit}, found {fragment or 'no unit'}.")


def disable(home):
    marker = registration(home)
    if marker is None:
        return
    unit = unit_file(marker)
    if owned_unit(unit, marker):
        systemctl("daemon-reload")
        check_fragment(unit)
        systemctl("disable", "--now", unit.name)
        unit.unlink()
        systemctl("daemon-reload")
    marker.unlink()


def scheduler_status(home, *, supervisor=None):
    """Use a successful native tick and heartbeat from the live project gateway."""
    try:
        record = json.loads((home / "gateway.pid").read_text())
        pid = record["pid"]
        argv = record["argv"]
        if type(pid) is not int or pid <= 0 or record["hermes_home"] != str(home) or not isinstance(argv, list):
            raise ValueError("Wrong gateway identity")
        # /proc stat's comm field can contain spaces and closing parentheses.
        fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
        started = int(fields[19])
        if fields[0] == b"Z" or started != record["start_time"]:
            raise ValueError("Stale gateway identity")
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        return False, "Cron is waiting for a live project gateway."
    if "--sessions-only" in argv:
        return False, "Cron is off. The project gateway serves sessions only."
    if supervisor is not None and int(fields[1]) != supervisor:
        return False, "The live project gateway is outside the registered service. Check the user service before relying on cron."

    try:
        epoch, writer = (home / "cron/ticker_heartbeat").read_text().split()
        success = float((home / "cron/ticker_last_success").read_text())
        now = time.time()
        birth = now - time.clock_gettime(time.CLOCK_BOOTTIME) + started / os.sysconf("SC_CLK_TCK")
        if int(writer) == pid and all(max(birth, now - MAX_TICK_AGE) <= stamp <= now
                                      for stamp in (float(epoch), success)):
            return True, f"Cron is ready. Last successful project tick was {int(now - success)} seconds ago (PID {pid})."
    except (OSError, ValueError):
        pass
    return False, f"Cron has no recent successful tick from project gateway PID {pid}."


def control(root, home, action):
    marker = registration(home)
    if action == "enable":
        enable(root, home, marker)
    elif action == "restart":
        if marker is None or not owned_unit(unit_file(marker), marker):
            raise ValueError("Enable the project gateway first with ./workflow setup service enable.")
        unit = unit_file(marker)
        check_fragment(unit)
        systemctl("restart", unit.name)
    elif action == "disable":
        disable(home)
    elif action == "status":
        supervisor = None
        if marker is not None:
            unit = unit_file(marker)
            check_fragment(unit)
            state = systemctl("show", unit.name, "--property=ActiveState,SubState,MainPID", capture=True)
            fields = dict(line.split("=", 1) for line in state.splitlines())
            print(f"Project gateway {unit.name} is {fields['ActiveState']} ({fields['SubState']}).")
            supervisor = int(fields["MainPID"])
        ready, message = scheduler_status(home, supervisor=supervisor)
        print(message)
        return 0 if ready else 1
    return 0


def run_gateway(root, home, marker=None, executable=None):
    env = environment(root, home=home)
    command = gateway_command(env) if executable is None else [
        executable, "-p", "default", "gateway", "run", "--no-supervise", "--external-supervisor",
    ]
    if executable is None:
        check_gateway_command(command, env)
    return supervise(root, home, command, env, registration=marker)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("marker")
    parser.add_argument("hermes")
    args = parser.parse_args()
    try:
        home = deployment_home(args.root)
        marker = registration(home)
        if marker is None or marker.name != args.marker:
            return DELETED
        return run_gateway(args.root, home, marker, args.hermes)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
