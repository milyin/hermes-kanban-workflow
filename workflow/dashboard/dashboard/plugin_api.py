"""Serve workflow settings and cards through the isolated Hermes dashboard."""

import json
import os
from pathlib import Path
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
    try:
        env = {"PATH": os.environ.get("PATH", os.defpath)}
        if script == "dashboard_cron.py" and "HERMES_TIMEZONE" in os.environ:
            env["HERMES_TIMEZONE"] = os.environ["HERMES_TIMEZONE"]
        process = subprocess.run(
            [str(HOME / "workflow-venv/bin/python"), "-E", "-s", "-B",
             str(HOME / "kanban-workflow/code" / script), *args],
            cwd=HOME, env=env,
            input=json.dumps(data).encode(), capture_output=True, check=True, timeout=timeout,
        )
        result = json.loads(process.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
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


@router.put("/settings")
async def save_settings(request: Request):
    require_operator(request)
    incoming = bytearray()
    async for chunk in request.stream():
        if len(incoming) + len(chunk) > 400_000:
            raise HTTPException(413, "Settings edit exceeds the size limit.")
        incoming.extend(chunk)
    try:
        data = json.loads(incoming)
    except ValueError:
        raise HTTPException(400, "Provide a JSON settings edit.") from None
    return await run_in_threadpool(run_helper, "dashboard_settings.py", "save", data=data)


@router.get("/cards")
def cards(request: Request):
    require_operator(request)
    return run_helper("dashboard_cards.py")


@router.put("/cards/{card}")
def save_card(card: str, data: dict, request: Request):
    require_operator(request)
    return run_helper("dashboard_cards.py", "save", card, data=data)


@router.post("/cards/{card}/relaunch")
def relaunch_card(card: str, data: dict, request: Request):
    require_operator(request)
    return run_helper("dashboard_cards.py", "relaunch", card, data=data)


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
    return run_helper("dashboard_history.py", "profiles")


@router.get("/profiles/{history_profile}/turns")
def profile_turns(history_profile: str, request: Request, before: str = ""):
    require_operator(request)
    return run_helper("dashboard_history.py", "turns", history_profile, before)


@router.get("/turns/{turn}/report")
def turn_report(turn: str, request: Request):
    require_operator(request)
    return run_helper("dashboard_history.py", "report", turn)


@router.get("/turns/{turn}/log")
def turn_log(turn: str, request: Request):
    require_operator(request)
    return run_helper("dashboard_history.py", "log", turn)
