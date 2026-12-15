import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import project_service as service
from service_guard import BINDING, DELETED


class ProjectServiceTest(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.state = Path(state.name)
        self.root, self.home = self.installation("project with spaces %")

    def installation(self, name):
        root = self.state / name
        home = root / ".hermes-local"
        (home / BINDING).parent.mkdir(parents=True)
        (home / BINDING).touch()
        return root, home

    def test_registration_is_project_specific_and_reinstall_requires_a_new_marker(self):
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.state / "user config")}), \
                patch.object(service, "check_gateway_command"), \
                patch.object(service, "gateway_command", return_value=["/opt/bin/hermes"]), \
                patch.object(service, "check_fragment"), patch.object(service, "systemctl") as systemctl:
            service.control(self.root, self.home, "enable")
            marker = service.registration(self.home)
            unit = service.unit_file(marker)
            self.assertTrue(service.owned_unit(unit, marker))
            self.assertIn(f"ConditionPathExists={str(marker).replace('%', '%%')}", unit.read_text())
            self.assertIn("RestartPreventExitStatus=77 78", unit.read_text())
            self.assertIn("KillMode=mixed", unit.read_text())
            systemctl.assert_called_with("enable", "--now", unit.name)

            other, other_home = self.installation("another")
            service.control(other, other_home, "enable")
            other_unit = service.unit_file(service.registration(other_home))
            shutil.rmtree(self.root)
            self.root, self.home = self.installation(self.root.name)
            self.assertFalse(marker.exists())
            self.assertIsNone(service.registration(self.home))
            service.control(self.root, self.home, "enable")
            new_unit = service.unit_file(service.registration(self.home))
            self.assertNotEqual(unit, new_unit)
            service.disable(self.home)
            self.assertFalse(new_unit.exists())
            self.assertTrue(unit.is_file())
            self.assertTrue(other_unit.is_file())

    @unittest.skipUnless(sys.platform == "linux", "Linux gateway process identity")
    def test_only_a_fresh_tick_from_the_current_full_gateway_is_ready(self):
        record_path = self.home / "gateway.pid"
        pid = os.getpid()
        fields = Path("/proc/self/stat").read_bytes().rsplit(b")", 1)[1].split()
        record = {"pid": pid, "start_time": int(fields[19]), "hermes_home": str(self.home),
                  "argv": ["hermes", "gateway", "run", "--sessions-only"]}
        record_path.write_text(json.dumps(record))
        cron = self.home / "cron"
        cron.mkdir()
        now = time.time()
        (cron / "ticker_heartbeat").write_text(f"{now} {pid}")
        (cron / "ticker_last_success").write_text(str(now))
        self.assertIn("sessions only", service.scheduler_status(self.home)[1])
        record["argv"].pop()
        record_path.write_text(json.dumps(record))
        self.assertFalse(service.scheduler_status(self.home, supervisor=0)[0])
        self.assertTrue(service.scheduler_status(self.home, supervisor=os.getppid())[0])
        (cron / "ticker_last_success").write_text(str(now - 200))
        self.assertFalse(service.scheduler_status(self.home)[0])
        record["start_time"] -= 1
        record_path.write_text(json.dumps(record))
        self.assertIn("waiting for a live", service.scheduler_status(self.home)[1])

    @unittest.skipUnless(sys.platform == "linux", "Linux process subreaper")
    def test_guard_tolerates_brief_rename_then_reaps_a_detached_worker_on_deletion(self):
        worker_pid = self.state / "worker.pid"
        shutdown_write = self.state / "shutdown-write"
        synthetic = self.state / "worker.py"
        synthetic.write_text(
            "import os, signal, sys, time\n"
            "from pathlib import Path\n"
            "if os.fork() == 0:\n"
            "    os.setsid()\n"
            "    if os.fork() == 0:\n"
            "        signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "        Path(sys.argv[1]).write_text(str(os.getpid()))\n"
            "        time.sleep(20)\n"
            "    os._exit(0)\n"
            "signal.signal(signal.SIGTERM, lambda sig, frame: Path(sys.argv[2]).touch())\n"
            "time.sleep(20)\n"
        )
        command = [sys.executable, "-c",
                   "import os, sys; from pathlib import Path; import service_guard as guard; "
                   "guard.MISSING_SECONDS = 1; guard.STOP_SECONDS = .3; guard.POLL_SECONDS = .05; "
                   "sys.exit(guard.supervise(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3:], os.environ))",
                   str(self.root), str(self.home), sys.executable, str(synthetic), str(worker_pid), str(shutdown_write)]
        guard = subprocess.Popen(command, cwd=Path(service.__file__).parent, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 4
            pid = ""
            while guard.poll() is None and time.monotonic() < deadline:
                try:
                    pid = worker_pid.read_text()
                except FileNotFoundError:
                    pass
                if pid.isdecimal():
                    break
                time.sleep(.025)
            self.assertTrue(pid.isdecimal(), shlex.join(command))
            worker = Path("/proc") / pid
            renamed = self.state / "upgrade"
            self.root.rename(renamed)
            time.sleep(.2)
            renamed.rename(self.root)
            time.sleep(1.05)
            self.assertIsNone(guard.poll())
            self.assertTrue(worker.exists())
            shutil.rmtree(self.root)
            self.root, self.home = self.installation(self.root.name)
            _, stderr = guard.communicate(timeout=4)
            self.assertEqual(DELETED, guard.returncode, stderr)
            self.assertFalse(worker.exists())
            self.assertFalse(shutdown_write.exists())
        finally:
            if guard.poll() is None:
                guard.terminate()
                guard.communicate(timeout=4)


if __name__ == "__main__":
    unittest.main()
