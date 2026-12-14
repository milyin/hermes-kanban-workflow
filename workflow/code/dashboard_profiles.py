"""Authenticated profile operations for the deployment that installed the dashboard."""

from contextlib import ExitStack, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import dashboard_field_service as field
from codex_session import WorkflowError
from dashboard_settings import Conflict, profile_controls, version
from deployment import UNINSTALLED, environment
from field_service_settings import PROFILE
from kanban import hermes_home, lock
from profile_history import ID, begin, dashboard_turn, finish
from profile_names import installed_profile_names, profile_name
from roles import fresh_role_chat, private_role_directory, schedule_lock
from template_update import MergeConflict, StageVerificationFailed


def require_installed(home, profile):
    if (home / UNINSTALLED).exists() or (home / UNINSTALLED).is_symlink():
        raise Conflict
    if profile not in installed_profile_names(home):
        raise ValueError("Select an installed profile")


def run_manual(home, profile, data):
    if not isinstance(data, dict) or set(data) != {"deployment", "request", "prompt"}:
        raise ValueError("Invalid manual turn request")
    request, prompt = data["request"], data["prompt"]
    if (not isinstance(request, str) or not ID.fullmatch(request) or not isinstance(prompt, str)
            or not prompt.strip() or len(prompt) > 16000 or "\0" in prompt):
        raise ValueError("Invalid manual turn request")
    if data["deployment"] != version(home, None, "profile-actions"):
        raise Conflict
    require_installed(home, profile)
    key = f"dashboard:{request}"
    with ExitStack() as stack:
        # Admit manual turns between proxy passes so a pass can defer a busy profile
        # before advancing its job checkpoint.
        with lock(home / "kanban-workflow/proxy-cron.lock", blocking=False) as proxy:
            if proxy is None or stack.enter_context(schedule_lock(home, profile)) is None:
                raise Busy
        require_installed(home, profile)
        if existing := dashboard_turn(home, profile, request):
            if existing["finished"] is None:
                finish(home, profile, "native", key, "interrupted")
                existing["outcome"] = "interrupted"
            return {"turn": existing["id"], "outcome": existing["outcome"]}
        turn = begin(home, profile, "manual", key)
        env = {**environment(home.parent, home=home), "HERMES_ENABLE_PROJECT_PLUGINS": "0"}
        for name in ("HERMES_PROFILE", "HERMES_PROFILE_NAME"):
            env.pop(name, None)
        outcome = "failed"
        try:
            with private_role_directory(home) as context:
                # The native gateway receives an explicit empty toolset list. A prompt turn has
                # no terminal, board, review, publication or delegation tools.
                fresh_role_chat(profile, Path(context), f"Workflow dashboard turn {request}\n\n{prompt}",
                                env, toolsets="", timeout=100)
            outcome = "completed"
        except (WorkflowError, OSError, ValueError):
            pass
        finally:
            finish(home, profile, "native", key, outcome)
        return {"turn": turn, "outcome": outcome}


class Busy(ValueError):
    """The profile already holds its Workflow run lease."""


def main():
    home = hermes_home()
    try:
        action, name, *args = sys.argv[1:]
        profile = profile_name(name)
        if action == "controls":
            result = profile_controls(home, profile)
        elif action == "run":
            result = run_manual(home, profile, json.load(sys.stdin))
        elif action in {"field", "preview", "apply"} and profile == PROFILE:
            require_installed(home, profile)
            # Maintenance diagnostics can contain host paths, Git configuration and credentials.
            with redirect_stdout(StringIO()):
                if action == "field":
                    result = field.overview(home)
                elif action == "preview":
                    result = field.preview(home, args[0])
                else:
                    with schedule_lock(home, profile) as lease:
                        if lease is None:
                            raise Busy
                        data = json.load(sys.stdin)
                        if args[0] == "reconcile":
                            result = field.prepare_reconciliation(home, data)
                        else:
                            result = field.apply(home, args[0], data)
        else:
            raise ValueError("Unknown profile action")
    except MergeConflict as conflict:
        result = {"status_code": 409, "error": (
            "Workflow changes conflict. Resolve or abort the conflict in the source checkout, then preview again."
            if not conflict.aborted else "The pull conflicted. Review the incident on the Field Service page."
        )}
    except StageVerificationFailed:
        result = {"status_code": 422, "error": "Staged verification paused. Review the incident on the Field Service page."}
    except field.MaintenanceFailed as error:
        result = {"status_code": 422, "error": str(error)}
    except PermissionError:
        result = {"status_code": 403, "error": "This action is not permitted for this deployment."}
    except Busy:
        result = {"status_code": 409, "error": "A run is already active for this profile. Retry when it finishes."}
    except Conflict:
        result = {"status_code": 409, "error": "The deployment or preview changed. Reload and retry."}
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
        result = {"status_code": 400, "error": "The profile action could not be applied. Check the installed profile."}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
