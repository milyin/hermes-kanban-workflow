# Copyright (c) 2026

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import hermes_dashboard as dashboard


class DashboardRuntimeTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve()
        self.home = self.workspace / ".hermes-local"
        self.home.mkdir()
        self.settings = self.home / "dashboard.env"

    def run_dashboard(self, values=None, argv=None, *, failure=None):
        env = {"HERMES_KANBAN_HOME": str(self.home), **(values or {})}
        stdout, stderr = StringIO(), StringIO()
        with ExitStack() as context:
            context.enter_context(patch.dict(os.environ, env, clear=True))
            args = ["--deployment-root", str(self.workspace)] if argv is None else argv
            context.enter_context(patch.object(sys, "argv", ["hermes_dashboard.py", *args]))
            context.enter_context(patch.object(dashboard.shutil, "which", return_value="/mock/bin/tool"))
            launch = context.enter_context(patch.object(dashboard, "start_dashboard", side_effect=failure))
            context.enter_context(redirect_stdout(stdout))
            context.enter_context(redirect_stderr(stderr))
            status = dashboard.main()
        return status, stdout.getvalue(), stderr.getvalue(), launch

    def test_unset_port_skips_dashboard_and_url(self):
        self.settings.write_text("HERMES_DASHBOARD_ACCESS=local\n")
        status, stdout, stderr, launch = self.run_dashboard()
        self.assertEqual((0, "", ""), (status, stdout, stderr))
        launch.assert_not_called()

    def test_saved_port_applies_without_becoming_a_shell_override(self):
        self.settings.write_text("HERMES_DASHBOARD_PORT=9129\nHERMES_DASHBOARD_ACCESS=local\n")
        status, settings, stderr, launch = self.run_dashboard(
            {"HERMES_DASHBOARD_PORT": "9421"}, ["--export-settings", str(self.settings)],
        )
        self.assertEqual((0, "export HERMES_DASHBOARD_ACCESS=local\n", ""), (status, settings, stderr))
        launch.assert_not_called()

        for env, port in (({}, 9129), ({"HERMES_DASHBOARD_PORT": "9421"}, 9421)):
            with self.subTest(port=port):
                status, _, stderr, launch = self.run_dashboard(env)
                self.assertEqual(0, status)
                self.assertIn(f"http://127.0.0.1:{port}/kanban", stderr)
                launch.assert_called_once_with(self.workspace, self.home, port, self.home / "cache" / "dashboard.log")

    def test_invalid_runtime_port_reports_that_variable_and_launches_nothing(self):
        for port in ("", "0", "65536", "bad-port"):
            with self.subTest(port=port):
                status, _, stderr, launch = self.run_dashboard({"HERMES_DASHBOARD_PORT": port})
                self.assertEqual(1, status)
                self.assertIn("HERMES_DASHBOARD_PORT must be an integer from 1 to 65535", stderr)
                self.assertNotIn("/kanban", stderr)
                launch.assert_not_called()

    def test_conflict_reports_requested_port_without_url_or_retry(self):
        self.settings.write_text("HERMES_DASHBOARD_ACCESS=local\n")
        conflict = dashboard.DashboardPortInUse("127.0.0.1:9421 is in use.")
        status, _, stderr, launch = self.run_dashboard({"HERMES_DASHBOARD_PORT": "9421"}, failure=conflict)
        self.assertEqual(1, status)
        self.assertIn("127.0.0.1:9421 is in use", stderr)
        self.assertIn("HERMES_DASHBOARD_PORT", stderr)
        self.assertNotIn("dashboard.env", stderr)
        self.assertNotIn("/kanban", stderr)
        launch.assert_called_once_with(self.workspace, self.home, 9421, self.home / "cache" / "dashboard.log")

    def test_configured_url_checks_port_even_when_autostart_is_disabled(self):
        self.settings.write_text("HERMES_DASHBOARD_ACCESS=local\n")
        env = {"HERMES_DASHBOARD_PORT": "9421", "HERMES_DASHBOARD_AUTOSTART": "0"}
        for port_in_use in (False, True):
            with self.subTest(port_in_use=port_in_use):
                conflict = dashboard.DashboardPortInUse("127.0.0.1:9421 is in use.") if port_in_use else None
                with patch.object(dashboard, "dashboard_running", side_effect=conflict) as check:
                    status, _, stderr, launch = self.run_dashboard(env)
                check.assert_called_once_with(self.home, 9421)
                launch.assert_not_called()
                if port_in_use:
                    self.assertEqual(1, status)
                    self.assertIn("127.0.0.1:9421 is in use", stderr)
                    self.assertNotIn("/kanban", stderr)
                else:
                    self.assertEqual(0, status)
                    self.assertIn("Configured Hermes dashboard URL http://127.0.0.1:9421/kanban", stderr)

    def test_ssh_client_port_follows_runtime_when_omitted_and_is_independent_when_set(self):
        initial = ("HERMES_DASHBOARD_ACCESS=ssh\nHERMES_DASHBOARD_SSH_HOST=host.example\n"
                   "HERMES_DASHBOARD_SSH_USER=operator\nHERMES_DASHBOARD_SSH_PORT=22\n")
        for forwarding_setting, port in (("", 9421), ("HERMES_DASHBOARD_FORWARD_PORT=9500\n", 9500)):
            with self.subTest(forward_port=port):
                self.settings.write_text(initial + forwarding_setting)
                status, _, stderr, launch = self.run_dashboard({"HERMES_DASHBOARD_PORT": "9421"})
                self.assertEqual(0, status)
                self.assertIn(f"-L 127.0.0.1:{port}:127.0.0.1:9421 operator@host.example", stderr)
                self.assertIn(f"http://127.0.0.1:{port}/kanban", stderr)
                launch.assert_called_once_with(self.workspace, self.home, 9421, self.home / "cache" / "dashboard.log")
