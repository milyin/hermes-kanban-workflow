"""Serve workflow settings and cards through the isolated Hermes dashboard."""

import json
import logging
import os
from pathlib import Path
import signal
import subprocess

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool


router = APIRouter()
# Bind this copy to the deployment that installed it, independently of request scope.
HOME = Path(__file__).resolve().parents[3]


def run_helper(script, *args, data=None, timeout=15):
    marker = HOME / "kanban-workflow/uninstalled"
    if marker.exists() or marker.is_symlink():
        raise HTTPException(404, "The workflow is uninstalled.")
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": os.environ.get("HOME", str(HOME))}
    if script in {"dashboard_model_catalog.py", "dashboard_settings.py", "dashboard_cards.py"}:
        env.update({key: value for key, value in os.environ.items()
                    if key == "COPILOT_GITHUB_TOKEN" or key.startswith(("OPENAI_", "AZURE_"))})
    if script == "dashboard_graphs.py":
        for key in ("HERMES_KANBAN_MIN_AVAILABLE_MIB", "HERMES_KANBAN_MAX_MEMORY_PSI_AVG10"):
            if key in os.environ:
                env[key] = os.environ[key]
    if script == "dashboard_cron.py" and "HERMES_TIMEZONE" in os.environ:
        env["HERMES_TIMEZONE"] = os.environ["HERMES_TIMEZONE"]
    try:
        with subprocess.Popen(
            [str(HOME / "workflow-venv/bin/python"), "-E", "-s", "-B",
             str(HOME / "kanban-workflow/code" / script), *args],
            cwd=HOME, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        ) as process:
            try:
                output, _ = process.communicate(json.dumps(data).encode(), timeout=timeout)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
                raise
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, script)
        result = json.loads(output)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        logging.getLogger(__name__).warning("Workflow helper %s failed (%s).", script, type(error).__name__)
        raise HTTPException(503, "Workflow data is unavailable.") from None
    if "error" in result:
        raise HTTPException(result["status_code"], result["error"])
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


def require_operator(request):
    from hermes_cli.web_server import _require_token

    _require_token(request)


@router.get("/settings")
def settings(request: Request):
    require_operator(request)
    return run_helper("dashboard_settings.py")


async def read_data(request):
    require_operator(request)
    incoming = bytearray()
    async for chunk in request.stream():
        if len(incoming) + len(chunk) > 400_000:
            raise HTTPException(413, "Settings edit exceeds the size limit.")
        incoming.extend(chunk)
    try:
        return json.loads(incoming)
    except ValueError:
        raise HTTPException(400, "Provide a JSON settings edit.") from None


@router.put("/settings")
async def save_settings(request: Request):
    data = await read_data(request)
    timeout = 120 if isinstance(data, dict) and data.get("setting") == "worker" else 35
    return await run_in_threadpool(run_helper, "dashboard_settings.py", "save", data=data, timeout=timeout)


@router.get("/model-catalog/{agent}")
async def model_catalog(agent: str, request: Request):
    require_operator(request)
    if agent not in ("codex", "copilot"):
        raise HTTPException(400, "Choose Codex or Copilot.")
    return await run_in_threadpool(run_helper, "dashboard_model_catalog.py", agent, timeout=30)


@router.get("/graphs")
def graphs(request: Request, window: str = "24h", card: str = ""):
    require_operator(request)
    return run_helper("dashboard_graphs.py", window, card)


@router.get("/cards")
def cards(request: Request):
    require_operator(request)
    return run_helper("dashboard_cards.py")


@router.put("/cards/{card}")
async def save_card(card: str, data: dict, request: Request):
    require_operator(request)
    return await run_in_threadpool(run_helper, "dashboard_cards.py", "save", card, data=data, timeout=35)


@router.post("/cards/{card}/relaunch")
def relaunch_card(card: str, data: dict, request: Request):
    require_operator(request)
    return run_helper("dashboard_cards.py", "relaunch", card, data=data)


@router.post("/cards/{card}/stop")
def stop_worker(card: str, data: dict, request: Request):
    require_operator(request)
    return run_helper("dashboard_cards.py", "stop", card, data=data)


@router.get("/cron")
def cron(request: Request):
    require_operator(request)
    return run_helper("dashboard_cron.py", timeout=110)


@router.put("/cron")
def save_cron(data: dict, request: Request):
    require_operator(request)
    return run_helper("dashboard_cron.py", "save", data=data, timeout=110)


@router.post("/cron/run")
def run_cron(data: dict, request: Request):
    require_operator(request)
    return run_helper("dashboard_cron.py", "run", data=data, timeout=960)


@router.get("/profiles")
def profiles(request: Request):
    require_operator(request)
    return run_helper("dashboard_history.py", "profiles", timeout=35)


@router.get("/profiles/{history_profile}/turns")
def profile_turns(history_profile: str, request: Request, before: str = ""):
    require_operator(request)
    return run_helper("dashboard_history.py", "turns", history_profile, before, timeout=35)


@router.get("/turns/{turn}/report")
def turn_report(turn: str, request: Request):
    require_operator(request)
    return run_helper("dashboard_history.py", "report", turn)


@router.get("/turns/{turn}/log")
def turn_log(turn: str, request: Request):
    require_operator(request)
    return run_helper("dashboard_history.py", "log", turn)


@router.get("/profiles/{workflow_profile}/controls")
def profile_controls(workflow_profile: str, request: Request):
    require_operator(request)
    return run_helper("dashboard_profiles.py", "controls", workflow_profile, timeout=35)


@router.post("/profiles/{workflow_profile}/run")
async def run_profile(workflow_profile: str, request: Request):
    data = await read_data(request)
    return await run_in_threadpool(run_helper, "dashboard_profiles.py", "run", workflow_profile, data=data, timeout=120)


@router.get("/profiles/{workflow_profile}/field-service")
def field_service(workflow_profile: str, request: Request):
    require_operator(request)
    return run_helper("dashboard_profiles.py", "field", workflow_profile, timeout=45)


@router.get("/profiles/{workflow_profile}/field-service/{direction}")
def preview_field_service(workflow_profile: str, direction: str, request: Request):
    require_operator(request)
    return run_helper("dashboard_profiles.py", "preview", workflow_profile, direction, timeout=200)


@router.post("/profiles/{workflow_profile}/field-service/{direction}")
async def apply_field_service(workflow_profile: str, direction: str, request: Request):
    data = await read_data(request)
    return await run_in_threadpool(run_helper, "dashboard_profiles.py", "apply", workflow_profile, direction,
                                   data=data, timeout=600)
