"""Run due project jobs from the system and project cron configuration."""
# Copyright (c) 2026

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from zoneinfo import ZoneInfo

from croniter import croniter
from dateutil.tz import tzlocal
from websockets.exceptions import WebSocketException

from codex_runner import codex_env
from codex_session import WorkflowError, app_server
from host_admission import recovery_tick
from profile_names import profile_name
from deployment import UNINSTALLED, environment
from project_policy import read_yaml
from roles import (WORKFLOW_TOOLSETS, command, fresh_role_chat, hermes_home, installation_root, load, lock,
                   private_role_directory, save, schedule_lock, scheduled_run, workprompt_repository)


CONFIG = "cron.yaml"
POLL_SECONDS = 300
JOB_FIELDS = {"schedule", "enabled", "elements"}
PROMPT_FIELDS = ("prompts", "integration_prompts", "append_prompts")
ELEMENT_FIELDS = {"profile", "mode", "enabled", "check_quota", *PROMPT_FIELDS}
BOARD_TOOLSET = "kanban"


def mapping(value, where, fields=None):
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError(f"{where} must be a mapping with string keys")
    if fields is not None and value.keys() - fields:
        raise ValueError(f"Unexpected fields in {where}: {', '.join(sorted(value.keys() - fields))}")
    return value


def prompt_paths(root, value, where):
    if not isinstance(value, list) or any(not isinstance(name, str) or not name.strip() for name in value):
        raise ValueError(f"{where} must be a list of relative prompt filenames")
    paths = []
    for name in value:
        path = Path(name)
        candidate = root / path
        if (path.is_absolute() or {"..", ".git"}.intersection(path.parts)
                or not candidate.resolve().is_relative_to(root) or candidate.is_symlink() or not candidate.is_file()):
            raise ValueError(f"{where} must refer to a regular prompt file inside {root}: {name}")
        paths.append(candidate)
    return paths


def boolean(value, where):
    if type(value) is not bool:
        raise ValueError(f"{where} must be true or false")
    return value


def mode_toolsets(tools, where):
    if not isinstance(tools, list):
        raise ValueError(f"{where} must be a list of tools")
    toolsets = []
    for tool in tools:
        if isinstance(tool, str) and tool in WORKFLOW_TOOLSETS:
            toolsets.append(WORKFLOW_TOOLSETS[tool])
        elif isinstance(tool, str) and re.fullmatch(r"toolset:[a-zA-Z0-9_][a-zA-Z0-9_.-]*", tool):
            toolsets.append(tool.removeprefix("toolset:"))
        else:
            raise ValueError(f"{where} has an unknown tool {tool!r}. Use a workflow tool or toolset:NAME")
    return ",".join(dict.fromkeys(toolsets))


def effective_jobs(system, project, *, project_config=None, read_prompt_text=True):
    check_quota = False
    modes = {}
    jobs = {}
    for root, staged in ((system, None), (project, project_config)):
        if root is None:
            continue
        data = read_yaml(staged if staged is not None else root / CONFIG)
        if data is None:
            if root == system:
                raise ValueError(f"Missing system schedule: {root / CONFIG}")
            continue
        mapping(data, str(root / CONFIG), {"jobs", "modes", "check_quota", "quota_limit_id", "quota_policy"})
        if "check_quota" in data:
            check_quota = boolean(data["check_quota"], f"{root / CONFIG}.check_quota")
        if "modes" in data:
            mode_overrides = mapping(data["modes"], f"{root / CONFIG}.modes")
            if not mode_overrides:
                modes.clear()
            for name, tools in mode_overrides.items():
                if not re.fullmatch(r"[a-z][a-z0-9_-]*", name):
                    raise ValueError(f"Invalid cron mode name: {name}")
                if tools is None or tools == {}:
                    modes.pop(name, None)
                else:
                    modes[name] = mode_toolsets(tools, f"{root / CONFIG}.modes.{name}")
        if "jobs" not in data:
            continue
        job_overrides = mapping(data["jobs"], f"{root / CONFIG}.jobs")
        if not job_overrides:
            jobs.clear()
        for job_name, raw_job in job_overrides.items():
            if not re.fullmatch(r"[a-z][a-z0-9_-]*", job_name):
                raise ValueError(f"Invalid cron job name: {job_name}")
            if raw_job is None or raw_job == {}:
                jobs.pop(job_name, None)
                continue
            job = jobs.setdefault(job_name, {"enabled": True, "elements": {}})
            location = f"{root / CONFIG}: {job_name}"
            overrides = mapping(raw_job, location, JOB_FIELDS)
            job.update({key: overrides[key] for key in ("schedule", "enabled") if key in overrides})
            if "elements" not in overrides:
                continue
            elements = mapping(overrides["elements"], f"{location}.elements")
            if not elements:
                job["elements"].clear()
            for name, raw_element in elements.items():
                where = f"{location}.{name}"
                if raw_element is None or raw_element == {}:
                    job["elements"].pop(name, None)
                    continue
                change = mapping(raw_element, where, ELEMENT_FIELDS)
                element = job["elements"].setdefault(name, {
                    "mode": None, "enabled": True,
                })
                element.update({key: value for key, value in change.items() if key not in PROMPT_FIELDS})
                if "prompts" in change:
                    # A full replacement also drops previously inherited integrations and additions.
                    for field in PROMPT_FIELDS:
                        element.pop(field, None)
                for field in ("prompts", "integration_prompts"):
                    if field in change:
                        element[field] = prompt_paths(root, change[field], f"{where}.{field}")
                if "append_prompts" in change:
                    element.setdefault("append_prompts", []).extend(
                        prompt_paths(root, change["append_prompts"], f"{where}.append_prompts"))

    for name, job in jobs.items():
        expression = job.get("schedule")
        if not isinstance(expression, str) or len(expression.split()) != 5 or not croniter.is_valid(expression):
            raise ValueError(f"{name}.schedule must be a five-field cron expression")
        boolean(job["enabled"], f"{name}.enabled")
        for key, element in job["elements"].items():
            paths = []
            for field in PROMPT_FIELDS:
                paths.extend(element.pop(field, []))
            element["prompts"] = paths
            where = f"{name}.{key}"
            if not re.fullmatch(r"[a-z][a-z0-9_-]*", key):
                raise ValueError(f"Invalid cron element name: {where}")
            try:
                element["profile"] = profile_name(element.get("profile"))
            except ValueError as error:
                raise ValueError(f"{where}.profile: {error}") from error
            mode = element["mode"]
            if mode is not None and not isinstance(mode, str):
                raise ValueError(f"{where}.mode must be a name or null")
            element["check_quota"] = boolean(element.get("check_quota", check_quota), f"{where}.check_quota")
            if boolean(element["enabled"], f"{where}.enabled") and job["enabled"]:
                if mode is not None and mode not in modes:
                    raise ValueError(f"{where}.mode refers to an undefined mode: {mode}")
                element["toolsets"] = modes.get(mode)
                if read_prompt_text:
                    element["prompt"] = "\n\n".join(path.read_text(encoding="utf-8").strip() for path in element["prompts"])
                if not paths or (read_prompt_text and not element["prompt"].strip()):
                    raise ValueError(f"{where} must have a nonempty prompt")
    return jobs


def quota_timestamp(value):
    seconds = math.ceil(value)
    try:
        utc = datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError) as error:
        raise WorkflowError("Codex returned an invalid quota timestamp") from error
    return seconds, utc.replace("+00:00", "Z")


def quota_windows(result, limit_id, checked_at, quota_policy="paced"):
    buckets = result.get("rateLimitsByLimitId") or {}
    limits = buckets.get(limit_id)
    if not limits:
        fallback = result.get("rateLimits")
        if fallback and fallback.get("limitId", "codex") in (limit_id, None) and (
            fallback.get("limitId") is not None or limit_id == "codex"
        ):
            limits = fallback
    if not isinstance(limits, dict):
        raise WorkflowError(f"Codex quota bucket {limit_id!r} is unavailable")
    windows = []
    for name in ("primary", "secondary"):
        window = limits.get(name)
        if window is None:
            continue
        if not isinstance(window, dict):
            raise WorkflowError(f"Invalid Codex quota window {name}")
        used, duration, reset = (window.get(key) for key in ("usedPercent", "windowDurationMins", "resetsAt"))
        if any(type(value) not in (int, float) or not math.isfinite(value) for value in (used, duration, reset)):
            raise WorkflowError(f"Codex quota window {name} has incomplete measurements")
        seconds = duration * 60
        if not (0 <= used <= 100 and 0 < seconds < math.inf and checked_at < reset <= checked_at + seconds + 2):
            raise WorkflowError(f"Codex quota window {name} is stale or invalid")
        elapsed = max(0, 100 * (1 - (reset - checked_at) / seconds))
        catch_up = reset - seconds * ((100 - used) / 100)
        resets_at, resets_at_utc = quota_timestamp(reset)
        catches_up_at, catches_up_at_utc = quota_timestamp(catch_up)
        windows.append({"window": name, "used_percent": used, "elapsed_percent": round(elapsed, 2),
                        "resets_at": resets_at, "resets_at_utc": resets_at_utc,
                        "catches_up_at": catches_up_at, "catches_up_at_utc": catches_up_at_utc, "admitted": (
                            used < 100 and (quota_policy == "exhaustion" or used == 0 or checked_at >= catch_up)
                        )})
    if not windows:
        raise WorkflowError("Codex returned no applicable quota windows")
    latest = max(windows, key=lambda window: window["catches_up_at"])
    return {"admitted": all(window["admitted"] for window in windows),
            "catches_up_at": latest["catches_up_at"], "catches_up_at_utc": latest["catches_up_at_utc"], "windows": windows}


def format_quota(quota):
    def timestamp(seconds):
        return f"{datetime.fromtimestamp(seconds, timezone.utc):%Y-%m-%d %H:%M:%S UTC}"

    status = "allows a run" if quota["admitted"] else "would pause a run"
    lines = [
        f"Codex quota policy {status}",
        f"Latest catch-up time  {timestamp(quota['catches_up_at'])}",
    ]
    for window in quota["windows"]:
        used = window["used_percent"]
        elapsed = window["elapsed_percent"]
        lines.extend((
            "",
            f"{window['window'].capitalize()} window",
            f"  {used:g}% used, {100 - used:g}% remaining, {elapsed:g}% elapsed",
            f"  Resets at      {timestamp(window['resets_at'])}",
            f"  Catches up at  {timestamp(window['catches_up_at'])}",
        ))
    return "\n".join(lines)


def quota_settings(system, project, *, project_config=None):
    limit, policy = "codex", "exhaustion"
    for root, staged in ((system, None), (project, project_config)):
        if root is None:
            continue
        data = read_yaml(staged if staged is not None else root / CONFIG) or {}
        limit = data.get("quota_limit_id", limit)
        policy = data.get("quota_policy", policy)
        if not isinstance(limit, str) or not limit.strip():
            raise ValueError(f"{root / CONFIG} quota_limit_id must be a nonempty string")
        if policy not in ("exhaustion", "paced"):
            raise ValueError(f"{root / CONFIG} quota_policy must be exhaustion or paced")
    return limit, policy


def read_quota():
    with tempfile.TemporaryDirectory(prefix="hermes-quota-") as directory:
        path = Path(directory)
        with (path / "lease").open("a") as lease:
            with app_server(installation_root(), codex_env(), path / "probe.log", lease_fd=lease.fileno()) as (client, _):
                result = client.request("account/rateLimits/read", {}, timeout=20)
    limit, policy = quota_settings(Path(__file__).resolve().parent, workprompt_repository())
    return quota_windows(result, limit, time.time(), policy)


def validate_config(system, project, staged):
    jobs = effective_jobs(system, project, project_config=staged)
    quota_settings(system, project, project_config=staged)
    return jobs


def cron_environment(home):
    env = {**environment(home.parent, home=home), "HERMES_ENABLE_PROJECT_PLUGINS": "0"}
    for name in ("HERMES_PROFILE", "HERMES_PROFILE_NAME"):
        env.pop(name, None)
    return env


def cron_timezone(env):
    name = env.get("HERMES_TIMEZONE") or json.loads(
        command(["hermes", "-p", "default", "config", "get", "timezone", "--json"], env=env))
    return (ZoneInfo(name), name) if name else (tzlocal(), "System local time")


def execute_element(element, home, env, *, scheduled=False):
    profile, prompt, toolsets = (element[key] for key in ("profile", "prompt", "toolsets"))
    if element["check_quota"] and not read_quota()["admitted"]:
        return {"status": "quota", "summary": "Codex quota paused this run."}
    if toolsets is None or BOARD_TOOLSET in toolsets.split(","):
        return scheduled_run(profile, prompt, toolsets=toolsets, scheduled=scheduled)
    with schedule_lock(home, profile) as lease:
        if lease is None:
            return {"status": "skipped", "summary": f"Skipped because a {profile} run is already active."}
        with private_role_directory(home) as folder:
            summary = fresh_role_chat(profile, Path(folder), prompt, env, toolsets=toolsets, timeout=300,
                                      scheduled_home=home if scheduled else None)
    return {"status": "reconciled", "summary": summary}


def run_element(element, home, env):
    return execute_element(element, home, env, scheduled=True)["summary"]


def profiles_busy(home, elements):
    for profile in {item["profile"] for item in elements if item["enabled"]}:
        with schedule_lock(home, profile) as lease:
            if lease is None:
                return True
    return False


def run_due(jobs, state_path, now, zone, run, *, defer=None):
    state = load(state_path, {})
    if not isinstance(state, dict) or any(
        type(slots) is not int and (
            not isinstance(slots, list) or not slots or any(type(slot) is not int for slot in slots)
            or slots != sorted(set(slots))
        ) for slots in state.values()
    ):
        raise ValueError(f"Invalid cron state at {state_path}")
    failed = False
    boundary = datetime.fromtimestamp(int(now) + 1, zone)
    for name, job in jobs.items():
        if not job["enabled"] or not any(item["enabled"] for item in job["elements"].values()):
            continue
        slot = int(croniter(job["schedule"], boundary).get_prev(float))
        previous = state.get(name)
        pending = list(previous) if isinstance(previous, list) else []
        latest = pending[-1] if pending else previous
        if previous is None and now - slot >= POLL_SECONDS:
            state[name] = slot
            save(state_path, state)
            continue
        if latest is None or slot > latest:
            pending.append(slot)
        if not pending or pending[0] > now:
            continue
        if defer is not None and defer(job["elements"].values()):
            if pending != previous:
                state[name] = pending
                save(state_path, state)
            continue
        # Keep each admitted but deferred occurrence until its launch is checkpointed.
        # The integer format still records a job with no pending occurrences.
        while pending and pending[0] <= now:
            occurrence = pending.pop(0)
            state[name] = pending or occurrence
            save(state_path, state)
            for key, element in job["elements"].items():
                if element["enabled"]:
                    label = f"{name}/{key} ({element['profile']})"
                    try:
                        print(f"{label}\n{run(element).strip()}", flush=True)
                    except (WorkflowError, OSError, ValueError, WebSocketException) as error:
                        print(f"{label} failed: {error}", flush=True)
                        failed = True
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    diagnostics = parser.add_mutually_exclusive_group()
    diagnostics.add_argument("--check", action="store_true", help="show effective schedules without running jobs")
    diagnostics.add_argument("--quota", action="store_true", help="show Codex quota and catch-up times as JSON")
    diagnostics.add_argument("--quota-text", action="store_true", help="show Codex quota in a readable report")
    args = parser.parse_args()
    try:
        home = hermes_home()
        marker = home / UNINSTALLED
        if marker.exists() or marker.is_symlink():
            if args.check or args.quota or args.quota_text:
                parser.exit(1, "Workflow is uninstalled. Run ./install.sh init from the retained checkout.\n")
            return 0
        if args.quota or args.quota_text:
            quota = read_quota()
            print(format_quota(quota) if args.quota_text else json.dumps(quota))
            return 0
        root = installation_root()
        project = workprompt_repository()
        if project is None:
            raise ValueError("Bind a project workflow checkout before running the proxy cron")
        code = Path(__file__).resolve().parent
        if args.check:
            for name, job in effective_jobs(code, project).items():
                elements = ", ".join(f"{key}={item['profile']}" for key, item in job["elements"].items() if item["enabled"])
                if job["enabled"]:
                    print(f"{name}: {job['schedule']} | {elements or 'no enabled elements'}")
                else:
                    print(f"{name}: disabled")
            return 0
        env = cron_environment(home)
        runtime = home / "kanban-workflow"
        # A long project job can hold the proxy lock across later cron wakes.
        failure = False
        try:
            recovery_tick(home)
        except (OSError, ValueError, WorkflowError) as error:
            print(f"Workflow admission tick failed: {error}", flush=True)
            failure = True
        with lock(runtime / "proxy-cron.lock", blocking=False) as lease:
            if lease is None:
                return int(failure)
            try:
                result = subprocess.run([sys.executable, "-B", str(code / "field_service.py")],
                                        cwd=root, env=env)
                failure |= result.returncode != 0
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                print(f"Workflow maintenance failed: {error}", flush=True)
                failure = True
            jobs = effective_jobs(code, project)
            zone, _ = cron_timezone(env)
            return run_due(jobs, runtime / "proxy-cron-state.json", time.time(), zone,
                           lambda element: run_element(element, home, env),
                           defer=lambda elements: profiles_busy(home, elements)) or int(failure)
    except (OSError, KeyError, ValueError, WorkflowError, WebSocketException) as error:
        context = "Codex quota" if args.quota_text else "Kanban cron"
        parser.exit(1, f"{context}: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
