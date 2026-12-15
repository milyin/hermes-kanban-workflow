"""Keep a project server and its detached descendants tied to its installation."""

import ctypes
from contextlib import ExitStack
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import time

from deployment import UNINSTALLED


POLL_SECONDS = 0.5
MISSING_SECONDS = 5
STOP_SECONDS = 3
DELETED = 77
BINDING = Path("kanban-workflow/workprompts-root")


def identity(path, kind):
    try:
        details = path.lstat()
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return None
    return (details.st_dev, details.st_ino) if kind(details.st_mode) else None


def namespace_pids(path):
    for line in path.read_text().splitlines():
        if line.startswith("NSpid:"):
            return [int(pid) for pid in line.split()[1:]]
    raise RuntimeError(f"No PID namespace information in {path}")


def stop_children(child, namespace_depth, *, immediate=False):
    # This process is the subreaper. Even a daemon that double-forks and calls
    # setsid() must eventually be reparented here. Kill the direct children
    # repeatedly as their descendants are adopted.
    deadline = time.monotonic() + (0 if immediate else STOP_SECONDS)
    notified = set()
    while True:
        child.poll()
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return
        sig = signal.SIGTERM if time.monotonic() < deadline else signal.SIGKILL
        for entry in Path("/proc/thread-self/children").read_text().split():
            try:
                pids = namespace_pids(Path("/proc") / entry / "status")
                pid = pids[namespace_depth]
                # Only this thread reaps. The PID cannot be reused until we
                # reap it after proving that it refers to one of our children.
                os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                if sig == signal.SIGKILL or pid not in notified:
                    os.kill(pid, sig)
                    notified.add(pid)
            except (ChildProcessError, FileNotFoundError, IndexError, ProcessLookupError):
                continue
        time.sleep(0.05)


def supervise(root, home, command, env, *, registration=None):
    """Run a server until it exits or its original deployment disappears."""
    # Holding both directory descriptors prevents inode reuse if a fresh
    # installation appears at the same path before the next poll.
    with ExitStack() as stack:
        roots = []
        for path in (root, home):
            try:
                fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except (FileNotFoundError, NotADirectoryError):
                return DELETED
            stack.callback(os.close, fd)
            details = os.fstat(fd)
            roots.append((details.st_dev, details.st_ino))

        def directories_match():
            return roots == [identity(root, stat.S_ISDIR), identity(home, stat.S_ISDIR)]

        def installed():
            return (directories_match() and identity(home / BINDING, stat.S_ISREG) is not None
                    and not os.path.lexists(home / UNINSTALLED)
                    and (registration is None or identity(registration, stat.S_ISREG) is not None))

        return supervise_child(root, command, env, installed, directories_match)


def supervise_child(root, command, env, installed, directories_match):
    if not installed():
        return DELETED
    if sys.platform != "linux":
        raise RuntimeError("Project server supervision requires Linux.")
    pids = namespace_pids(Path("/proc/thread-self/status"))
    if pids[-1] != os.getpid():
        raise RuntimeError("The project supervisor cannot verify its PID namespace.")
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), "Cannot supervise project server descendants")

    stopping = False

    def request_stop(_sig, _frame):
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, request_stop)
    # Native Hermes would otherwise move cron jobs and detached workers to
    # restart-safe scopes outside the installation's lifetime.
    env = dict(env)
    env.pop("INVOCATION_ID", None)
    env["HERMES_GATEWAY_NO_SUPERVISE"] = "1"
    try:
        child = subprocess.Popen(command, env=env, cwd=root, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        if not installed():
            return DELETED
        raise
    missing_since = None
    try:
        while not stopping:
            if installed():
                missing_since = None
                code = child.poll()
                if code is not None:
                    return code if code >= 0 else 128 - code
            else:
                missing_since = missing_since or time.monotonic()
                if time.monotonic() - missing_since >= MISSING_SECONDS:
                    print(f"Project installation disappeared: {root}", file=sys.stderr, flush=True)
                    return DELETED
            time.sleep(POLL_SECONDS)
        return 0
    finally:
        # A normal Hermes shutdown writes lifecycle state and can recreate its
        # home after deletion. Save state only while the original home exists.
        stop_children(child, len(pids) - 1, immediate=not directories_match())
