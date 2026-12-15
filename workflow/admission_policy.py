"""Host-side adaptive admission for a deployment's native Kanban dispatcher."""

from contextlib import ExitStack, contextmanager
import fcntl
import json
import os
from pathlib import Path
import stat
import time

from kanban import lock, write_file


PRESSURE_METRICS = {"available_mib", "memory_psi_some_avg10"}
QUIET_SECONDS = 600
TRIAL_BACKOFF_SECONDS = 1800
TRIAL_SECONDS = 900
HEADROOM_SECONDS = 300
MAX_SAMPLE_GAP = 600
MAX_REPORT_AGE = 30
HEADER = "# Hermes Workflow admission v1 "


class AdmissionPolicy:
    """Keep the decision and its Hermes config overlay in one atomic file."""

    def __init__(self, directory, *, clock=time.time):
        self.directory = Path(directory)
        self.clock = clock
        self.config = self.directory / "config.yaml"

    @classmethod
    def configured(cls, home):
        directory = home / "kanban-workflow" / "admission"
        if (os.environ.get("HERMES_MANAGED_DIR") != str(directory)
                or os.environ.get("HERMES_CONFIG_BACKEND", "file") not in ("", "file")):
            return None
        return cls(directory)

    @staticmethod
    def _render(state):
        overlay = {"kanban": {"max_in_progress": 1}} if state["phase"] == "reduced" else {}
        return HEADER + json.dumps(state, sort_keys=True) + "\n" + json.dumps(overlay) + "\n"

    def _read(self):
        try:
            if not stat.S_ISREG(self.config.lstat().st_mode):
                raise ValueError("Expected a regular Workflow admission config")
            contents = self.config.read_text()
        except FileNotFoundError:
            return {"phase": "normal", "reason": "configured_ceiling"}
        first = contents.split("\n", 1)[0]
        if first.startswith(HEADER):
            state = json.loads(first[len(HEADER):])
            if (isinstance(state, dict) and state.get("phase") in ("normal", "reduced", "trial")
                    and self._render(state) == contents):
                return state
        raise ValueError("Workflow admission will only update its own config")

    @contextmanager
    def _locked(self):
        self.directory.mkdir(mode=0o700, exist_ok=True)
        info = self.directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700 or self.directory.resolve() != self.directory):
            raise ValueError("The Workflow admission directory must be private and owned by the launcher")
        with lock(self.directory / "policy.lock"):
            yield

    def _update(self, decide):
        with self._locked():
            state = self._read()
            updated = decide(state, self.clock())
            if updated != state:
                # Hermes sees either the whole previous decision or the whole new one.
                write_file(self.config, self._render(updated))
            return self._decision(updated)

    @staticmethod
    def _decision(state):
        return {**state, "temporary_limit": 1 if state["phase"] == "reduced" else None}

    def status(self):
        return self._update(lambda state, now: state)

    def pressure(self, metric, *, observed_at=None):
        """Report a refused memory sample. Replays use the original observation time."""
        def decide(state, now):
            observed = now if observed_at is None else observed_at
            if (metric not in PRESSURE_METRICS or not now - MAX_REPORT_AGE <= observed <= now
                    or observed <= state.get("pressure_at", -1)):
                return state
            if state["phase"] == "reduced":
                quiet = state["quiet_seconds"]
            elif state["phase"] == "trial" and observed <= state["trial_started"]:
                # The refusal was sampled before the recovery tick restored the slot.
                quiet = state["quiet_seconds"]
            else:
                trial = state["phase"] == "trial" and observed <= state["trial_until"]
                quiet = TRIAL_BACKOFF_SECONDS if trial else QUIET_SECONDS
            return {"phase": "reduced", "reason": metric, "pressure_at": observed,
                    "quiet_seconds": quiet, "quiet_until": observed + quiet}

        return self._update(decide)

    def tick(self, headroom):
        """Sample headroom under the policy lock, even when no worker finishes."""
        def decide(state, now):
            if state["phase"] == "trial" and now >= state["trial_until"]:
                return {"phase": "normal", "reason": "trial_elapsed", "pressure_at": state["pressure_at"]}
            if state["phase"] != "reduced":
                return state
            updated = {key: value for key, value in state.items() if key not in {"healthy_since", "healthy_at"}}
            if headroom():
                since = state.get("healthy_since", now) if now - state.get("healthy_at", now) <= MAX_SAMPLE_GAP else now
                if now >= state["quiet_until"] and state.get("solo_succeeded") and now - since >= HEADROOM_SECONDS:
                    return {"phase": "trial", "reason": "solo_success_and_headroom",
                            "pressure_at": state["pressure_at"], "quiet_seconds": state["quiet_seconds"],
                            "trial_started": now, "trial_until": now + TRIAL_SECONDS}
                updated.update(healthy_since=since, healthy_at=now)
            return updated

        return self._update(decide)

    @contextmanager
    def named_run(self):
        """Track overlap and return a solo completion callback, or None when full."""
        with ExitStack() as lease:
            with self._locked():
                state = self._read()
                solo = state["phase"] == "reduced"
                slot = lease.enter_context((self.directory / "workers.lock").open("a"))
                try:
                    fcntl.flock(slot, (fcntl.LOCK_EX if solo else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                except BlockingIOError:
                    full = True
                else:
                    full = False

            def succeeded():
                if solo:
                    self._update(lambda current, now: {**current, "solo_succeeded": True}
                                 if current["phase"] == "reduced" and current["pressure_at"] == state["pressure_at"]
                                 else current)

            yield None if full else succeeded
