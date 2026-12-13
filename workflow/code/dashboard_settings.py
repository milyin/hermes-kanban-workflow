"""Report role assignments and prompt source metadata from the installed workflow."""

import json

from board_settings import board_settings
from deployment import configured_board
from kanban import hermes_home, workprompt_repository
from profile_names import installed_profile_names, profile_directory
from roles import DEFAULT_IMPLEMENTER, workflow_code
from worker import worker_prompt_paths
from worker_settings import read_worker
from workprompts import filename, prompt_commit, read_prompt


def workflow_settings():
    home = hermes_home()
    repository = workprompt_repository()
    revision = prompt_commit(repository) if repository is not None else None
    review = board_settings(repository).get("review_profile")
    code = workflow_code()
    profiles = set(installed_profile_names(home))

    assignments = []
    for label, role, profile in (("New card", "developer", DEFAULT_IMPLEMENTER), ("Default review", "reviewer", review)):
        if profile:
            profiles.add(profile)
        assignments.append({
            "name": label,
            "profile": profile,
            "core": [str(path.relative_to(code)) for path in worker_prompt_paths(role)],
        })
    sources = []
    for profile in sorted(profiles):
        soul = profile_directory(home, profile) / "SOUL.md"
        text = read_prompt(repository, profile, revision=revision, required=False) if revision else ""
        sources.append({
            "profile": profile,
            "soul": str(soul.relative_to(home)) if soul.resolve() == soul and soul.is_file() else None,
            "project": filename(profile) if text.strip() else None,
            "worker": f"{profile}/worker.yaml" if read_worker(repository, profile).get("prompt") else None,
        })
    return {
        "board": configured_board(home),
        "revision": revision,
        "assignments": assignments,
        "profiles": sources,
    }


if __name__ == "__main__":
    print(json.dumps(workflow_settings()))
