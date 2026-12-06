# Copyright (c) 2026

import json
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
import project
from test_project import checkout, git, MANIFEST


TEMPLATE = Path(__file__).resolve().parents[2]


class ExternalLayoutTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.parent = Path(temp.name).resolve()
        self.workspace = self.parent / "workspace checkout"
        self.template = self.parent / "template checkout"
        self.template.mkdir()
        self.home = self.parent / ".hermes-local"
        checkout(self.workspace, MANIFEST["workspace"]["url"])
        self.policy = {**MANIFEST, "repositories": []}
        (self.workspace / ".gitignore").write_text("/.worktrees/\n")
        (self.workspace / project.MANIFEST_FILE).write_text(json.dumps(self.policy))
        (self.workspace / "AGENTS.md").write_text("Approved policy.\n")
        git(self.workspace, "add", ".")
        git(self.workspace, "commit", "-m", "Approve project")
        git(self.workspace, "update-ref", "refs/remotes/origin/main", "HEAD")

    def initialize_external(self):
        self.assertEqual(self.home, project.deployment_home(self.workspace, external=True))
        project.validate_workspace(self.workspace, self.policy, home=self.home)
        with project.installation_lock(self.workspace, external=True) as home:
            project.bind_workspace(self.workspace, home)
        (self.home / project.PROJECT_REF_FILE).write_text("refs/remotes/origin/main\n")
        (self.home / project.PROJECT_SOURCE_FILE).write_text(MANIFEST["workspace"]["url"] + "\n")
        self.install_workflow_python()

    def install_workflow_python(self):
        python = self.home / "workflow-venv" / "bin" / "python"
        python.parent.mkdir(parents=True, exist_ok=True)
        python.write_text('#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' "$@"\n')
        python.chmod(0o700)

    def test_external_workspace_is_bound_and_other_siblings_cannot_claim_runtime(self):
        self.initialize_external()
        other = self.parent / "another workspace"
        other.mkdir()
        self.assertEqual(self.home, project.deployment_home(self.workspace))
        self.assertEqual(self.workspace, project.workspace_from_home(self.home))
        self.assertEqual(self.workspace, project.default_workspace(self.template))
        self.assertEqual(str(self.home), project.environment(self.workspace)["HERMES_HOME"])
        self.assertEqual(str(self.workspace), project.environment(self.workspace)["HERMES_KANBAN_WORKSPACE"])
        self.assertEqual(self.policy, project.load_manifest(self.workspace))
        self.assertEqual(other / ".hermes-local", project.deployment_home(other))
        with self.assertRaisesRegex(ValueError, "already bound"):
            project.deployment_home(other, external=True)
        self.assertFalse((self.workspace / ".hermes-local").exists())
        self.assertFalse((other / ".hermes-local").exists())

    def test_legacy_home_is_preserved_and_unbound_sibling_state_is_never_adopted(self):
        local = self.workspace / ".hermes-local"
        local.mkdir()
        self.home.mkdir()
        (self.home / "state.db").write_text("unbound external state")
        self.assertEqual(local, project.deployment_home(self.workspace, external=True))
        self.assertEqual(self.workspace, project.workspace_from_home(local))
        with self.assertRaisesRegex(ValueError, "unbound deployment"):
            project.deployment_home(self.template, external=True)
        self.assertFalse((self.home / project.WORKSPACE_ROOT_FILE).exists())

    @unittest.skipUnless(os.environ.get("TEST_HERMES_PROJECT_CLI") == "1", "requires installed Hermes CLI")
    def test_native_card_uses_the_bound_workspace_and_external_board(self):
        self.initialize_external()
        (self.home / "config.yaml").write_text("security:\n  allow_lazy_installs: false\n")
        project_id = project.register(self.workspace, self.policy)
        self.assertEqual(project_id, project.verify_registration(self.workspace, self.policy))
        card = json.loads(project.hermes(
            self.workspace, "kanban", "--board", self.policy["board"], "create",
            "--json", "--triage", "--assignee", "coordinator", "Verify external project linkage",
            profile=project.project_profile(self.workspace, self.policy["board"]), capture=True,
        ))
        self.assertEqual(project_id, card["project_id"])
        self.assertEqual(self.workspace / ".worktrees" / card["id"], Path(card["workspace_path"]))
        self.assertTrue((self.home / "kanban" / "boards" / self.policy["board"] / "kanban.db").is_file())
        self.assertFalse((self.workspace / ".hermes-local").exists())

    def setup_plain_workspace(self, name="Plain Git Repository"):
        workspace = self.parent / name
        checkout(workspace, "example/plain")
        git(workspace, "remote", "remove", "origin")
        (workspace / "AGENTS.md").write_text("# Repository guide\n\nRun the ordinary project tests.\n")
        git(workspace, "add", "AGENTS.md")
        git(workspace, "commit", "-m", "Document repository workflow")
        (workspace / "local-note.txt").write_text("Preserve local work.\n")
        with project.installation_lock(workspace, external=True) as home:
            project.bind_workspace(workspace, home)
        self.install_workflow_python()
        return workspace

    def test_plain_repository_registers_and_sets_board_without_manifest_or_ignore_file(self):
        workspace = self.setup_plain_workspace()
        expected = {"name": workspace.name, "slug": "plain-git-repository", "board": "default"}
        before = git(workspace, "status", "--porcelain")
        with patch.object(project, "register", return_value="p_plain") as register, \
                patch.object(project, "verify_registration", return_value="p_plain") as verify:
            self.assertEqual("p_plain", project.register_workspace(workspace))
            self.assertEqual("p_plain", project.verify_workspace_registration(workspace))
            register.assert_called_once_with(workspace, expected)
            verify.assert_called_once_with(workspace, expected)
        self.assertEqual(expected, project.plain_workspace(workspace))
        self.assertEqual("default", project.configured_board(workspace))
        self.assertEqual(before, git(workspace, "status", "--porcelain"))
        self.assertEqual("", git(workspace, "remote"))
        for path in (".gitignore", ".worktrees", project.MANIFEST_FILE):
            self.assertFalse((workspace / path).exists())
        self.assertFalse((self.home / project.PROJECT_REF_FILE).exists())

        self.copy_shell_launch_files()
        user_home = self.parent / "user home"
        user_home.mkdir()
        env = {"HOME": str(user_home), "SHELL": "/bin/bash", "PATH": os.environ.get("PATH", os.defpath)}
        launch = subprocess.run(
            ["bash", str(self.template / "env.sh"), "--deployment-root", str(self.parent)],
            input='printf "%s\\n" "$PWD" "$HERMES_KANBAN_WORKSPACE" "$HERMES_KANBAN_BOARD"; exit\n',
            env=env, text=True, capture_output=True, check=True,
        )
        self.assertEqual([str(self.parent), str(workspace), "default"], launch.stdout.splitlines())

    @unittest.skipUnless(os.environ.get("TEST_HERMES_PROJECT_CLI") == "1", "requires installed Hermes CLI")
    def test_native_plain_board_uses_repository_for_worktree_card(self):
        workspace = self.setup_plain_workspace(project.WORKSPACE_NAME)
        git(workspace, "remote", "add", "origin", "git@github.com:example/Widget.git")
        (self.home / "config.yaml").write_text("security:\n  allow_lazy_installs: false\n")
        project_id = project.register_workspace(workspace)
        self.assertEqual("Widget", project.plain_workspace(workspace)["name"])
        self.assertEqual(project_id, project.verify_workspace_registration(workspace))
        card = json.loads(project.hermes(
            workspace, "kanban", "--board", "default", "create", "--json", "--triage",
            "--assignee", "coordinator", "Verify plain worktree",
            profile=project.project_profile(workspace, "default"), capture=True,
        ))
        self.assertEqual(project_id, card["project_id"])
        worktree = workspace / ".worktrees" / card["id"]
        self.assertEqual(worktree, Path(card["workspace_path"]))
        if native_python := os.environ.get("TEST_HERMES_NATIVE_PYTHON"):
            # Optional dependency interpreter for exercising Hermes's dispatcher resolver without starting a worker.
            resolve = """import os
import sys
if source := os.environ.get("TEST_HERMES_NATIVE_SOURCE"):
    sys.path.insert(0, source)
from hermes_cli.kanban_db import get_task
from hermes_cli.kanban_db_connect import connect_closing
from hermes_cli.kanban_db_workspace import resolve_workspace
with connect_closing(board="default") as db:
    task = get_task(db, sys.argv[1])
    print(resolve_workspace(task, board="default"))
"""
            resolved = subprocess.run(
                [native_python, "-I", "-B", "-c", resolve, card["id"]], env=project.environment(workspace),
                cwd=workspace, text=True, capture_output=True,
            )
            self.assertEqual(0, resolved.returncode, resolved.stderr)
            self.assertEqual(worktree, Path(resolved.stdout.strip()))
            self.assertEqual((workspace / "AGENTS.md").read_bytes(), (worktree / "AGENTS.md").read_bytes())
            source_git = git(workspace, "rev-parse", "--path-format=absolute", "--git-common-dir")
            self.assertEqual(source_git, git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir"))
            self.assertEqual(card["branch_name"], git(worktree, "branch", "--show-current"))
            for path in ("local-note.txt", ".gitignore", project.MANIFEST_FILE):
                self.assertFalse((worktree / path).exists())
            self.assertEqual("", git(worktree, "remote"))
        self.assertFalse((workspace / ".gitignore").exists())
        self.assertFalse((workspace / project.MANIFEST_FILE).exists())

    def test_dashboard_defaults_and_shell_select_the_same_external_deployment(self):
        self.initialize_external()
        self.copy_shell_launch_files()
        env = {"PATH": os.environ.get("PATH", os.defpath), "HERMES_DASHBOARD_AUTOSTART": "0"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual((self.workspace, self.home), hermes_dashboard.dashboard_context(self.template))
            log = self.home / "cache" / "dashboard.log"
            popen = Mock()
            popen.return_value.wait.side_effect = subprocess.TimeoutExpired("hermes", 1)
            process = SimpleNamespace(Popen=popen, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT,
                                      TimeoutExpired=subprocess.TimeoutExpired)
            with patch.object(hermes_dashboard, "dashboard_running", return_value=False), \
                    patch.object(hermes_dashboard, "subprocess", process):
                hermes_dashboard.start_dashboard(self.workspace, self.home, 9120, log)
            self.assertEqual(self.workspace, popen.call_args.kwargs["cwd"])
            argv = popen.call_args.args[0]
            self.assertEqual("9120", argv[argv.index("--port") + 1])
            spawned = popen.call_args.kwargs["env"]
            self.assertEqual(str(self.home), spawned["HERMES_HOME"])
            self.assertEqual(str(self.workspace), spawned["HERMES_DASHBOARD_FILES_ROOT"])
            self.assertEqual(self.policy["board"], spawned["HERMES_KANBAN_BOARD"])
        with patch.dict(os.environ, {**env, "HERMES_KANBAN_HOME": str(self.home)}, clear=True):
            with self.assertRaisesRegex(ValueError, "is bound to"):
                hermes_dashboard.dashboard_context(self.template, self.template)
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
            ["bash", "-ec", 'source "$1"; printf "%s\\n" "$HERMES_KANBAN_HOME" "$HERMES_KANBAN_WORKSPACE" '
             '"$CODEX_HOME" "$HERMES_KANBAN_BOARD"', "test-shell", str(self.template / ".hermes-env.sh")],
            env=env, text=True, capture_output=True, check=True,
        )
        self.assertEqual([str(self.home), str(self.workspace), str(self.home / "codex"), self.policy["board"]],
                         shell.stdout.splitlines())
        runtime = self.home / "kanban-workflow" / "codex_runner.py"
        runtime.write_text('import os, sys\nprint(os.environ["HERMES_KANBAN_BOARD"], *sys.argv, sep="\\n")\n')
        session = subprocess.run(
            [str(self.template / "workflow" / "session.sh"), "t_123"],
            env=env, text=True, capture_output=True, check=True,
        )
        self.assertEqual([self.policy["board"], str(runtime), "connect", "t_123"], session.stdout.splitlines())

    def test_uninstalled_shell_uses_bootstrap_python(self):
        self.copy_shell_launch_files()
        bootstrap_bin = self.parent / "bootstrap bin"
        bootstrap_bin.mkdir()
        log = self.parent / "bootstrap calls"
        python3 = bootstrap_bin / "python3"
        python3.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "$2" >> {shlex.quote(str(log))}\n'
            f'exec {shlex.quote(sys.executable)} "$@"\n'
        )
        python3.chmod(0o700)
        env = {"PATH": f"{bootstrap_bin}{os.pathsep}{os.environ.get('PATH', os.defpath)}"}
        shell = subprocess.run(
            ["bash", "-ec", 'source "$1"; printf "%s\\n" "$HERMES_KANBAN_HOME" "${HERMES_KANBAN_BOARD-unset}"',
             "test-shell", str(self.template / ".hermes-env.sh")],
            env=env, text=True, capture_output=True, check=True,
        )
        self.assertEqual([str(self.template / ".hermes-local"), "unset"], shell.stdout.splitlines())
        self.assertEqual(["--default-workspace", "--home", "--board"], log.read_text().splitlines())
        self.assertFalse((self.template / ".hermes-local").exists())

    def test_installed_launchers_report_missing_workflow_python(self):
        self.initialize_external()
        self.copy_shell_launch_files()
        python = self.home / "workflow-venv" / "bin" / "python"
        python.unlink()
        for argv in (
            ["bash", "-ec", 'source "$1"', "test-shell", str(self.template / ".hermes-env.sh")],
            [str(self.template / "env.sh"), "--deployment-root", str(self.parent)],
            [str(self.template / "workflow" / "session.sh"), "t_123"],
        ):
            with self.subTest(argv=argv):
                result = subprocess.run(argv, env={"PATH": os.environ.get("PATH", os.defpath)},
                                        text=True, capture_output=True)
                self.assertEqual(1, result.returncode)
                self.assertIn(str(python), result.stderr)
                self.assertIn("Run ./install.sh init", result.stderr)

    def copy_shell_launch_files(self):
        for source in ("env.sh", ".hermes-env.sh", "scripts/project.py", "scripts/profile_names.py",
                       "scripts/hermes_dashboard.py", "workflow/session.sh"):
            destination = self.template / source
            destination.parent.mkdir(exist_ok=True, parents=True)
            shutil.copy(TEMPLATE / source, destination)

    def test_quota_launcher_uses_the_bound_deployment_outside_its_shell(self):
        self.initialize_external()
        proxy = self.home / "kanban-workflow" / "code" / "proxy_cron.py"
        proxy.parent.mkdir()
        proxy.write_text("import sys\nprint(' '.join(sys.argv[1:]))\n")
        script = self.template / "quota.sh"
        shutil.copy(TEMPLATE / script.name, script)
        with patch.object(install, "TEMPLATE", self.template):
            launcher = install.install_root_launcher(self.workspace, self.home, script="quota.sh")

        env = {**os.environ, "HERMES_HOME": str(self.home.parent / "another deployment"),
               "HERMES_KANBAN_HOME": str(self.home.parent / "another deployment")}
        result = subprocess.run([str(launcher)], cwd=self.workspace, env=env, text=True, capture_output=True, check=True)
        self.assertEqual("--quota-text\n", result.stdout)

    def test_root_session_uses_bound_runtime_board_and_explicit_python(self):
        self.initialize_external()
        self.copy_shell_launch_files()
        script = self.template / "workflow" / "session.sh"
        runtime = self.home / "kanban-workflow" / "codex_runner.py"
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
            '"$HERMES_KANBAN_WORKSPACE" "$CODEX_HOME" "${HERMES_KANBAN_BOARD:-unset}" '
            '"${HERMES_KANBAN_DB:-unset}" "${HERMES_KANBAN_TASK:-unset}" "$PATH" "$@"\n'
        )
        python.chmod(0o700)
        env = {"PATH": f"{other_bin}:{os.environ.get('PATH', os.defpath)}", "HERMES_WORKFLOW_PYTHON": str(python),
               "HERMES_HOME": str(other), "HERMES_KANBAN_HOME": str(other), "HERMES_KANBAN_WORKSPACE": str(other.parent),
               "CODEX_HOME": str(other / "codex"), "HERMES_KANBAN_BOARD": "wrong-board",
               "HERMES_KANBAN_DB": str(other / "wrong.db"), "HERMES_KANBAN_TASK": "t_999"}
        for args in ([], ["--board", "custom"], ["--board=custom"]):
            with self.subTest(args=args):
                session = subprocess.run(
                    [str(script), "--deployment-root", str(self.parent), "t_123", *args],
                    env=env, text=True, capture_output=True, check=True,
                )
                home, workflow_home, workspace, codex, board, database, task, path, *forwarded = session.stdout.splitlines()
                self.assertEqual((str(self.home), str(self.home), str(self.workspace), str(self.home / "codex")),
                                 (home, workflow_home, workspace, codex))
                self.assertEqual("unset" if args else self.policy["board"], board)
                self.assertEqual(("unset", "unset"), (database, task))
                self.assertEqual(str(self.home / "bin"), path.split(os.pathsep)[0])
                self.assertNotIn(str(other_bin), path.split(os.pathsep))
                self.assertEqual([str(runtime), "connect", "t_123", *args], forwarded)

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
                    self.assertEqual("Usage: ./session.sh <card-id> [--board <board>]\n",
                                     result.stderr if code else result.stdout)
        command = [script, "--deployment-root", str(self.parent), "t_123", "--board", "custom"]
        unbound = subprocess.run(command, text=True, capture_output=True)
        self.assertEqual(1, unbound.returncode)
        self.assertIn("Initialize a Hermes project deployment", unbound.stderr)
        self.initialize_external()
        self.workspace.rename(self.parent / "moved workspace")
        missing = subprocess.run(command, text=True, capture_output=True)
        self.assertEqual(1, missing.returncode)
        self.assertIn("workspace bound", missing.stderr)

    def test_interactive_shell_runs_plain_hermes_from_root_or_workspace(self):
        self.initialize_external()
        separate_parent = self.parent / "separate template access"
        separate_parent.mkdir()
        self.template.rename(separate_parent / self.template.name)
        self.template = separate_parent / self.template.name
        self.copy_shell_launch_files()
        user_home = self.parent / "user home"
        user_home.mkdir()
        (self.home / "dashboard.env").write_text("HERMES_DASHBOARD_ACCESS=local\nHERMES_DASHBOARD_PORT=9129\n")
        legacy = self.template / ".hermes-local"
        for runtime in (self.home, legacy):
            hermes = runtime / "bin" / "hermes"
            hermes.parent.mkdir(parents=True)
            hermes.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$PWD" "$HERMES_HOME" "$HERMES_KANBAN_HOME" '
                '"$HERMES_KANBAN_WORKSPACE" "$HERMES_DASHBOARD_FILES_ROOT" '
                '"$CODEX_HOME" "${HERMES_KANBAN_BOARD:-default}" "$@"\n'
            )
            hermes.chmod(0o700)

        cases = [
            (["--deployment-root", str(self.parent)], self.parent, self.home, self.workspace, self.policy["board"]),
            ([str(self.workspace)], self.workspace, self.home, self.workspace, self.policy["board"]),
            ([], self.template, legacy, self.template, "default"),
        ]
        for shell in ("/bin/bash", shutil.which("zsh")):
            if shell is None:
                continue
            for arguments, cwd, runtime, workspace, board in cases:
                with self.subTest(shell=shell, arguments=arguments):
                    env = {"HOME": str(user_home), "SHELL": shell, "PATH": os.environ.get("PATH", os.defpath),
                           "HERMES_DASHBOARD_AUTOSTART": "0"}
                    if runtime == self.home:
                        env["HERMES_DASHBOARD_PORT"] = "9132"
                    launch = subprocess.run(
                        ["bash", str(self.template / "env.sh"), *arguments],
                        input="hermes kanban list\nexit\n", text=True, capture_output=True, check=True, env=env,
                    )
                    self.assertEqual(
                        [str(cwd), str(runtime), str(runtime), str(workspace), str(workspace),
                         str(runtime / "codex"), board, "kanban", "list"], launch.stdout.splitlines(),
                    )
                    if runtime == self.home:
                        self.assertIn("127.0.0.1:9132/kanban", launch.stderr)
                        self.assertNotIn("127.0.0.1:9129/kanban", launch.stderr)
                    else:
                        self.assertNotIn("dashboard URL", launch.stderr)

    def test_root_cli_still_runs_when_dashboard_port_is_unset_or_invalid(self):
        self.initialize_external()
        self.copy_shell_launch_files()
        user_home = self.parent / "user home"
        user_home.mkdir()
        (self.home / "dashboard.env").write_text("HERMES_DASHBOARD_PORT=9129\n")
        hermes = self.home / "bin" / "hermes"
        hermes.parent.mkdir()
        hermes.write_text('#!/bin/sh\nprintf "%s\\n" "$HERMES_HOME"\n')
        hermes.chmod(0o700)
        for port in (None, "invalid"):
            with self.subTest(port=port):
                env = {"HOME": str(user_home), "SHELL": "/bin/bash", "PATH": os.environ.get("PATH", os.defpath)}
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
        self.assertIn("Initialize a Hermes project deployment", unbound.stderr)
        self.assertFalse(self.home.exists())
        wrong_root = subprocess.run(
            ["bash", script, "--deployment-root", str(self.workspace)], text=True, capture_output=True,
        )
        self.assertNotEqual(0, wrong_root.returncode)
        self.assertIn("Initialize a Hermes project deployment", wrong_root.stderr)

    def test_explicit_project_shell_clears_another_runtime_environment(self):
        self.initialize_external()
        other = self.parent / "other" / ".hermes-local"
        env = {
            "PATH": f"/usr/bin:{other / 'bin'}:{os.environ.get('PATH', os.defpath)}",
            "HERMES_KANBAN_HOME": str(other), "HERMES_KANBAN_DB": str(other / "kanban.db"),
            "HERMES_KANBAN_BOARD": "other", "HERMES_DASHBOARD_PORT": "9421",
            "HERMES_DASHBOARD_AUTOSTART": "0", "HERMES_KANBAN_SHELL_ROOT": str(self.workspace),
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
