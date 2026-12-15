import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import admission_policy
from admission_policy import AdmissionPolicy


class AdmissionPolicyTest(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.home = Path(area.name)
        self.directory = self.home / "kanban-workflow" / "admission"
        self.directory.parent.mkdir()
        self.now = 10
        self.policy = AdmissionPolicy(self.directory, clock=lambda: self.now)

    def overlay(self):
        return json.loads(self.policy.config.read_text().split("\n", 1)[1])

    def reduce(self):
        self.assertEqual(1, self.policy.pressure("available_mib")["temporary_limit"])

    def solo(self):
        with self.policy.named_run() as succeeded:
            self.assertIsNotNone(succeeded)
            succeeded()

    def join(self, process):
        process.join(5)
        if process.is_alive():
            process.kill()
            process.join()
            self.fail("Admission test process did not finish")
        return process.exitcode

    def test_paired_refusals_leave_existing_work_and_later_admit_one(self):
        with self.policy.named_run() as first, self.policy.named_run() as second:
            self.assertIsNotNone(first)
            self.assertIsNotNone(second)
            self.reduce()
            self.now += 3
            self.policy.pressure("memory_psi_some_avg10")
            with self.policy.named_run() as third:
                self.assertIsNone(third)
            first()
            second()
            self.assertFalse(self.policy.status().get("solo_succeeded"))
        with self.policy.named_run() as solo:
            self.assertIsNotNone(solo)
            with self.policy.named_run() as overlapping:
                self.assertIsNone(overlapping)
            solo()
        self.assertTrue(self.policy.status()["solo_succeeded"])

    def test_concurrent_reports_and_recovery_keep_new_pressure(self):
        self.reduce()
        self.solo()
        self.now = 310
        self.policy.tick(lambda: True)
        self.now = 610
        context = multiprocessing.get_context("fork")
        sampling, resume = context.Event(), context.Event()
        operator_config = self.home / "config.yaml"
        operator_config.write_text("kanban: {max_in_progress: 2, review_dispatch: true}\n")

        def healthy():
            sampling.set()
            return resume.wait(5)

        tick = context.Process(target=self.policy.tick, args=(healthy,))
        reporters = [context.Process(target=self.policy.pressure, args=(metric,),
                                     kwargs={"observed_at": self.now})
                     for metric in ("available_mib", "memory_psi_some_avg10")]
        tick.start()
        edited = "# operator edit\nkanban: {max_in_progress: 1, max_spawn: 0, review_dispatch: false}\n"
        try:
            self.assertTrue(sampling.wait(5))
            for reporter in reporters:
                reporter.start()
            operator_config.write_text(edited)
        finally:
            resume.set()
            for process in [tick, *reporters]:
                if process.pid is not None:
                    self.assertEqual(0, self.join(process))
        decision = self.policy.status()
        self.assertEqual(("reduced", 1, 610, 1210),
                         tuple(decision[key] for key in ("phase", "temporary_limit", "pressure_at", "quiet_until")))
        before = self.policy.config.read_bytes()
        for observed in (609, 610):
            self.assertEqual(decision, self.policy.pressure("available_mib", observed_at=observed))
        self.assertEqual(before, self.policy.config.read_bytes())
        self.assertEqual(edited, operator_config.read_text())

    def test_trial_requires_solo_quiet_and_sustained_headroom_then_backs_off(self):
        self.reduce()
        self.now = 310
        self.policy.tick(lambda: True)
        self.now = 610
        self.assertEqual("reduced", self.policy.tick(lambda: True)["phase"])
        self.solo()
        self.assertEqual("reduced", self.policy.tick(lambda: False)["phase"])
        self.now = 910
        self.assertEqual("reduced", self.policy.tick(lambda: True)["phase"])
        self.now = 1511
        self.assertEqual("reduced", self.policy.tick(lambda: True)["phase"])
        self.now = 1811
        self.assertEqual("trial", self.policy.tick(lambda: True)["phase"])
        self.assertEqual({}, self.overlay())
        self.now = 1812
        decision = self.policy.pressure("memory_psi_some_avg10")
        self.assertEqual(3612, decision["quiet_until"])
        self.assertEqual({"kanban": {"max_in_progress": 1}}, self.overlay())
        self.solo()
        self.now = 3312
        self.policy.tick(lambda: True)
        self.now = 3611
        self.assertEqual("reduced", self.policy.tick(lambda: True)["phase"])
        self.now = 3612
        self.assertEqual("trial", self.policy.tick(lambda: True)["phase"])
        self.now += admission_policy.TRIAL_SECONDS
        self.assertEqual("normal", self.policy.tick(lambda: True)["phase"])
        self.now += 1
        self.assertEqual(self.now + admission_policy.QUIET_SECONDS,
                         self.policy.pressure("available_mib")["quiet_until"])

    def test_exit_immediately_before_replace_keeps_the_previous_decision(self):
        self.reduce()
        self.solo()
        self.now = 310
        self.policy.tick(lambda: True)
        self.now = 610

        def interrupted_tick():
            with patch.object(Path, "replace", side_effect=lambda *args: os._exit(47)):
                self.policy.tick(lambda: True)

        process = multiprocessing.get_context("fork").Process(target=interrupted_tick)
        process.start()
        self.assertEqual(47, self.join(process))
        self.assertEqual("reduced", self.policy.status()["phase"])
        self.assertEqual({"kanban": {"max_in_progress": 1}}, self.overlay())
        self.assertEqual("trial", self.policy.tick(lambda: True)["phase"])
        self.assertEqual({}, self.overlay())

    def test_standalone_status_and_unowned_config(self):
        self.reduce()
        launcher = Path(admission_policy.__file__).with_name("host_admission.py")
        result = subprocess.run([sys.executable, str(launcher), "status"], check=True, capture_output=True, text=True,
                                env={**os.environ, "HERMES_KANBAN_HOME": str(self.home),
                                     "HERMES_MANAGED_DIR": str(self.directory), "HERMES_CONFIG_BACKEND": "file"})
        self.assertIn('"temporary_limit": 1', result.stdout)
        config = "# existing administrator config\nkanban: {max_in_progress: 2}\n"
        self.policy.config.write_text(config)
        self.now += 1
        with self.assertRaisesRegex(ValueError, "only update its own config"):
            self.policy.pressure("available_mib")
        self.assertEqual(config, self.policy.config.read_text())

    def test_native_dispatch_refresh_layers_the_temporary_cap_and_operator_changes(self):
        try:
            from gateway.kanban_watchers_dispatcher import _live_caps
            from hermes_cli.config import load_config
        except ImportError:
            self.skipTest("Install Hermes to exercise the native dispatch config reader")
        user_config = self.home / "config.yaml"
        user_config.write_text("kanban: {max_in_progress: 2, review_dispatch: true}\n")
        with patch.dict(os.environ, {"HERMES_HOME": str(self.home), "HERMES_MANAGED_DIR": str(self.directory)},
                        clear=True):
            self.assertEqual(2, _live_caps(load_config)["max_in_progress"])
            self.reduce()
            self.assertEqual(1, _live_caps(load_config)["max_in_progress"])
            self.solo()
            self.now = 310
            self.policy.tick(lambda: True)
            edited = "# operator edit\nkanban: {max_in_progress: 3, max_spawn: 0, review_dispatch: false}\n"
            user_config.write_text(edited)
            self.assertEqual(1, _live_caps(load_config)["max_in_progress"])
            self.assertEqual(0, _live_caps(load_config)["max_spawn"])
            self.assertIs(False, load_config()["kanban"]["review_dispatch"])
            self.now = 610
            self.assertEqual("trial", self.policy.tick(lambda: True)["phase"])
            self.assertEqual(3, _live_caps(load_config)["max_in_progress"])
            self.assertEqual(0, _live_caps(load_config)["max_spawn"])
            self.assertEqual(edited, user_config.read_text())


if __name__ == "__main__":
    unittest.main()
