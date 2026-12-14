"""Install the Workflow dashboard and test profile actions with disposable services."""

import argparse
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
from threading import Event
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import yaml

from profile_history_browser import ROOT, browser_evaluator, poll, process
from hermes_fixture import CONTEXT_LENGTH, MODEL, Provider, local_provider
from profile_history import database_path, history
from project_branches import configure_branch
from runtime_packages import PROFILE_DISTRIBUTIONS, deploy, distribution_yaml, prepare
from template_update import INSTALLED_REF, SOURCE_REF, UPSTREAM_KEY, VERIFIER_LOG
from workprompts import initialize, register


PROFILES = ("default", "architect", "coordinator", "developer", "reviewer", "field_service", "custom-audit")
SECRET = "SYNTHETIC_143_PRIVATE_SENTINEL"
PREFIX = "/api/plugins/hermes-kanban-workflow"


def git(path, *args):
    return subprocess.check_output(
        ["git", "-C", str(path), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "-c", "commit.gpgsign=false", *args], text=True, stderr=subprocess.PIPE, timeout=30
    ).strip()


def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def seed(root, port):
    home = root / ".hermes-local"
    project = initialize(root / "project")
    register(home, project)
    configure_branch(project, home)
    deploy(prepare(ROOT, home))
    for profile in PROFILES:
        directory = home if profile == "default" else home / "profiles" / profile
        plugins = ["hermes-kanban-role"]
        if profile == "default":
            plugins.append("hermes-kanban-workflow")
        config = {
            "_config_version": 12,
            "kanban": {"dispatch_in_gateway": False},
            "plugins": {"enabled": plugins},
            "model": {"provider": "custom", "default": MODEL, "context_length": CONTEXT_LENGTH,
                      "base_url": f"http://127.0.0.1:{port}/v1", "api_key": SECRET},
            "model_catalog": {"enabled": False},
            "platform_toolsets": {"cli": ["kanban", "terminal"]},
            "terminal": {"backend": "local"},
        }
        put(directory / "config.yaml", yaml.safe_dump(config))
        put(directory / "SOUL.md", "Use the synthetic profile fixture.\n")
        plugin = directory / "plugins/hermes-kanban-role"
        put(plugin / "__init__.py", (ROOT / "workflow/role_plugin.py").read_text())
        put(plugin / "plugin.yaml", (ROOT / "workflow/role-plugin.yaml").read_text())
        put(plugin / "comment_text.py", (ROOT / "workflow/comment_text.py").read_text())
    put(home / "kanban-workflow/default-codex-model", "fixture-codex\n")
    put(project / "developer/worker.yaml", f"prompt: {SECRET}\n")
    python = home / "workflow-venv/bin/python"
    put(python, f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o700)
    return home, project


def field_fixture(root, home):
    source = home / "kanban-workflow/source"
    git(home, "clone", "--no-hardlinks", str(ROOT), str(source))
    for relative in git(ROOT, "ls-files", "-m", "-o", "--exclude-standard").splitlines():
        shutil.copy2(ROOT / relative, source / relative)
    # The disposable installer refreshes the normal packages without provisioning the host.
    installer = ("from pathlib import Path\nimport os\nfrom runtime_packages import deploy, prepare\n"
                 "source = Path.cwd() / '.hermes-local/kanban-workflow/source'\n"
                 "assert os.environ['HERMES_TEMPLATE_UPDATE_COMMIT']\n"
                 "deploy(prepare(source, Path.cwd() / '.hermes-local'))\n")
    put(root / "install-fixture.py", installer)
    put(source / "install.sh", "#!/bin/sh\ntest \"$1\" = update || exit 1\nexec " +
        shlex.quote(sys.executable) + " -B " + shlex.quote(str(root / "helper.py")) + " " +
        shlex.quote(str(root / "install-fixture.py")) + "\n")
    put(source / "field-demo.txt", "value = starting\n")
    git(source, "add", "-A")
    git(source, "commit", "-m", "Synthetic installed baseline")
    baseline = git(source, "rev-parse", "HEAD")
    git(source, "branch", "-M", "main")
    remote = root / "synthetic-remote.git"
    git(root, "clone", "--bare", str(source), str(remote))
    git(source, "remote", "set-url", "origin", str(remote))
    git(source, "switch", "-c", "hermes-local/fixture")
    settings = {"remote": "origin", "source": "refs/heads/main", "tracking": "refs/remotes/origin/main",
                "branch": "hermes-local/fixture"}
    git(source, "config", UPSTREAM_KEY, json.dumps(settings))
    for ref in (SOURCE_REF, INSTALLED_REF):
        git(source, "update-ref", ref, baseline)
    for name in (*PROFILE_DISTRIBUTIONS, "field_service"):
        put(home / "kanban-workflow" / "profiles" / name / "distribution.yaml", distribution_yaml(name))
        shutil.copyfile(source / "workflow" / f"{name}.md", home / "profiles" / name / "SOUL.md")
    put(home / "kanban-workflow/field-service.yaml", "downstream: true\n")
    verifier = home / "kanban-workflow/field-service-verify"
    put(verifier, "#!/bin/sh\nset -eu\ngrep -qx 'value = installation and inbound' field-demo.txt\n"
                  "echo 'Synthetic verifier passed'\n")
    verifier.chmod(0o700)
    # Keep the real Git operations on a local bare remote. The only App RPCs go to this fixture adapter.
    adapter = Path(__file__).with_name("profile_controls_app_fixture.py")
    shutil.copyfile(adapter, root / "helper.py")
    python = home / "workflow-venv/bin/python"
    put(python, f'#!/bin/sh\nwhile [ "${{1#-}}" != "$1" ]; do shift; done\n'
        f'exec {shlex.quote(sys.executable)} -B {shlex.quote(str(root / "helper.py"))} "$@"\n')
    python.chmod(0o700)
    author = root / "remote-author"
    git(root, "clone", str(remote), str(author))
    put(author / "field-demo.txt", "value = inbound\n")
    git(author, "commit", "-am", "Synthetic inbound changes")
    inbound = git(author, "rev-parse", "HEAD")
    return source, remote, author, baseline, inbound


def operation(base, token, path, *, method="GET", data=None, status=200):
    req = Request(base + PREFIX + path, method=method, data=json.dumps(data).encode() if data is not None else None,
                  headers={"Content-Type": "application/json",
                           **({"X-Hermes-Session-Token": token} if token else {})})
    try:
        response = urlopen(req, timeout=120)
    except HTTPError as error:
        response = error
    with response:
        payload = response.read().decode()
        assert response.status == status, (path, response.status, payload)
        assert SECRET not in payload, (path, "private fixture value reached the dashboard")
        return json.loads(payload)


class Browser:
    def __init__(self, evaluate):
        self.evaluate = evaluate

    def go(self, profile):
        self.evaluate("document.getElementById('workflow-profiles-tab').click()")
        self.evaluate("location.hash = " + json.dumps("#profile/" + profile))
        try:
            poll(lambda: self.evaluate("!!document.querySelector(" +
                 json.dumps(f'[aria-label="{profile} history"] [aria-label="Profile controls"]') + ")"))
        except AssertionError as error:
            raise AssertionError(self.evaluate("document.body.innerText")) from error

    def change(self, label, value):
        self.evaluate("""((label, value) => {
          const field = [...document.querySelectorAll('label')].find(
              item => item.firstChild.textContent.trim() === label)?.querySelector('input, textarea, select');
          if (!field) throw Error('Missing field ' + label);
          Object.getOwnPropertyDescriptor(Object.getPrototypeOf(field), 'value').set.call(field, value);
          field.dispatchEvent(new Event(field.tagName === 'SELECT' ? 'change' : 'input', {bubbles: true}));
        })(""" + json.dumps(label) + "," + json.dumps(value) + ")")

    def click(self, label):
        def activate():
            return self.evaluate("""(label => {
              const button = [...document.querySelectorAll('button')].find(
                b => b.textContent.trim() === label && !b.disabled);
              if (!button) return false;
              button.click();
              return true;
            })(""" + json.dumps(label) + ")")
        poll(activate)

    def has(self, text):
        return self.evaluate("document.body.innerText.includes(" + json.dumps(text) + ")")

    def expect(self, text, timeout=35):
        try:
            poll(lambda: self.has(text), timeout=timeout)
        except AssertionError as error:
            body = self.evaluate("document.body.innerText").replace(SECRET, "[redacted]")
            raise AssertionError(f"Expected {text!r}. Browser state:\n{body}") from error


def common_checks(browser, base, token, home, project):
    api = lambda path, **kwargs: operation(base, token, path, **kwargs)
    get = lambda profile: api(f"/profiles/{profile}/controls")
    browser.go("custom-audit")
    old = get("custom-audit")
    browser.change("Hermes model", "fixture-updated-model")
    browser.click("Save Hermes model")
    browser.expect("The next fresh profile turn reads this setting.")
    assert get("custom-audit")["model"]["value"] == "fixture-updated-model"
    browser.change("SOUL prompt", "Synthetic updated custom SOUL.\n")
    browser.click("Save SOUL")
    poll(lambda: get("custom-audit")["soul"]["value"].startswith("Synthetic updated"))
    for setting, key in (("hermes_model", "model"), ("soul", "soul")):
        api("/settings", method="PUT", status=409, data={
            "setting": setting, "profile": "custom-audit", "value": "stale", "version": old[key]["version"],
        })
    request = {"deployment": old["deployment"], "request": "ab" * 16,
               "prompt": "Synthetic idempotency probe " + SECRET}
    foreign = home.parent / "other" / ".hermes-local"
    put(foreign / "config.yaml", "{}\n")
    foreign_token = subprocess.check_output(
        [sys.executable, "-B", "-c", "from dashboard_settings import version; from pathlib import Path; "
         "import sys; print(version(Path(sys.argv[1]), None, 'profile-actions'))", str(foreign)],
        cwd=home / "kanban-workflow/code", text=True,
    ).strip()
    api("/profiles/custom-audit/run", method="POST", status=409, data={**request, "deployment": foreign_token})
    operation(base, None, "/profiles/custom-audit/controls", status=401)
    operation(base, None, "/profiles/custom-audit/run", method="POST", data=request, status=401)
    api("/profiles/absent/run", method="POST", data=request, status=400)

    for profile in PROFILES:
        browser.go(profile)
        assert get(profile)["installed"]
        browser.change("One-off prompt", "Synthetic manual browser prompt " + SECRET)
        browser.click("Run prompt")
        print(f"Started browser prompt for {profile}.", flush=True)
        browser.expect("Local event log", timeout=108)
        assert browser.evaluate("!!document.querySelector('a[href$=\"/report\"]')")
        assert not browser.has(SECRET)
        print(f"Completed browser prompt for {profile}.", flush=True)
    count_before = len(api("/profiles/custom-audit/turns")["turns"])
    # Hold the profile lease through a bounded delayed provider call.
    with ThreadPoolExecutor() as threads:
        future = threads.submit(api, "/profiles/custom-audit/run", method="POST", data=request)
        assert Provider.overlap.wait(35), "the overlap probe did not reach the native provider"
        api("/profiles/custom-audit/run", method="POST", data=request, status=409)
        Provider.release.set()
        result = future.result()
    assert result["outcome"] == "completed", result
    assert api("/profiles/custom-audit/run", method="POST", data=request) == result
    assert len(api("/profiles/custom-audit/turns")["turns"]) == count_before + 1
    assert api(f"/turns/{result['turn']}/report")["outcome"] == "completed"
    assert api(f"/turns/{result['turn']}/log")["profile"] == "custom-audit"
    operation(base, None, f"/turns/{result['turn']}/log", status=401)

    browser.go("developer")
    legacy = (project / "developer/worker.yaml").read_bytes()
    browser.change("Worker", "copilot")
    browser.click("Save profile worker")
    browser.expect("Copilot preflight failed")
    assert (project / "developer/worker.yaml").read_bytes() == legacy
    browser.change("Worker", "codex")
    browser.change("Worker model", "worker-model")
    browser.change("Reasoning effort", "high")
    browser.change("Worker access", "true")
    browser.evaluate("window.confirm = () => false")
    browser.click("Save profile worker")
    assert (project / "developer/worker.yaml").read_bytes() == legacy
    state = get("developer")["worker"]
    api("/settings", method="PUT", status=400, data={
        "setting": "worker", "profile": "developer", "version": state["version"],
        "value": {"configuration": {"unsafe": True}, "approve_unsafe": False},
    })
    browser.evaluate("window.confirm = () => true")
    browser.click("Save profile worker")
    browser.expect("Saved worker defaults.")
    assert get("developer")["worker"]["effective"]["unsafe"]
    assert get("developer")["worker"]["effective"]["effort"] == "high"
    assert get("developer")["model"]["value"] == MODEL
    assert yaml.safe_load((project / "developer/worker.yaml").read_text())["prompt"] == SECRET
    browser.go("reviewer")
    browser.change("Reasoning effort", "medium")
    browser.click("Save profile worker")
    browser.expect("Saved worker defaults.")
    assert get("reviewer")["worker"]["effective"]["effort"] == "medium"
    assert get("reviewer")["worker"]["effective"]["unsafe"] is False
    put(project / "reviewer/worker.yaml", "effort: medium\nunsafe: true\n")
    browser.click("Reload controls")
    browser.expect("Unsafe requires approval on this deployment.")
    assert get("reviewer")["worker"]["effective"]["unsafe"] is False
    browser.click("Save profile worker")
    browser.expect("Saved worker defaults.")
    assert get("reviewer")["worker"]["effective"]["unsafe"] is True
    assert SECRET.encode() not in database_path(home).read_bytes()
    with history(home) as db:
        assert db.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == len(PROFILES) + 1
        assert db.execute("SELECT COUNT(*) FROM scheduled_requests").fetchone()[0] == 0


def field_checks(browser, base, token, home, fixture):
    source, remote, author, baseline, inbound = fixture
    root = home.parent
    url = "/profiles/field_service/field-service"
    api = lambda path="", **kwargs: operation(base, token, url + path, **kwargs)
    custom_soul = home / "profiles/custom-audit/SOUL.md"
    original_soul = custom_soul.read_bytes()
    browser.go("field_service")
    browser.expect("Push disabled")
    operation(base, None, url + "/pull", status=401)
    api("/push", status=403)
    browser.click("Pull")
    browser.expect("Confirm pull")
    preview = api("/pull")
    api("/pull", method="POST", status=400, data={"version": preview["version"], "confirmed": False})
    git(remote, "fetch", str(author), "HEAD")
    git(remote, "update-ref", "refs/heads/main", inbound)
    browser.click("Confirm pull")
    browser.expect("preview changed")
    assert git(source, "rev-parse", INSTALLED_REF) == baseline

    put(source / "field-demo.txt", "value = installation\n")
    git(source, "commit", "-am", "Synthetic installation change")
    browser.click("Pull")
    browser.expect("Confirm pull")
    browser.click("Confirm pull")
    browser.expect("pull conflicted")
    assert git(source, "rev-parse", INSTALLED_REF) == baseline
    assert not git(source, "status", "--porcelain")
    assert not git(remote, "for-each-ref", "refs/heads/hermes-local")

    browser.expect("Conflicting files (1)")
    browser.expect("Prepare a verified reconciliation")
    assert browser.evaluate("document.querySelector('[aria-label=\"Field Service conflict\"] "
                            "a[href$=\"#prepare-a-verified-reconciliation\"]') !== null")
    incident = api()["incident"]
    operation(base, None, url + "/reconcile", method="POST", status=401, data={"incident": incident["id"]})
    browser.click("Prepare with Field Service")
    browser.expect("Prepared reconciliation")
    candidate = api()["incident"]["candidate"]["head"]
    assert git(source, "rev-parse", INSTALLED_REF) == baseline
    assert not git(remote, "for-each-ref", "refs/heads/hermes-local")
    browser.click("Pull")
    browser.expect("Confirm pull")
    browser.expect("Uses prepared reconciliation " + candidate)
    browser.click("Confirm pull")
    browser.expect("Installed " + candidate)
    assert git(source, "rev-parse", INSTALLED_REF) == candidate
    assert git(source, "rev-parse", "HEAD^") == inbound
    assert (source / "field-demo.txt").read_text() == "value = installation and inbound\n"
    assert api()["incident"] is None
    assert not git(remote, "for-each-ref", "refs/heads/hermes-local")
    assert custom_soul.read_bytes() == original_soul

    put(home / "kanban-workflow/field-service.yaml", "downstream: true\nupstream: true\n")
    put(root / "synthetic-app-remote", "")
    runtime = home / "kanban-workflow/code/board.yaml"
    put(runtime, runtime.read_text() + "\n# Synthetic change for the draft\n")
    browser.click("Refresh changes")
    browser.expect("Installed runtime edits (1)")
    browser.click("Push")
    browser.expect("Publish a workflow draft")
    browser.click("Confirm push")
    browser.expect("Draft publication could not be verified")
    assert not git(remote, "for-each-ref", "refs/heads/hermes-local")
    put(root / "allow-synthetic-app", "")
    browser.click("Push")
    browser.expect("Confirm push")
    put(root / "create-branch-during-description", "")
    browser.click("Confirm push")
    browser.expect("preview changed")
    assert git(remote, "rev-parse", "refs/heads/hermes-local/fixture") == inbound
    assert not (root / "synthetic-pr.json").exists()

    browser.click("Push")
    browser.expect("Confirm push")
    browser.click("Confirm push")
    browser.expect("Verified draft head")
    receipt = json.loads((root / "synthetic-pr.json").read_text())
    assert receipt["draft"] and SECRET not in receipt["body"]
    head = git(remote, "rev-parse", "refs/heads/hermes-local/fixture")
    assert receipt["head"]["sha"] == head
    assert git(source, "rev-parse", "HEAD") == candidate
    assert git(source, "rev-parse", INSTALLED_REF) == candidate
    assert git(remote, "rev-parse", "refs/heads/main") == inbound

    browser.click("Push")
    browser.expect("Confirm push")
    browser.click("Confirm push")
    browser.expect("Verified draft head " + head)

    verifier = home / "kanban-workflow/field-service-verify"
    put(verifier, "#!/bin/sh\necho 'Synthetic verifier started'\n"
                  "echo 'Synthetic private diagnostic' >&2\nexit 24\n")
    browser.click("Pull")
    browser.expect("Confirm pull")
    browser.click("Confirm pull")
    browser.expect("Staged verification paused")
    browser.expect(str(VERIFIER_LOG))
    incident = api()["incident"]
    assert "exited 24" in incident["problem"]
    assert "Synthetic private diagnostic" not in incident["problem"]
    assert "Synthetic private diagnostic" in (home / VERIFIER_LOG).read_text()

    verifier.unlink()
    browser.click("Pull")
    browser.expect("Confirm pull")
    browser.click("Confirm pull")
    browser.expect("Staged verification paused")
    browser.expect("requires a behavior verifier")
    incident = api()["incident"]
    assert incident["verification_failed"] and not incident["can_prepare"]
    assert git(source, "rev-parse", "HEAD") == candidate
    assert git(source, "rev-parse", INSTALLED_REF) == candidate
    assert git(source, "rev-parse", SOURCE_REF) == candidate
    assert git(source, "rev-parse", incident["snapshot"] + "/head") == candidate
    assert git(remote, "rev-parse", "refs/heads/hermes-local/fixture") == head

    put(home / "kanban-workflow/uninstalled", "fixture only\n")
    api(status=404)
    (home / "kanban-workflow/uninstalled").unlink()


def board_rows(path):
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
        return [db.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
                for table in ("tasks", "task_runs", "task_events")]


def run(hermes, chromium, *, field_service_only=False):
    original_request = Provider.do_POST
    Provider.overlap = Event()
    Provider.release = Event()
    Provider.requests = []

    def fixture_request(handler):
        source = handler.rfile
        if handler.path == "/v1/chat/completions":
            import io

            body = source.read(int(handler.headers["Content-Length"]))
            data = json.loads(body)
            text = json.dumps(data.get("messages", []))
            if "Synthetic manual browser prompt" in text or "Synthetic idempotency probe" in text:
                Provider.requests.append(data)
                print("Synthetic provider received a profile prompt.", flush=True)
                if "Synthetic idempotency probe" in text:
                    Provider.overlap.set()
                    Provider.release.wait(35)
            handler.rfile = io.BytesIO(body)
        try:
            return original_request(handler)
        finally:
            handler.rfile = source

    Provider.do_POST = fixture_request
    with tempfile.TemporaryDirectory(prefix="workflow-profile-controls-", dir="/tmp") as directory, ExitStack() as stack:
        root = Path(directory).resolve()
        provider = stack.enter_context(local_provider())
        home, project = seed(root, provider.server_port)
        field = field_fixture(root, home)
        user = root / "user"
        user.mkdir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        (bin_dir / "hermes").symlink_to(Path(hermes).resolve())
        env = {"HOME": str(user), "PATH": f"{bin_dir}:{os.defpath}", "HERMES_HOME": str(home),
               "HERMES_KANBAN_HOME": str(home), "HERMES_DISABLE_LAZY_PLUGINS": "1",
               "HERMES_DISABLE_LAZY_INSTALLS": "1", "HERMES_ENABLE_PROJECT_PLUGINS": "0",
               "HERMES_PROJECT_HEAVY_FIXTURE_ID": os.environ["HERMES_PROJECT_HEAVY_FIXTURE_ID"]}
        subprocess.run([hermes, "-p", "default", "kanban", "list", "--json"], env=env, cwd=root,
                       stdin=subprocess.DEVNULL, check=True, timeout=30)
        if not field_service_only:
            stack.enter_context(process([hermes, "-p", "default", "gateway", "run"], root, env, "gateway"))
            poll(lambda: "Cron scheduler will tick" in (home / "logs/gateway.log").read_text())
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        stack.enter_context(process([hermes, "-p", "default", "dashboard", "--isolated", "--host", "127.0.0.1",
                                     "--port", str(port), "--skip-build", "--no-open"], root, env, "dashboard"))
        token = re.search(r'window\.__HERMES_SESSION_TOKEN__="([^"]+)"',
                          poll(lambda: urlopen(base + "/workflow", timeout=2).read().decode()))[1]
        board = home / "kanban.db"
        before_board = board_rows(board)
        before_model = yaml.safe_load((home / "config.yaml").read_text())["model"]
        watched_project = [project / name for name in ("board.yaml", "cron.yaml", "reviewer/prompt.md")]
        watched = {path: sha256(path.read_bytes()).digest() if path.exists() else None for path in watched_project}
        profile = root / "chromium"
        stack.enter_context(process([chromium, "--headless", "--no-sandbox", "--disable-gpu",
                                     "--disable-dev-shm-usage", "--no-zygote", "--disable-breakpad",
                                     "--disable-background-networking", "--disable-component-update",
                                     "--remote-debugging-port=0", f"--user-data-dir={profile}", base + "/workflow"],
                                    root, {**env, "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent"}, "browser"))
        debug = poll(lambda: (profile / "DevToolsActivePort").read_text().splitlines()[0])
        pages = poll(lambda: json.load(urlopen(f"http://127.0.0.1:{debug}/json/list", timeout=2)))
        endpoint = next(page["webSocketDebuggerUrl"] for page in pages if page["type"] == "page")
        with browser_evaluator(endpoint) as evaluate:
            poll(lambda: evaluate("!!document.getElementById('workflow-profiles-tab')"))
            browser = Browser(evaluate)
            try:
                if not field_service_only:
                    common_checks(browser, base, token, home, project)
                field_checks(browser, base, token, home, field)
            except Exception:
                print(f"Synthetic provider requests: {len(Provider.requests)}", file=sys.stderr)
                for name in ("helper-fixture-errors.log", "dashboard.log", ".hermes-local/logs/gateway.log",
                             ".hermes-local/logs/errors.log"):
                    log = root / name
                    if log.is_file():
                        print(log.read_text().replace(SECRET, "[redacted]")[-6000:], file=sys.stderr)
                raise
        if not field_service_only:
            assert all(not data.get("tools") for data in Provider.requests), "manual prompt offered native tools"
            assert len(Provider.requests) == len(PROFILES) + 1, len(Provider.requests)
            assert any(data["model"] == "fixture-updated-model" and "Synthetic updated custom SOUL" in str(data["messages"])
                       for data in Provider.requests)
        assert board_rows(board) == before_board, "a dashboard action changed board tasks, claims, or events"
        assert yaml.safe_load((home / "config.yaml").read_text())["model"] == before_model
        for path, digest in watched.items():
            assert (sha256(path.read_bytes()).digest() if path.exists() else None) == digest, path.name
    print("Installed Chromium Field Service checks passed." if field_service_only else
          "Installed Chromium profile and Field Service checks passed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hermes", required=True)
    parser.add_argument("--chromium", required=True)
    parser.add_argument("--field-service-only", action="store_true")
    args = parser.parse_args()
    run(args.hermes, args.chromium, field_service_only=args.field_service_only)
