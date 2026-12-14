"""Run the #165 acceptance fixtures offline with the selected workflow Python."""
from pathlib import Path
import os
import shlex
import site
import subprocess
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[2]
SYSTEM_PATH = "/usr/bin:/bin"
DIAGNOSTICS = """\
import faulthandler
import os
from pathlib import Path
import sys
import traceback

trace_dir = Path(os.environ["FIELD_SERVICE_TRACE_DIR"])
stack = (trace_dir / f"python-{os.getpid()}.stack").open("w")
faulthandler.dump_traceback_later(12, repeat=True, file=stack)

def record_child(event, args):
    if event == "subprocess.Popen":
        _, command, cwd, _ = args
        with (trace_dir / f"python-{os.getpid()}.child").open("w") as log:
            print(f"{command!r} (cwd={cwd!r})", file=log)
            traceback.print_stack(limit=8, file=log)

sys.addaudithook(record_child)
"""


def report_failure(trace_dir):
    trace = trace_dir / "git.trace"
    if trace.exists():
        print("Latest Git commands:", file=sys.stderr)
        print("\n".join(trace.read_text(errors="replace").splitlines()[-16:]), file=sys.stderr)
    commands = sorted(trace_dir.glob("*.child"), key=lambda path: path.stat().st_mtime, reverse=True)
    for path in commands[:5]:
        print(f"{path.stem} latest child: {path.read_text().rstrip()}", file=sys.stderr)
        stack = path.with_suffix(".stack")
        if stack.exists():
            print("\n".join(stack.read_text().splitlines()[-24:]), file=sys.stderr)


def run_step(command, env, trace_dir, seconds):
    bounded = ["/usr/bin/timeout", "--kill-after=5s", f"{seconds}s", *command]
    print(shlex.join(bounded), flush=True)
    status = subprocess.run(bounded, cwd=ROOT, env=env).returncode
    if status:
        print(f"Exit {status}: {shlex.join(bounded)}", file=sys.stderr)
        report_failure(trace_dir)
    return status


def main():
    print(f"Workflow Python {sys.executable} ({sys.version.split()[0]})", flush=True)
    with TemporaryDirectory(prefix="field-service-review-", dir="/tmp") as directory:
        area = Path(directory)
        (area / "sitecustomize.py").write_text(DIAGNOSTICS)
        home, temporary = area / "home", area / "tmp"
        home.mkdir()
        temporary.mkdir()
        env = {
            "PATH": SYSTEM_PATH, "HOME": str(home), "TMPDIR": str(temporary),
            "GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.bareRepository", "GIT_CONFIG_VALUE_0": "explicit",
            # Some tests launch Python via a symlink outside the venv.
            "PYTHONPATH": os.pathsep.join(map(str, (area, ROOT / "scripts", ROOT / "workflow",
                                                  ROOT / "workflow/code", *site.getsitepackages()))),
        }
        subprocess.run(["/usr/bin/git", "--version"], env=env, check=True, timeout=5)
        subprocess.run(["/usr/bin/git", "--exec-path"], env=env, check=True, timeout=5)
        steps = (
            (85, "-m", "unittest", "discover", "-v", "-s", "scripts/tests", "-p", "test_update.py"),
            (45, "scripts/tests/replay_field_service_160.py"),
            (45, "-m", "unittest", "discover", "-v", "-s", "workflow/tests", "-p", "test_field_service*.py"),
        )
        for index, (seconds, *arguments) in enumerate(steps, start=1):
            trace_dir = area / f"trace-{index}"
            trace_dir.mkdir()
            trace_env = env | {"FIELD_SERVICE_TRACE_DIR": str(trace_dir), "GIT_TRACE": str(trace_dir / "git.trace")}
            if status := run_step([sys.executable, "-Bu", *arguments], trace_env, trace_dir, seconds):
                return status
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
