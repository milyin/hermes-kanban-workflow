"""Adapter invoked only inside the disposable profile-controls browser fixture."""

import json
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace


root = Path(__file__).resolve().parent
home = root / ".hermes-local"
source = home / "kanban-workflow/source"
code = home / "kanban-workflow/code"
script, *arguments = sys.argv[1:]
sys.argv = [script, *arguments]
sys.path.insert(0, str(code))

if Path(script).name == "dashboard_profiles.py" and arguments[:1] == ["run"]:
    import roles

    launch = roles.fresh_role_chat

    def trace_launch(*args, **kwargs):
        try:
            return launch(*args, **kwargs)
        except Exception as error:
            with (root / "helper-fixture-errors.log").open("a") as log:
                print(str(error), file=log)
            raise

    roles.fresh_role_chat = trace_launch

if Path(script).name == "dashboard_profiles.py" and arguments[:3] == ["apply", "field_service", "reconcile"]:
    import roles

    def reconcile(profile, context, prompt, env, *, toolsets, timeout):
        assert profile == "field_service" and toolsets == ""
        assert "field-demo.txt" in prompt and "value = installation" in prompt and "value = inbound" in prompt
        return json.dumps({"field-demo.txt": "value = installation and inbound\n"})

    roles.fresh_role_chat = reconcile

if Path(script).name == "dashboard_profiles.py" and (root / "synthetic-app-remote").exists():
    import dashboard_field_service
    import github_app
    import template_update as update

    repo = update.PUBLICATION_REPOSITORY
    git = update.git
    remote = root / "synthetic-remote.git"
    pr = root / "synthetic-pr.json"

    def fake_url(path, *args, **kwargs):
        if path == source and args[:2] == ("remote", "get-url"):
            return SimpleNamespace(stdout=f"https://github.com/{repo}.git\n")
        return git(path, *args, **kwargs)

    def verify_app(config, repository, *, required_permissions):
        assert config == "synthetic-config" and repository == repo
        assert {"contents", "pull_requests"} <= set(required_permissions)
        if not (root / "allow-synthetic-app").exists():
            raise ValueError("Synthetic App grant denied")
        return "synthetic-token"

    def push(checkout, repository, branch, head, token, *, expected_head=update.UNCONFIRMED_REF):
        assert checkout == source and repository == repo and branch == "hermes-local/fixture"
        assert token == "synthetic-token"
        update.push_publication_ref(checkout, lambda *args: git(checkout, *args).stdout,
                                    str(remote), branch, head, expected_head)

    def api(endpoint, token, body=None, method=None):
        assert token == "synthetic-token" and endpoint.startswith(f"/repos/{repo}/pulls")
        state = json.loads(pr.read_text()) if pr.exists() else None
        if body is None:
            return [state] if state else []
        if state is None:
            assert body["draft"] is True and body["base"] == "main"
            branch = body["head"]
            state = {"number": 123, "html_url": f"https://github.com/{repo}/pull/123", "draft": True,
                     "base": {"ref": body["base"]}, "head": {"ref": branch, "repo": {"full_name": repo}}}
        else:
            assert method == "PATCH" and state["draft"] is True
        state["body"] = body["body"]
        state["head"]["sha"] = git(remote, "rev-parse", f"""refs/heads/{state["head"]["ref"]}""").stdout.strip()
        pr.write_text(json.dumps(state))
        return state

    update.git = dashboard_field_service.git = fake_url
    github_app.load_config = lambda _: "synthetic-config"
    github_app.installation_token = verify_app
    github_app.api = api
    update.push_publication = push
    def describe(deployment, checkout, base, candidate):
        assert deployment == home and checkout == source
        race = root / "create-branch-during-description"
        if race.exists():
            race.unlink()
            git(remote, "update-ref", "refs/heads/hermes-local/fixture", base, "")
        return "Synthetic changes", "Synthetic draft body.\n"

    dashboard_field_service.describe_changes = describe

try:
    runpy.run_path(script, run_name="__main__")
except Exception:
    import traceback

    with (root / "helper-fixture-errors.log").open("a") as log:
        traceback.print_exc(file=log)
    raise
