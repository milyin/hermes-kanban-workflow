"""Read and update the installed deployment's Cron settings."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
import stat
import sys
import tempfile

import yaml
from websockets.exceptions import WebSocketException

from codex_session import WorkflowError
from deployment import UNINSTALLED
from kanban import emit, hermes_home, lock, workprompt_repository
from profile_names import installed_profile_names
from project_policy import read_yaml
from proxy_cron import (CONFIG, ELEMENT_FIELDS, cron_environment, cron_timezone, effective_jobs,
                        execute_element, mapping, validate_config)
from runtime_packages import info, read_file, write_atomic
from workprompts import edit_lock


NAME = re.compile(r"[a-z][a-z0-9_-]*")
SYSTEM = Path(__file__).resolve().parent


class Refusal(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def revision(home, project, jobs):
    # Include effective prompts so a run can't use text changed since confirmation.
    files = [sha256(read_file(path)[0]).hexdigest() if info(path) else None
             for path in (SYSTEM / CONFIG, project / CONFIG)]
    return sha256(json.dumps([str(home), str(project), files, jobs], default=str).encode()).hexdigest()


def describe_jobs(defaults, overrides, effective, installed):
    rows = []
    for name in dict.fromkeys([*defaults, *effective]):
        job = effective.get(name)
        raw = overrides.get(name)
        row = {"name": name, "inherited": name in defaults, "override": raw,
               "removed": job is None, "elements": []}
        rows.append(row)
        if job is None:
            continue
        row.update(schedule=job["schedule"], enabled=job["enabled"])
        inherited = defaults.get(name, {}).get("elements", {})
        elements = (raw or {}).get("elements", {})
        for key in dict.fromkeys([*job["elements"], *inherited, *elements]):
            element = job["elements"].get(key)
            item = {"name": key, "inherited": key in inherited, "removed": element is None,
                    "override": elements.get(key)}
            row["elements"].append(item)
            if element is not None:
                item.update({field: element[field] for field in ("profile", "mode", "enabled", "check_quota")})
                item["installed"] = element["profile"] in installed
                item["prompts"] = [str(path) for path in element["prompts"]]
    return rows


def snapshot(home, project, settings, jobs, zone):
    installed = installed_profile_names(home)
    defaults = effective_jobs(SYSTEM, None)
    return {"revision": revision(home, project, jobs), "timezone": zone, "profiles": installed,
            "system_path": str(SYSTEM / CONFIG), "project_path": str(project / CONFIG),
            "jobs": describe_jobs(defaults, settings.get("jobs", {}), jobs, installed)}


def update(home, project, settings, jobs, zone, request):
    name = request["job"]
    if name not in jobs:
        raise Refusal(404, "This job is no longer available.")
    defaults = effective_jobs(SYSTEM, None)
    overrides = settings.setdefault("jobs", {})
    raw = deepcopy(overrides.get(name) or {})
    operation = request["operation"]
    if operation == "job":
        fields = mapping(request["override"], "job override", {"schedule", "enabled"})
        for key in ("schedule", "enabled"):
            raw.pop(key, None)
        raw.update(fields)
    else:
        key = request["element"]
        inherited = defaults.get(name, {}).get("elements", {})
        current = jobs[name]["elements"]
        if "elements" in raw and not raw["elements"]:
            raw["elements"] = dict.fromkeys(inherited)
        elements = raw.setdefault("elements", {})
        if operation in {"save", "add"}:
            if operation == "add" and (key in current or key in inherited):
                raise Refusal(409, "This element name already exists. Edit or restore it in the job.")
            if operation == "save" and key not in current:
                raise Refusal(404, "This element is no longer available.")
            fields = mapping(request["override"], "element override", ELEMENT_FIELDS)
            if fields:
                elements[key] = fields
            elif key in inherited:
                elements.pop(key, None)
            else:
                raise ValueError("A new element needs a profile and a prompt.")
        elif operation == "remove" and key in current:
            if key in inherited:
                elements[key] = None
            else:
                elements.pop(key, None)
        elif operation == "restore":
            if key in inherited and key not in current:
                elements.pop(key, None)
            elif key in current and not current[key]["enabled"]:
                elements[key] = {**(elements.get(key) or {}), "enabled": True}
            else:
                raise Refusal(409, "There is no removed default or disabled element to restore.")
        else:
            raise Refusal(404, "This element is no longer available.")
        if not elements:
            raw.pop("elements")
    if raw:
        overrides[name] = raw
    else:
        overrides.pop(name, None)
    if not overrides:
        settings.pop("jobs")

    path = project / CONFIG
    before = info(path)
    after = yaml.safe_dump(settings, sort_keys=False).encode()
    with tempfile.TemporaryDirectory(prefix="hermes-cron-edit-") as directory:
        staged = Path(directory) / CONFIG
        staged.write_bytes(after)
        validate_config(SYSTEM, project, staged)
    verify_revision(home, project, effective_jobs(SYSTEM, project), request)
    mode = stat.S_IMODE(before.st_mode) if before else 0o600
    write_atomic(path, after, mode)
    return snapshot(home, project, read_yaml(path), effective_jobs(SYSTEM, project), zone)


def verify_deployment(home, project):
    marker = home / UNINSTALLED
    if marker.exists() or marker.is_symlink() or workprompt_repository() != project:
        raise Refusal(404, "The workflow was uninstalled or its project binding changed.")


def run_once(home, project, request, env):
    if request.get("confirm") is not True:
        raise ValueError("Confirm the selected one-off run before starting it.")
    with lock(home / "kanban-workflow/proxy-cron.lock", blocking=False) as lease:
        if lease is None:
            raise Refusal(409, "Cron is already active. Try again after the current run finishes.")
        with edit_lock(project):
            verify_deployment(home, project)
            jobs = effective_jobs(SYSTEM, project)
            verify_revision(home, project, jobs, request)
            job = jobs.get(request["job"], {})
            element = job.get("elements", {}).get(request["element"])
            if not job.get("enabled") or not element or not element["enabled"]:
                raise Refusal(409, "The selected element is disabled or removed.")
            if element["profile"] not in installed_profile_names(home):
                raise Refusal(409, "The selected element's profile is not installed.")
        try:
            result = execute_element(element, home, env)
        except (WorkflowError, OSError, ValueError, WebSocketException):
            raise Refusal(502, "The selected element failed. Check the deployment gateway for its outcome.") from None
        if result["status"] in {"skipped", "quota"}:
            raise Refusal(409, result["summary"])
        return {"status": "completed"}


def verify_revision(home, project, jobs, request):
    if request.get("revision") != revision(home, project, jobs):
        raise Refusal(409, "Cron settings changed. Reload the page before trying again.")


def main():
    home = hermes_home()
    project = workprompt_repository()
    if project is None:
        raise Refusal(404, "No project workflow is bound to this deployment.")
    verify_deployment(home, project)
    env = cron_environment(home)
    action = sys.argv[1] if len(sys.argv) > 1 else "read"
    if action not in {"read", "save", "run"}:
        raise ValueError("Unknown Cron action.")
    request = None
    if action != "read":
        request = json.load(sys.stdin)
        if not NAME.fullmatch(request["job"]) or (
                (action == "run" or request.get("operation") != "job") and not NAME.fullmatch(request["element"])):
            raise ValueError("Use lowercase Cron names with letters, digits, hyphens or underscores.")
    # Board roles resolve the binding when constructing their context.
    with lock(home / "kanban-workflow/workprompts-root.lock", blocking=False) as binding:
        if binding is None:
            raise Refusal(409, "Cron or a project binding update is already active.")
        verify_deployment(home, project)
        if action == "run":
            return run_once(home, project, request, env)
        _, zone = cron_timezone(env)
        with edit_lock(project):
            settings = read_yaml(project / CONFIG) or {}
            jobs = effective_jobs(SYSTEM, project)
            if action == "read":
                return snapshot(home, project, settings, jobs, zone)
            verify_revision(home, project, jobs, request)
            return update(home, project, settings, jobs, zone, request)


if __name__ == "__main__":
    try:
        emit(main())
    except Refusal as error:
        emit({"error": str(error), "status_code": error.status})
    except (ValueError, KeyError, TypeError) as error:
        emit({"error": str(error), "status_code": 400})
    except (WorkflowError, OSError):
        emit({"error": "Cron settings are unavailable in this deployment.", "status_code": 503})
