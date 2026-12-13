"""Install and exercise profile history using a disposable Hermes dashboard and Chromium."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import yaml
from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "workflow")]
from hermes_fixture import CONTEXT_LENGTH, MODEL, PROBE_REPLY, local_provider
from profile_history import begin, finish, history, record_reference, reserve_schedule
from runtime_packages import deploy, prepare
from workprompts import initialize, register


def poll(check, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if value := check():
                return value
        except (URLError, FileNotFoundError, TimeoutError):
            pass
        time.sleep(0.15)
    raise AssertionError("Timed out waiting for " + check.__name__)


@contextmanager
def process(args, root, env, name):
    with (root / f"{name}.log").open("w+") as output:
        child = subprocess.Popen(args, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                 stdout=output, stderr=subprocess.STDOUT)
        try:
            yield
        except Exception:
            output.seek(0)
            print(output.read(), file=sys.stderr)
            raise
        finally:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def seed(home):
    deploy(prepare(ROOT, home))
    (home / "config.yaml").write_text(
        "timezone: Europe/Paris\nplugins:\n  enabled: [hermes-kanban-workflow]\n"
        "kanban:\n  dispatch_in_gateway: false\n"
    )
    for name in ("renamed-audit", "fast-ops"):
        config = home / "profiles" / name / "config.yaml"
        config.parent.mkdir(parents=True)
        config.write_text("{}\n")
    python = home / "workflow-venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
    python.chmod(0o700)
    project = initialize(home.parent / "project")
    register(home, project)
    (project / "repositories.yaml").write_text(
        "repositories:\n  example/project:\n    base_branch: main\n"
    )
    (project / "cron.yaml").write_text("""
jobs:
  strategic:
    elements:
      plan: {profile: renamed-audit}
      architect-memory: {enabled: false}
  operational:
    elements:
      keep-flowing: {profile: fast-ops}
""")
    before = int(datetime.fromisoformat("2026-12-31T23:55:00+01:00").timestamp())
    after = before + 600
    old = begin(home, "old-audit", "manual", "archived", now=before)
    assert old
    first = begin(home, "renamed-audit", "manual", "before", now=before)
    finish(home, "renamed-audit", "native", "before", "interrupted", now=before + 1)
    nonce = reserve_schedule(home, "renamed-audit")
    # Use a reservation scoped to the synthetic clock used by this test.
    with history(home, write=True) as db:
        db.execute("UPDATE scheduled_requests SET expires = ? WHERE nonce = ?", (after + 900, nonce))
    second = begin(home, "renamed-audit", "manual", "after", nonce=nonce, now=after)
    assert begin(home, "renamed-audit", "manual", "after", nonce=nonce, now=after + 1) == second
    url = "https://github.com/example/project/wiki/Planning-Report"
    with patch("profile_report.wiki_snapshot",
               return_value=(f"## Workflow turn {second}\n\nSynthetic planning report", "a" * 40)):
        record_reference(home, "renamed-audit", "before", "Workflow report: " + url)
        record_reference(home, "renamed-audit", "after", "Workflow report: " + url)
        record_reference(home, "renamed-audit", "after", "Workflow report: " + url + "-retry")
    url += f"#workflow-turn-{second}"
    finish(home, "renamed-audit", "native", "after", "completed", now=after + 1)
    finish(home, "renamed-audit", "native", "after", "failed", now=after + 2)

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(lambda n: begin(home, "fast-ops", "worker", ["default", "t_a", n],
                                           now=before if n % 2 else after), range(60)))
        retries = list(pool.map(lambda _: begin(home, "fast-ops", "worker", ["default", "t_a", 1]),
                                range(8)))
    assert len(set(ids)) == 60 and retries == [ids[1]] * 8
    finish(home, "fast-ops", "worker", ["default", "t_a", 2], "blocked", now=after + 2)
    record_reference(home, "fast-ops", "bogus", "Workflow report: https://user:fixture-secret@github.com/example/project/wiki/X")
    with history(home, write=True) as db:
        db.execute("DELETE FROM reports WHERE turn = ?", (ids[-1],))
        db.execute("DELETE FROM logs WHERE turn = ?", (ids[-2],))
    return first, second, ids, url


def check_native_hooks(home, hermes, root, env):
    config = home / "profiles/native-probe/config.yaml"
    plugin = config.parent / "plugins/hermes-kanban-role"
    plugin.mkdir(parents=True)
    (plugin / "__init__.py").write_bytes((ROOT / "workflow/role_plugin.py").read_bytes())
    (plugin / "plugin.yaml").write_bytes((ROOT / "workflow/role-plugin.yaml").read_bytes())
    (plugin / "comment_text.py").write_bytes((ROOT / "workflow/comment_text.py").read_bytes())
    with local_provider() as provider:
        config.write_text(yaml.safe_dump({
            "plugins": {"enabled": ["hermes-kanban-role"]},
            "model": {"provider": "custom", "default": MODEL, "context_length": CONTEXT_LENGTH,
                      "api_key": "synthetic-fixture-key", "base_url": f"http://127.0.0.1:{provider.server_port}/v1"},
            "model_catalog": {"enabled": False},
        }))
        with process([hermes, "-p", "default", "gateway", "run"], root, env, "gateway"):
            def gateway_ready():
                return b"Cron scheduler will tick" in (home / "logs/gateway.log").read_bytes()
            poll(gateway_ready)
            nonce = reserve_schedule(home, "native-probe")
            for prompt in ("Manual fixture-secret", f"Workflow scheduled turn {nonce}\n\nScheduled fixture-secret"):
                result = subprocess.run(
                    [hermes, "-p", "native-probe", "chat", "--oneshot", "--format", "stream-json", "-q", prompt],
                    cwd=root, env=env, stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=40,
                )
                assert result.returncode == 0 and PROBE_REPLY in result.stdout, (result.stderr, result.stdout)
            with history(home) as db:
                rows = db.execute(
                    "SELECT kind, outcome FROM turns JOIN reports ON id = turn WHERE profile = ? ORDER BY seq",
                    ("native-probe",),
                )
                assert [tuple(row) for row in rows] == [("manual", "completed"), ("scheduled", "completed")]
            assert b"fixture-secret" not in (home / "kanban-workflow/profile-history/history.sqlite3").read_bytes()
    print("Installed Hermes hooks recorded completed manual and scheduled turns.", flush=True)


@contextmanager
def browser_evaluator(endpoint):
    with connect(endpoint, proxy=None, open_timeout=25) as client:
        sequence = 0

        def evaluate(expression):
            nonlocal sequence
            sequence += 1
            client.send(json.dumps({"id": sequence, "method": "Runtime.evaluate",
                                    "params": {"expression": expression, "returnByValue": True, "awaitPromise": True}}))
            while True:
                result = json.loads(client.recv(timeout=20))
                if result.get("id") == sequence:
                    assert "exceptionDetails" not in result["result"], result
                    return result["result"]["result"].get("value")

        yield evaluate


def check_browser(endpoint, turn, previous, url):
    with browser_evaluator(endpoint) as evaluate:
        poll(lambda: evaluate("!!document.getElementById('workflow-profiles-tab')"))
        evaluate("document.getElementById('workflow-profiles-tab').click()")
        route = f"#profile/renamed-audit/{turn}"
        evaluate("location.hash = '#profile/renamed-audit'")
        poll(lambda: evaluate(f"!!document.querySelector('a[href=\"{route}/report\"]')"))
        assert evaluate("[...document.querySelectorAll('summary')].some(s => s.textContent === '2026-12-31')")
        assert evaluate("[...document.querySelectorAll('summary')].some(s => s.textContent === '2027-01-01')")
        assert evaluate("[...document.querySelectorAll('summary')].every(s => !s.textContent.includes(':00'))")
        assert evaluate(f"!!document.querySelector('a[href=\"{url}\"]')")
        assert evaluate("document.querySelector('[aria-label=\"renamed-audit history\"]').textContent.includes('Project publication unverified')")
        evaluate(f"document.querySelector('a[href=\"{route}/report\"]').click()")
        poll(lambda: evaluate(f"document.querySelector('[aria-label=\"Turn report\"]')?.innerText.includes('{turn}')"))
        evaluate(f"document.querySelector('a[href=\"{route}/log\"]').click()")
        poll(lambda: evaluate(f"document.querySelector('[aria-label=\"Local event log\"]')?.innerText.includes('{turn}')"))
        assert evaluate("document.querySelector('[aria-label=\"Local event log\"] pre').textContent.includes('Completed')")
        assert evaluate(f"!!document.querySelector('a[href=\"#profile/renamed-audit/{previous}/log\"]')")
        evaluate("location.hash = '#profile/fast-ops'")
        poll(lambda: evaluate("[...document.querySelectorAll('summary')].some(s => s.textContent === '23:00 +01:00')"))
        assert evaluate("[...document.querySelectorAll('summary')].some(s => s.textContent === '00:00 +01:00')")
        assert evaluate("document.querySelector('[aria-label=\"fast-ops history\"]').textContent.includes('Report missing')")
        assert evaluate("document.querySelector('[aria-label=\"fast-ops history\"]').textContent.includes('Log missing')")
        assert evaluate("Array.from(document.querySelectorAll('a')).filter(a => a.text === 'Local log').length === 49")
        evaluate("Array.from(document.querySelectorAll('button')).find(b => b.textContent === 'Load older turns').click()")
        poll(lambda: evaluate("Array.from(document.querySelectorAll('a')).filter(a => a.text === 'Local log').length === 59"))


def run(hermes, chromium):
    with tempfile.TemporaryDirectory(prefix="workflow-profile-history-") as directory:
        root = Path(directory).resolve()
        home = root / ".hermes-local"
        previous, turn, turns, url = seed(home)
        user = root / "user"
        user.mkdir()
        env = {"HOME": str(user), "PATH": os.environ["PATH"], "HERMES_HOME": str(home),
               "HERMES_KANBAN_HOME": str(home), "HERMES_DISABLE_LAZY_PLUGINS": "1",
               "HERMES_DISABLE_LAZY_INSTALLS": "1",
               "HERMES_PROJECT_HEAVY_FIXTURE_ID": os.environ["HERMES_PROJECT_HEAVY_FIXTURE_ID"]}
        check_native_hooks(home, hermes, root, env)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        with process([hermes, "-p", "default", "dashboard", "--isolated", "--host", "127.0.0.1",
                      "--port", str(port), "--no-open"], root, env, "dashboard"):
            def html():
                return urlopen(base + "/workflow", timeout=2).read().decode()
            token = re.search(r'window\.__HERMES_SESSION_TOKEN__="([^"]+)"', poll(html))[1]

            def api(path, status=200, *, authenticated=True):
                request = Request(base + "/api/plugins/hermes-kanban-workflow" + path,
                                  headers={"X-Hermes-Session-Token": token} if authenticated else {})
                try:
                    response = urlopen(request, timeout=10)
                except HTTPError as error:
                    response = error
                with response:
                    output = response.read().decode()
                    assert response.status == status, (path, response.status, output)
                    assert "fixture-secret" not in output
                    return json.loads(output)

            assert {"old-audit", "renamed-audit", "fast-ops"} <= set(api("/profiles")["profiles"])
            sparse = api("/profiles/renamed-audit/turns")
            assert [entry["kind"] for entry in sparse["turns"]] == ["scheduled", "manual"]
            assert sparse["turns"][0]["project_report"] == url
            assert sparse["turns"][0]["publication"] == "verified"
            assert sparse["turns"][1]["project_report"] is None
            assert sparse["turns"][1]["publication"] == "unavailable"
            assert [entry["outcome"] for entry in sparse["turns"]] == ["completed", "interrupted"]
            assert api("/profiles/old-audit/turns")["turns"][0]["outcome"] == "unavailable"
            api(f"/turns/{turn}/log", 401, authenticated=False)
            api(f"/turns/{turn}/report", 401, authenticated=False)
            api(f"/turns/{turns[-1]}/report", 404)
            api(f"/turns/{turns[-2]}/log", 404)
            api("/turns/%2e%2e%2fconfig.yaml/log", 404)
            foreign = root / "other"
            foreign_id = begin(foreign, "renamed-audit", "manual", "after")
            api(f"/turns/{foreign_id}/log", 404)
            api(f"/turns/{foreign_id}/report", 404)

            browser = root / "chromium"
            with process([chromium, "--headless", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                          "--no-zygote", "--disable-breakpad", "--disable-crash-reporter", "--password-store=basic",
                          "--no-first-run", "--disable-background-networking", "--disable-component-update",
                          "--remote-debugging-port=0", f"--user-data-dir={browser}", base + "/workflow"],
                         root, {**env, "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent"}, "browser"):
                debug = poll(lambda: (browser / "DevToolsActivePort").read_text().splitlines()[0])
                pages = poll(lambda: json.load(urlopen(f"http://127.0.0.1:{debug}/json/list", timeout=2)))
                endpoint = next(page["webSocketDebuggerUrl"] for page in pages if page["type"] == "page")
                check_browser(endpoint, turn, previous, url)

            (root / "project/cron.yaml").write_text("jobs: []\n")
            fallback = api("/profiles/fast-ops/turns")
            assert not fallback["schedule_available"] and not fallback["hour_groups"] and fallback["turns"]
    print("Installed Chromium profile history checks passed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hermes", required=True)
    parser.add_argument("--chromium", required=True)
    args = parser.parse_args()
    run(args.hermes, args.chromium)
