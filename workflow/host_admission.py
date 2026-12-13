"""Coordinate provider startup and sample Linux host memory at admission."""

from contextlib import ExitStack, contextmanager
import math
import os
from pathlib import Path
import re
import stat
import time

from codex_session import WorkflowError
from kanban import load, lock, save


PRESSURE_STATUS = "host_resource_pressure"
SETTLE_SECONDS = 5
MAX_STARTUP_WAIT = 15


class HostResourcePressure(Exception):
    def __init__(self, threshold, measurements):
        super().__init__(threshold)
        self.result = {"status": PRESSURE_STATUS, "links": None, "retryable": True,
                       "failed_threshold": threshold, "measurements": measurements}


def proc_metric(path, pattern):
    try:
        match = re.search(pattern, Path(path).read_text(encoding="ascii"), re.MULTILINE)
    except (OSError, UnicodeError):
        return None
    return match[1] if match else None


def memory_metrics():
    available = proc_metric("/proc/meminfo", r"^MemAvailable:[ \t]+([0-9]{1,15})[ \t]+kB$")
    pressure = proc_metric("/proc/pressure/memory", r"^some[ \t]+avg10=([0-9]{1,3}(?:\.[0-9]+)?)(?=[ \t]|$)")
    psi = float(pressure) if pressure is not None else None
    return (int(available) / 1024 if available is not None else None,
            psi if psi is not None and psi <= 100 else None)


def threshold(name, default, *, maximum=math.inf):
    try:
        value = float(os.environ.get(name, default))
        if math.isfinite(value) and 0 <= value <= maximum:
            return value
    except ValueError:
        pass
    raise WorkflowError(f"Invalid managed worker threshold: {name}")


def startup_lock_path():
    root = Path("/tmp") / f"hermes-kanban-startup-{os.geteuid()}"
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise WorkflowError("The managed worker startup directory must be private and owned by the launcher")
    return root / "startup.lock"


@contextmanager
def admit_startup(*, wait_until=None):
    """Optionally wait for admission within the caller's existing turn budget."""
    if wait_until is not None:
        wait_until = min(wait_until, time.monotonic() + MAX_STARTUP_WAIT)
    with ExitStack() as stack:
        while True:
            try:
                release = stack.enter_context(_startup_attempt())
                break
            except HostResourcePressure:
                if wait_until is None:
                    raise
                remaining = wait_until - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(1, remaining))
        yield release


@contextmanager
def _startup_attempt():
    """Hold the host lock until startup is acknowledged, then allow time for memory to settle."""
    with ExitStack() as stack:
        path = startup_lock_path()
        lease = stack.enter_context(lock(path, blocking=False))
        if lease is None:
            raise HostResourcePressure({"metric": "concurrent_startups", "maximum": 1}, {"startup_in_progress": True})
        stamp = path.with_suffix(".json")
        previous = load(stamp)
        elapsed = time.monotonic() - previous if previous is not None else math.inf
        if 0 <= elapsed < SETTLE_SECONDS:
            raise HostResourcePressure({"metric": "seconds_since_startup", "minimum": SETTLE_SECONDS},
                                       {"seconds_since_startup": round(elapsed, 2)})
        minimum = threshold("HERMES_KANBAN_MIN_AVAILABLE_MIB", 1024)
        maximum = threshold("HERMES_KANBAN_MAX_MEMORY_PSI_AVG10", 20, maximum=100)
        available, psi = memory_metrics()
        measurements = {"available_mib": None if available is None else round(available, 2), "memory_psi_some_avg10": psi}
        if available is not None and available < minimum:
            raise HostResourcePressure({"metric": "available_mib", "minimum": minimum}, measurements)
        if psi is not None and psi > maximum:
            raise HostResourcePressure({"metric": "memory_psi_some_avg10", "maximum": maximum}, measurements)

        def record_startup():
            save(stamp, time.monotonic())

        record_startup()
        stack.callback(record_startup)
        yield stack.close
