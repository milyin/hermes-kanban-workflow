"""Serve workflow metadata through the isolated Hermes dashboard."""

import json
import os
from pathlib import Path
import subprocess

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse


router = APIRouter()
# Bind this copy to the deployment that installed it, independently of request scope.
HOME = Path(__file__).resolve().parents[3]


@router.get("/settings")
def settings():
    if (HOME / "kanban-workflow/uninstalled").exists():
        raise HTTPException(404, "The workflow is uninstalled.")
    try:
        # Use the workflow runtime's dependencies and exclude inherited credentials.
        process = subprocess.run(
            [str(HOME / "workflow-venv/bin/python"), "-E", "-s", "-B",
             str(HOME / "kanban-workflow/code/dashboard_settings.py")],
            cwd=HOME, env={"PATH": os.environ.get("PATH", os.defpath)},
            stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=10,
        )
        return JSONResponse(json.loads(process.stdout), headers={"Cache-Control": "no-store"})
    except (OSError, ValueError, subprocess.SubprocessError):
        raise HTTPException(503, "Workflow settings are unavailable.") from None
