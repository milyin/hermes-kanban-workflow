"""Pin evidence-only requests and admit them through native Hermes dispatch."""
# Copyright (c) 2026

from argparse import Namespace
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys

from components import COMMIT, component_plans
from repository import PR_PATTERN, WorkflowError, github_repo, head_repository, read_pr


REQUEST_FILE = "evidence-request.json"


def load_request(directory):
    try:
        return json.loads((directory / REQUEST_FILE).read_bytes())
    except FileNotFoundError:
        return None


def check_draft(request):
    url, repository = request["url"], request["repository"]
    pr = read_pr(url, repository)
    if (pr["url"].rstrip("/").lower() != url.rstrip("/").lower()
            or pr["state"] != "OPEN" or pr.get("isDraft") is not True
            or head_repository(pr).lower() != repository.lower()
            or pr["headRefOid"] != request["head"] or pr["baseRefName"] != request["base"]):
        raise WorkflowError("The open draft no longer matches the requested repository, exact head and approved base")


def approved_base(manifest, repository):
    entries = [manifest["workspace"], *manifest.get("repositories", [])]
    return next((entry.get("base_branch") for entry in entries if github_repo(entry["url"]).lower() == repository), None)


def pin_request(card, draft, head, manifest, intake, work):
    task = card["task"]
    match = PR_PATTERN.fullmatch(draft)
    if not match or not COMMIT.fullmatch(head):
        raise WorkflowError("Provide the draft PR URL and its exact full head SHA")
    repository = match[1].lower()
    links = PR_PATTERN.finditer("\n".join([task.get("body") or "", *(comment["body"] for comment in card["comments"])]))
    if not any((link[1].lower(), link[2]) == (repository, match[2]) for link in links):
        raise WorkflowError("The requested draft is not linked to this card")
    base = approved_base(manifest, repository)
    if not base:
        raise WorkflowError("The draft repository has no approved base in the project")
    components = {item["name"]: item for item in work.get("components", [])}
    pins = []
    found = False
    for spec in intake.get("components", []):
        saved = components.get(spec["name"], {})
        target = github_repo(spec["repository"]).lower() == repository
        checkout_revision = spec["revision"] or saved.get("revision")
        if spec["mode"] == "read_only":
            checkout_revision = checkout_revision or saved.get("verified_head_sha") or saved.get("start_sha")
        if target:
            found = True
            known = saved.get("verified_pr") or spec["pr"]
            if (known and known.rstrip("/").lower() != draft.rstrip("/").lower()
                    or spec["mode"] == "read_only" and checkout_revision and checkout_revision != head):
                raise WorkflowError("The draft or its head differs from the saved evidence plan")
        revision = head if target else checkout_revision or saved.get("verified_head_sha")
        if not COMMIT.fullmatch(revision or ""):
            raise WorkflowError(f"The saved plan has no immutable dependency pin for {spec['name']}")
        pins.append({**spec, "mode": "read_only", "revision": revision, "pr": None, "branch": None})
        pins[-1].pop("stack_parent", None)
    if not found:
        raise WorkflowError("The requested draft repository is absent from the saved component plan")
    component_plans(pins, manifest)
    request = {"url": draft, "repository": repository, "head": head, "base": base, "components": pins}
    check_draft(request)
    return request


def applies(request, workspace, run):
    return bool(request and run and workspace and request["after_run"] == run and request["workspace"] == workspace)


def admit_evidence_only(native_guard, home, board_slug, conn, task_id, *, lane):
    from hermes_cli import kanban_db as board

    reason = native_guard(conn, task_id, lane=lane)
    if reason != "active_pr" or lane != "ready":
        return reason
    try:
        request = load_request(home / "kanban-workflow" / "cards" / board_slug / task_id)
        if not request or (request.get("board"), request.get("card")) != (board_slug, task_id):
            return reason
        if (not PR_PATTERN.fullmatch(request["url"]) or not COMMIT.fullmatch(request["head"])
                or not request["components"] or any(pin["mode"] != "read_only" for pin in request["components"])):
            return reason
        task = board.get_task(conn, task_id)
        run = board.latest_run(conn, task_id)
        if (task and task.status == "ready" and task.assignee and not task.current_run_id
                and run and run.profile == task.assignee and run.ended_at
                and applies(request, task.workspace_path, run.id)):
            return None
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return reason


@contextmanager
def evidence_dispatch(home, board_slug):
    """Use only in the dedicated dispatcher process or an isolated test."""
    from hermes_cli import kanban_db_dispatch as native
    guard = native.check_respawn_guard

    def evidence_guard(conn, task_id, *, lane="ready"):
        return admit_evidence_only(guard, home, board_slug, conn, task_id, lane=lane)

    native.check_respawn_guard = evidence_guard
    try:
        yield
    finally:
        native.check_respawn_guard = guard


def dispatch_main():
    # Run a normal Hermes dispatch tick against the deployment home.
    board_slug, = sys.argv[1:]
    home = Path(os.environ["HERMES_KANBAN_HOME"])
    os.environ["HERMES_HOME"] = str(home)
    from hermes_cli.kanban import kanban_command

    with evidence_dispatch(home, board_slug):
        return kanban_command(Namespace(kanban_action="dispatch", board=board_slug,
                                        max=None, dry_run=False, json=True))


if __name__ == "__main__":
    sys.exit(dispatch_main())
