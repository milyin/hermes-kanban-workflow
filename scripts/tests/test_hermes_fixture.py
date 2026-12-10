"""Integration checks with a local stand-in for the native Hermes launcher."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest


HARNESS = Path(__file__).resolve().parents[1] / "hermes_fixture.py"
LAUNCHER = r"""
import json
import os
from pathlib import Path
import signal
import sys
import time
from datetime import datetime
from urllib.request import Request, urlopen

import yaml


home = Path(os.environ["HERMES_HOME"])
root = home.parent
jobs_path = home / "cron/jobs.json"
args = sys.argv[1:]

if args == ["gateway", "run"]:
    def stop(signum, frame):
        (root / "gateway-shutdown-started").touch()
        if (root / "delay-gateway-shutdown").exists():
            time.sleep(1)
        (root / "gateway-stopped").touch()
        sys.exit(0)

    signal.signal(signal.SIGINT, stop)
    (home / "logs").mkdir()
    (home / "logs/gateway.log").write_text("Cron scheduler will tick")
    (root / "gateway-started").touch()
    signal.pause()
elif "chat" in args:
    if (root / "cancel-connectivity").exists():
        time.sleep(20)
    print("Synthetic provider reachable.")
elif "cron" in args:
    jobs = json.loads(jobs_path.read_text())
    job = jobs["jobs"][0]
    job["enabled"] = "resume" in args
    if job["enabled"] and (root / "unmatched-receipt").exists():
        receipt = home / "cron/output/probe/2026-01-01_00-00-00.md"
        receipt.parent.mkdir(parents=True)
        receipt.write_text("**Job ID:** probe\n\nNo elements due.\n")
        job.update(last_status="ok", last_run_at=datetime.now().astimezone().isoformat())
    jobs_path.write_text(json.dumps(jobs))
    if job["enabled"]:
        (root / "proxy-resumed").touch()
        if (root / "unmatched-receipt").exists():
            config = yaml.safe_load((home / "profiles/architect/config.yaml").read_text())
            body = json.dumps({"messages": [{"role": "user", "content": "HERMES_FIXTURE_SCHEDULE"}]}).encode()
            request = Request(config["model"]["base_url"] + "/chat/completions", data=body)
            with urlopen(request, timeout=3) as response:
                assert "Synthetic Architect scheduled turn finished." in response.read().decode()
            (root / "provider-replied").touch()
"""


class HarnessTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / ".hermes-local"
        self.profile = self.home / "profiles/architect/config.yaml"
        self.profile.parent.mkdir(parents=True)
        self.original = b"# retain this comment\nmodel: {provider: fixture-before}\n"
        self.profile.write_bytes(self.original)
        (self.home / "config.yaml").write_text("kanban: {dispatch_in_gateway: false}\n")
        self.registry = self.home / "cron/jobs.json"
        self.registry.parent.mkdir()
        self.registry.write_text(json.dumps({"jobs": [
            {"id": "probe", "script": "hermes-kanban-proxy.sh", "no_agent": True, "enabled": False}
        ]}))
        self.launcher = self.root / "hermes"
        self.launcher.write_text(f"#!{sys.executable}\n{LAUNCHER}")
        self.launcher.chmod(0o700)

    def launch(self, *args):
        process = subprocess.Popen(
            [sys.executable, str(HARNESS), "--home", str(self.home),
             "--hermes", str(self.launcher), *args],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.addCleanup(self.cleanup_process, process)
        return process

    def cleanup_process(self, process):
        if process.poll() is None:
            process.terminate()
            process.communicate(timeout=10)

    def wait_for_file(self, name, process):
        deadline = time.monotonic() + 10
        while not (self.root / name).exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue((self.root / name).exists(), name)

    def assert_restored(self):
        self.assertEqual(self.original, self.profile.read_bytes())
        self.assertTrue((self.root / "gateway-stopped").exists())
        self.assertFalse(json.loads(self.registry.read_text())["jobs"][0]["enabled"])

    def test_prior_success_and_new_model_request_do_not_prove_scheduled_completion(self):
        (self.root / "unmatched-receipt").touch()
        process = self.launch("--scheduled", "--timeout", "2")
        output, _ = process.communicate(timeout=10)
        self.assertEqual(1, process.returncode, output)
        self.assertTrue((self.root / "provider-replied").exists(), output)
        self.assertIn("Timed out waiting for completed native Architect receipt", output)
        self.assert_restored()

    def test_sigterm_restores_connectivity_fixture(self):
        (self.root / "cancel-connectivity").touch()
        process = self.launch()
        self.wait_for_file("gateway-started", process)
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=10)
        self.assertEqual(130, process.returncode, output)
        self.assert_restored()

    def test_sigterm_pauses_schedule_and_restores_fixture(self):
        process = self.launch("--scheduled")
        self.wait_for_file("proxy-resumed", process)
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=10)
        self.assertEqual(130, process.returncode, output)
        self.assert_restored()


    def test_sigterm_during_gateway_shutdown_finishes_cleanup(self):
        (self.root / "delay-gateway-shutdown").touch()
        process = self.launch()
        self.wait_for_file("gateway-shutdown-started", process)
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=10)
        self.assertEqual(130, process.returncode, output)
        self.assert_restored()
