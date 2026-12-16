# Copyright (c) 2026

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import hermes_dashboard
import install
import runtime_packages
import workprompts


TEMPLATE = Path(__file__).resolve().parents[2]


class ExternalLayoutTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.parent = Path(temp.name).resolve()
        self.template = self.parent / "template checkout"
        self.template.mkdir()
        self.home = self.parent / ".hermes-local"
        self.workflow = self.parent / ".hermes-kanban-project-workflow"
        self.policy = {"board": "example"}

    def initialize_external(self):
        workprompts.register(self.home, workprompts.initialize(self.workflow))
        (self.workflow / "board.yaml").write_text("board: example\n")
        self.install_workflow_python()

    def install_workflow_python(self):
        python = self.home / "workflow-venv" / "bin" / "python"
        python.parent.mkdir(parents=True, exist_ok=True)
        python.write_text('#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' "$@"\n')
        python.chmod(0o700)

    def test_dashboard_defaults_and_shell_select_the_same_external_deployment(self):
        self.initialize_external()
        self.copy_shell_launch_files()
        env = {"PATH": os.environ.get("PATH", os.defpath), "HERMES_DASHBOARD_AUTOSTART": "0"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual((self.parent, self.home), hermes_dashboard.dashboard_context(self.template))
            log = self.home / "cache" / "dashboard.log"
            popen = Mock()
            popen.return_value.wait.side_effect = subprocess.TimeoutExpired("hermes", 1)
            process = SimpleNamespace(Popen=popen, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT,
                                      TimeoutExpired=subprocess.TimeoutExpired)
            with patch.object(hermes_dashboard, "dashboard_running", return_value=False), \
                    patch.object(hermes_dashboard, "subprocess", process):
                hermes_dashboard.start_dashboard(self.parent, self.home, 9120, log)
            self.assertEqual(self.parent, popen.call_args.kwargs["cwd"])
            argv = popen.call_args.args[0]
            self.assertEqual("9120", argv[argv.index("--serve") + 1])
            spawned = popen.call_args.kwargs["env"]
            self.assertEqual(str(self.home), spawned["HERMES_HOME"])
            self.assertEqual(str(self.workflow), spawned["HERMES_DASHBOARD_FILES_ROOT"])
            self.assertEqual(self.policy["board"], spawned["HERMES_KANBAN_BOARD"])
        bootstrap_bin = self.parent / "bootstrap bin"
        bootstrap_bin.mkdir()
        python3 = bootstrap_bin / "python3"
        python3.write_text(
            '#!/bin/sh\n'
            'if [ "${2-}" = --board ]; then echo "Unexpected board lookup through PATH" >&2; exit 99; fi\n'
            f'exec {shlex.quote(sys.executable)} "$@"\n'
        )
        python3.chmod(0o700)
        env["PATH"] = f"{bootstrap_bin}{os.pathsep}{env['PATH']}"
        shell = subprocess.run(
            ["bash", "-ec", 'source "$1"; printf "%s\\n" "$HERMES_KANBAN_HOME" "$HERMES_DASHBOARD_FILES_ROOT" '
             '"$CODEX_HOME" "$HERMES_KANBAN_BOARD"', "test-shell", str(self.template / ".hermes-env.sh")],
            env=env, text=True, capture_output=True, check=True,
        )
        self.assertEqual([str(self.home), str(self.workflow), str(self.home / "codex"), self.policy["board"]],
                         shell.stdout.splitlines())
        runtime = self.home / "kanban-workflow" / "worker.py"
        runtime.write_text('import os, sys\nprint(os.environ["HERMES_KANBAN_BOARD"], *sys.argv, sep="\\n")\n')
        session = subprocess.run(
            [str(self.template / "workflow" / "session.sh"), "developer", "t_123"],
            env=env, text=True, capture_output=True, check=True,
        )
        self.assertEqual([self.policy["board"], str(runtime), "connect", "developer", "t_123"], session.stdout.splitlines())

    def test_installed_launchers_report_missing_workflow_python(self):
        self.initialize_external()
        self.copy_shell_launch_files()
        python = self.home / "workflow-venv" / "bin" / "python"
        python.unlink()
        for argv in (
            ["bash", "-ec", 'source "$1"', "test-shell", str(self.template / ".hermes-env.sh")],
            [str(self.template / "env.sh"), "--deployment-root", str(self.parent)],
            [str(self.template / "workflow" / "session.sh"), "developer", "t_123"],
        ):
            with self.subTest(argv=argv):
                result = subprocess.run(argv, env={"PATH": os.environ.get("PATH", os.defpath),
                                                  "TMPDIR": str(self.parent)},
                                        text=True, capture_output=True)
                self.assertEqual(1, result.returncode)
                self.assertTrue(str(python) in result.stderr or "Initialize a Hermes Kanban deployment" in result.stderr)

    def copy_shell_launch_files(self):
        for source in ("env.sh", ".hermes-env.sh", "scripts/deployment.py", "scripts/project_policy.py",
                       "scripts/workprompts.py", "scripts/profile_names.py",
                       "scripts/hermes_dashboard.py", "workflow/session.sh"):
            destination = self.template / source
            destination.parent.mkdir(exist_ok=True, parents=True)
            shutil.copy(TEMPLATE / source, destination)

    def test_quota_launcher_uses_the_bound_deployment_outside_its_shell(self):
        self.initialize_external()
        proxy = self.home / "kanban-workflow" / "code" / "proxy_cron.py"
        proxy.parent.mkdir(exist_ok=True)
        proxy.write_text("import sys\nprint(' '.join(sys.argv[1:]))\n")
        script = self.home / "kanban-workflow/quota.sh"
        shutil.copy(TEMPLATE / script.name, script)
        with patch.object(install, "TEMPLATE", self.template):
            launcher = install.install_root_launcher(self.home, script="quota.sh")

        env = {**os.environ, "HERMES_HOME": str(self.home.parent / "another deployment"),
               "HERMES_KANBAN_HOME": str(self.home.parent / "another deployment")}
        result = subprocess.run([str(launcher)], cwd=self.parent, env=env, text=True, capture_output=True, check=True)
        self.assertEqual("--quota-text\n", result.stdout)

    def test_root_session_uses_bound_runtime_board_and_explicit_python(self):
        self.initialize_external()
        self.copy_shell_launch_files()
        script = self.template / "workflow" / "session.sh"
        runtime = self.home / "kanban-workflow" / "worker.py"
        runtime.touch()
        (self.home / "bin").mkdir()
        other = self.parent / "stale deployment" / ".hermes-local"
        other_bin = other / "bin"
        other_bin.mkdir(parents=True)
        (other_bin / "python3").write_text("#!/bin/sh\nexit 99\n")
        (other_bin / "python3").chmod(0o700)
        python = self.parent / "test python"
        python.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$HERMES_HOME" "$HERMES_KANBAN_HOME" '
            '"$CODEX_HOME" "${HERMES_KANBAN_BOARD:-unset}" '
            '"${HERMES_KANBAN_DB:-unset}" "${HERMES_KANBAN_TASK:-unset}" "$PATH" "$@"\n'
        )
        python.chmod(0o700)
        env = {"PATH": f"{other_bin}:{os.environ.get('PATH', os.defpath)}", "HERMES_WORKFLOW_PYTHON": str(python),
               "HERMES_HOME": str(other), "HERMES_KANBAN_HOME": str(other), "HERMES_KANBAN_WORKSPACE": str(other.parent),
               "CODEX_HOME": str(other / "codex"), "HERMES_KANBAN_BOARD": "wrong-board",
               "HERMES_KANBAN_DB": str(other / "wrong.db"), "HERMES_KANBAN_TASK": "t_999"}
        for args in ([], ["--board", "custom"], ["--board=custom", "--take"]):
            with self.subTest(args=args):
                session = subprocess.run(
                    [str(script), "--deployment-root", str(self.parent), "developer", "t_123", *args],
                    env=env, text=True, capture_output=True, check=True,
                )
                home, workflow_home, codex, board, database, task, path, *forwarded = session.stdout.splitlines()
                self.assertEqual((str(self.home), str(self.home), str(self.home / "codex")),
                                 (home, workflow_home, codex))
                self.assertEqual(self.policy["board"], board)
                self.assertEqual(("unset", "unset"), (database, task))
                self.assertEqual(str(self.home / "bin"), path.split(os.pathsep)[0])
                self.assertNotIn(str(other_bin), path.split(os.pathsep))
                self.assertEqual([str(runtime), "connect", "developer", "t_123", *args], forwarded)

    def test_root_session_help_and_invalid_installation(self):
        self.copy_shell_launch_files()
        script = str(self.template / "workflow" / "session.sh")
        for args, code in (([], 2), (["--deployment-root"], 2), (["--deployment-root", str(self.parent)], 2),
                           (["--help"], 0), (["--deployment-root", str(self.parent), "--help"], 0)):
            with self.subTest(args=args):
                result = subprocess.run([script, *args], text=True, capture_output=True)
                self.assertEqual(code, result.returncode)
                self.assertIn("Usage:", result.stderr if code else result.stdout)
                if len(args) >= 2:
                    output = result.stderr if code else result.stdout
                    self.assertIn("Usage: ./session.sh <worker> <card-id> [--board <board>] "
                                  "[--take [--force] | --forget-copilot]\n", output)
                    self.assertIn("View the live or saved transcript by default.", output)
        command = [script, "--deployment-root", str(self.parent), "developer", "t_123", "--board", "custom"]
        unbound = subprocess.run(command, text=True, capture_output=True)
        self.assertEqual(1, unbound.returncode)
        self.assertIn("Initialize a Hermes Kanban deployment", unbound.stderr)
    def test_shell_runs_plain_hermes_from_installation_root(self):
        self.initialize_external()
        runtime_packages.deploy(runtime_packages.prepare(TEMPLATE, self.home))
        launcher = install.install_root_launcher(self.home, script="workflow")
        user_home = self.parent / "user home"
        user_home.mkdir()
        hermes = self.home / "bin" / "hermes"
        hermes.parent.mkdir()
        hermes.write_text('#!/bin/sh\nprintf "%s\\n" "$PWD" "$HERMES_HOME" "$HERMES_KANBAN_BOARD" "$@"\n')
        hermes.chmod(0o700)
        for shell in ("/bin/bash", shutil.which("zsh")):
            if shell is None:
                continue
            with self.subTest(shell=shell):
                launch = subprocess.run(
                    [str(launcher), "shell"], input="hermes kanban list\nexit\n",
                    text=True, capture_output=True, check=True,
                    env={"HOME": str(user_home), "SHELL": shell, "TMPDIR": str(self.parent),
                         "PATH": os.environ.get("PATH", os.defpath)},
                )
                self.assertEqual([str(self.parent), str(self.home), "example", "kanban", "list"],
                                 launch.stdout.splitlines())

    def test_root_cli_still_runs_when_dashboard_port_is_unset_or_invalid(self):
        self.initialize_external()
        self.copy_shell_launch_files()
        user_home = self.parent / "user home"
        user_home.mkdir()
        (self.home / "dashboard.env").write_text("HERMES_DASHBOARD_ACCESS=local\n")
        hermes = self.home / "bin" / "hermes"
        hermes.parent.mkdir()
        hermes.write_text('#!/bin/sh\nprintf "%s\\n" "$HERMES_HOME"\n')
        hermes.chmod(0o700)
        for port in (None, "invalid"):
            with self.subTest(port=port):
                env = {"HOME": str(user_home), "SHELL": "/bin/bash", "TMPDIR": str(self.parent),
                       "PATH": os.environ.get("PATH", os.defpath)}
                if port is not None:
                    env["HERMES_DASHBOARD_PORT"] = port
                launch = subprocess.run(
                    ["bash", str(self.template / "env.sh"), "--deployment-root", str(self.parent)],
                    input="hermes\nexit\n", text=True, capture_output=True, check=True, env=env,
                )
                self.assertEqual([str(self.home)], launch.stdout.splitlines())
                self.assertNotIn("/kanban", launch.stderr)
                if port is not None:
                    self.assertIn("HERMES_DASHBOARD_PORT must be an integer", launch.stderr)
                else:
                    self.assertNotIn("Hermes dashboard", launch.stderr)

    def test_deployment_root_shell_refuses_unbound_or_wrong_parent(self):
        self.copy_shell_launch_files()
        script = str(self.template / "env.sh")
        unbound = subprocess.run(
            ["bash", script, "--deployment-root", str(self.parent)], text=True, capture_output=True,
        )
        self.assertNotEqual(0, unbound.returncode)
        self.assertIn("Initialize a Hermes Kanban deployment", unbound.stderr)
        self.assertFalse(self.home.exists())
        self.workflow.mkdir()
        wrong_root = subprocess.run(
            ["bash", script, "--deployment-root", str(self.workflow)], text=True, capture_output=True,
        )
        self.assertNotEqual(0, wrong_root.returncode)
        self.assertIn("Initialize a Hermes Kanban deployment", wrong_root.stderr)

    def test_explicit_project_shell_clears_another_runtime_environment(self):
        self.initialize_external()
        other = self.parent / "other" / ".hermes-local"
        env = {
            "PATH": f"/usr/bin:{other / 'bin'}:{os.environ.get('PATH', os.defpath)}",
            "HERMES_KANBAN_HOME": str(other), "HERMES_KANBAN_DB": str(other / "kanban.db"),
            "HERMES_KANBAN_BOARD": "other", "HERMES_DASHBOARD_PORT": "9421",
            "HERMES_DASHBOARD_AUTOSTART": "0", "HERMES_KANBAN_SHELL_ROOT": str(self.parent),
        }
        shell = subprocess.run(
            ["bash", "-ec", 'source "$1"; printf "%s\n" "$PATH" '
             '"${HERMES_KANBAN_DB:-cleared}" "$HERMES_KANBAN_BOARD" "${HERMES_DASHBOARD_PORT:-cleared}"',
             "test-shell", str(TEMPLATE / ".hermes-env.sh")],
            env=env, text=True, capture_output=True, check=True,
        )
        path, database, board, dashboard_port = shell.stdout.splitlines()
        self.assertNotIn(str(other / "bin"), path.split(os.pathsep))
        self.assertEqual(("cleared", self.policy["board"], "9421"), (database, board, dashboard_port))
