from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import install


class PrerequisiteTest(unittest.TestCase):
    def check(self, *, commands=(), modules=()):
        env = {"PATH": "/test/bin"}
        with patch.object(install, "environment", return_value=env), \
                patch.object(install.shutil, "which", side_effect=lambda name, **_: None if name in commands else name), \
                patch.object(install.importlib.util, "find_spec",
                             side_effect=lambda name: None if name in modules else object()), \
                patch.object(install, "probe", return_value="codex-cli 0.172.0") as probe:
            if commands or modules:
                with self.assertRaises(RuntimeError) as error:
                    install.check_prerequisites(Path("/test/project"))
                probe.assert_not_called()
                return str(error.exception)
            self.assertEqual(env, install.check_prerequisites(Path("/test/project")))
            self.assertEqual(2, probe.call_count)

    def test_missing_hermes_and_ensurepip_explain_both_repairs(self):
        message = self.check(commands=("hermes",), modules=("ensurepip",))
        self.assertIn("Missing prerequisites: hermes, Python venv", message)
        self.assertIn("curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash -s -- --non-interactive", message)
        self.assertIn("PATH", message)
        self.assertIn("Open a new terminal", message)
        self.assertIn(f"Python {sys.executable} is missing: ensurepip", message)
        self.assertIn("sudo apt install python3-venv", message)
        self.assertIn("Installing pip alone is insufficient", message)

    def test_python_repair_does_not_suggest_reinstalling_available_hermes(self):
        for modules in (("venv",), ("ensurepip",), ("venv", "ensurepip")):
            with self.subTest(modules=modules):
                message = self.check(modules=modules)
                self.assertIn(f"is missing: {', '.join(modules)}", message)
                self.assertNotIn("curl -fsSL", message)

    def test_missing_hermes_does_not_suggest_unnecessary_system_packages(self):
        message = self.check(commands=("hermes",))
        self.assertNotIn("sudo apt", message)

    def test_other_missing_commands_link_to_prerequisites(self):
        message = self.check(commands=("codex",))
        self.assertIn("Missing prerequisites: codex", message)
        self.assertIn("INSTALLATION.md#1-prerequisites", message)
        self.assertNotIn("curl -fsSL", message)

    def test_available_prerequisites_still_probe_runtime_versions(self):
        self.check()


if __name__ == "__main__":
    unittest.main()
