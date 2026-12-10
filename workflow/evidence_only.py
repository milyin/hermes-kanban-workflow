"""Pin evidence-only requests for an eligible Hermes run."""
# Copyright (c) 2026

import json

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
    entries = manifest["repositories"]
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
