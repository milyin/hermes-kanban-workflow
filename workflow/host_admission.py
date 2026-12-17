"""Coordinate provider startup and sample Linux host memory at admission."""

import argparse
from contextlib import ExitStack, contextmanager
import math
import os
from pathlib import Path
import re
import stat
import sys
import time

from admission_policy import AdmissionPolicy
from codex_session import WorkflowError
from kanban import emit, hermes_home, load, lock, save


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


def memory_thresholds():
    return (threshold("HERMES_KANBAN_MIN_AVAILABLE_MIB", 1024),
            threshold("HERMES_KANBAN_MAX_MEMORY_PSI_AVG10", 20, maximum=100))


def recovery_tick(home):
    policy = AdmissionPolicy.configured(home)
    if policy is None:
        return {"phase": "disabled", "temporary_limit": None}

    def headroom():
        minimum, maximum = memory_thresholds()
        available, psi = memory_metrics()
        return (available is not None and available >= minimum + 256
                and psi is not None and psi <= maximum / 2)

    return policy.tick(headroom)


@contextmanager
def managed_run(home):
    """Track named turns through completion so a recovery run is demonstrably solo."""
    policy = AdmissionPolicy.configured(home)
    with ExitStack() as lease:
        succeeded = None
        if policy is not None:
            try:
                succeeded = lease.enter_context(policy.named_run())
            except (OSError, ValueError) as error:
                print(f"Workflow admission could not acquire the run lease: {error}", file=sys.stderr)
                raise HostResourcePressure({"metric": "adaptive_concurrency_lease", "required": True},
                                           {"lease_available": False}) from error
            if succeeded is None:
                raise HostResourcePressure({"metric": "adaptive_concurrency", "maximum": 1},
                                           {"managed_worker_in_progress": True})

        def finish():
            if succeeded is not None:
                try:
                    succeeded()
                except (OSError, ValueError) as error:
                    print(f"Workflow admission could not record solo completion: {error}", file=sys.stderr)

        yield finish


def startup_lock_path():
    root = Path("/tmp") / f"hermes-kanban-startup-{os.geteuid()}"
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise WorkflowError("The managed worker startup directory must be private and owned by the launcher")
    return root / "startup.lock"


@contextmanager
def admit_startup(*, wait_until=None, force=False):
    """Optionally wait for admission within the caller's existing turn budget."""
    if wait_until is not None:
        wait_until = min(wait_until, time.monotonic() + MAX_STARTUP_WAIT)
    with ExitStack() as stack:
        while True:
            try:
                release = stack.enter_context(_startup_attempt(force=force))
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
def _startup_attempt(*, force):
    """Hold the host lock until startup is acknowledged, then allow time for memory to settle."""
    with ExitStack() as stack:
        path = startup_lock_path()
        lease = stack.enter_context(lock(path, blocking=False))
        if lease is None:
            raise HostResourcePressure({"metric": "concurrent_startups", "maximum": 1}, {"startup_in_progress": True})
        stamp = path.with_suffix(".json")
        if not force:
            check_startup_pressure(stamp)

        def record_startup():
            save(stamp, time.monotonic())

        record_startup()
        stack.callback(record_startup)
        yield stack.close


def check_startup_pressure(stamp):
    previous = load(stamp)
    elapsed = time.monotonic() - previous if previous is not None else math.inf
    if 0 <= elapsed < SETTLE_SECONDS:
        raise HostResourcePressure({"metric": "seconds_since_startup", "minimum": SETTLE_SECONDS},
                                   {"seconds_since_startup": round(elapsed, 2)})
    minimum, maximum = memory_thresholds()
    policy = AdmissionPolicy.configured(hermes_home())
    observed_at = policy.clock() if policy else None
    available, psi = memory_metrics()
    measurements = {"available_mib": None if available is None else round(available, 2), "memory_psi_some_avg10": psi}
    failed = None
    if available is not None and available < minimum:
        failed = {"metric": "available_mib", "minimum": minimum}
    elif psi is not None and psi > maximum:
        failed = {"metric": "memory_psi_some_avg10", "maximum": maximum}
    if failed:
        if policy:
            try:
                policy.pressure(failed["metric"], observed_at=observed_at)
            except (OSError, ValueError) as error:
                print(f"Workflow admission could not record memory pressure: {error}", file=sys.stderr)
        raise HostResourcePressure(failed, measurements)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "tick"))
    args = parser.parse_args()
    home = hermes_home()
    try:
        policy = AdmissionPolicy.configured(home)
        emit(policy.status() if args.action == "status" and policy is not None else recovery_tick(home))
    except (OSError, ValueError, WorkflowError) as error:
        parser.exit(1, f"Workflow admission: {error}\n")


if __name__ == "__main__":
    main()
