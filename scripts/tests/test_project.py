# Copyright (c) 2026

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import install
import deployment
import workprompts


def git(workspace, *args):
    return subprocess.run(
        ["git", "-C", str(workspace), *args], check=True, capture_output=True, text=True,
    ).stdout.strip()


def checkout(path, remote):
    path.mkdir(exist_ok=True)
    git(path, "init", "-b", "main")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "Hermes test")
    git(path, "config", "commit.gpgsign", "false")
    git(path, "config", "core.hooksPath", "/dev/null")
    git(path, "commit", "--allow-empty", "-m", "Create repository")
    git(path, "remote", "add", "origin", remote)


class InstallerWizardTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.template = self.root / ".hermes-kanban-workflow"
        self.template.mkdir()
        template = patch.object(install, "TEMPLATE", self.template)
        template.start()
        self.addCleanup(template.stop)

    def test_setup_requests_only_workflow_repository_and_branch(self):
        args = SimpleNamespace(workflow_repo=None, workflow_branch=None)
        with patch("builtins.input", side_effect=("example/prompts", "")) as prompt, \
                patch.object(install, "acquire_workprompts") as acquire, redirect_stdout(StringIO()):
            checkout_path, branch = install.select_project_workflow(args, self.root, interactive=True)
        self.assertEqual(self.root / ".hermes-kanban-project-workflow", checkout_path)
        self.assertEqual("main", branch)
        self.assertEqual(2, prompt.call_count)
        acquire.assert_called_once_with(checkout_path, "https://github.com/example/prompts.git", "main")

    def test_unattended_blank_workflow_creates_only_local_workflow_checkout(self):
        args = SimpleNamespace(workflow_repo="", workflow_branch="project/experiment")
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}), \
                redirect_stdout(StringIO()):
            repo, branch = install.select_project_workflow(args, self.root, interactive=False)
        self.assertEqual("project/experiment", branch)
        self.assertEqual(branch, git(repo, "branch", "--show-current"))
        self.assertEqual({repo, self.template}, set(self.root.iterdir()))

    def test_initializes_hermes_before_probing_dashboard_and_kanban(self):
        env = {"HERMES_HOME": str(self.root / ".hermes-local")}
        workflow = self.root / ".hermes-kanban-project-workflow"

        def check_features(probe_env):
            initialize.assert_called_once_with(self.root, probe_env)

        with patch.object(install, "check_prerequisites", return_value=env), \
                patch.object(install, "initialize_workflow") as initialize, \
                patch.object(install, "check_hermes_features", side_effect=check_features) as check, \
                patch.object(install, "publish_workprompts", side_effect=RuntimeError("stop after feature checks")):
            with self.assertRaisesRegex(RuntimeError, "stop after feature checks"):
                install.install(self.root, "init", True, workprompts=workflow, workflow_branch="main")
        check.assert_called_once_with(env)

    def test_workspace_flags_are_rejected(self):
        with redirect_stderr(StringIO()) as errors, self.assertRaises(SystemExit) as result:
            install.main(["init", "--workspace-repo", "example/code"])
        self.assertEqual(2, result.exception.code)
        self.assertIn("unrecognized arguments", errors.getvalue())


class GitHubAppWizardTest(unittest.TestCase):
    settings = {"app_id": "123", "slug": "original-app", "repositories": ["example/workspace"]}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        plan = Path(temp.name).resolve()
        self.workspace = plan / "selected project"
        checkout(self.workspace, "example/workspace")
        self.home = plan / deployment.HOME_NAME
        self.host_key = self.home / install.PROJECT_KEY
        self.pem = plan / "local app-key.pem"

    def choose(self, answers, *, current=None, has_key=False, repositories=("example/workspace",)):
        if has_key:
            self.host_key.parent.mkdir(parents=True, exist_ok=True)
            self.host_key.write_text("Existing key fixture")
        out = StringIO()
        with patch.object(install, "read_project_config", return_value=current), \
                patch.object(install, "project_repositories", return_value={
                    "repositories": [{"url": repo} for repo in repositories]
                }), \
                patch.object(install, "configure_github_app", return_value="a" * 40) as save, \
                patch.object(install, "validate_private_key", return_value=self.pem) as validate, \
                patch("builtins.input", side_effect=answers) as prompt, redirect_stdout(out):
            install.select_github_app(self.home)
        return prompt, save, validate, out.getvalue()

    def test_skip_is_safe_default_with_or_without_existing_key(self):
        prompt, save, validate, output = self.choose(("",))
        self.assertIn("[skip]", prompt.call_args.args[0])
        self.assertIn("publication is unavailable", output)
        save.assert_not_called()
        validate.assert_not_called()
        prompt, save, validate, output = self.choose(("",), current=self.settings, has_key=True)
        self.assertIn("[skip]", prompt.call_args.args[0])
        self.assertNotIn("unavailable", output)
        save.assert_not_called()
        validate.assert_not_called()

    def test_valid_existing_config_with_no_key_defaults_to_pem_import_only(self):
        prompt, save, validate, output = self.choose(("", str(self.pem)), current=self.settings)
        self.assertEqual(2, prompt.call_count)
        self.assertIn("[import]", prompt.call_args_list[0].args[0])
        self.assertIn("PEM path", prompt.call_args_list[1].args[0])
        validate.assert_called_once_with(self.pem)
        save.assert_called_once_with(self.home, self.settings, key_path=self.pem, key_only=True)
        self.assertIn("Installed the GitHub App PEM", output)

    def test_deferred_existing_key_import_makes_no_changes(self):
        _, save, validate, output = self.choose(("", ""), current=self.settings)
        save.assert_not_called()
        validate.assert_not_called()
        self.assertIn("publication is unavailable", output)

    def test_configure_keeps_known_app_and_key(self):
        prompt, save, validate, _ = self.choose(("configure", "", "", "", ""),
                                                current=self.settings, has_key=True)
        self.assertIn("[original-app]", prompt.call_args_list[2].args[0])
        self.assertIn("[example/workspace]", prompt.call_args_list[3].args[0])
        self.assertIn("PEM path", prompt.call_args_list[4].args[0])
        save.assert_called_once_with(self.home, self.settings, key_path=None, key_only=False)
        validate.assert_not_called()

    def test_replacing_configured_app_without_its_own_pem_skips_change(self):
        _, save, validate, output = self.choose(("configure", "999", "another-app", "", ""),
                                                 current=self.settings, has_key=True)
        self.assertIn("A different App ID requires its own PEM", output)
        save.assert_not_called()
        validate.assert_not_called()
        self.assertEqual("Existing key fixture", self.host_key.read_text())

    def test_unreadable_config_offers_reconfigure_and_rejects_reuse_of_unknown_app_key(self):
        self.host_key.parent.mkdir(parents=True)
        self.host_key.write_text("Existing key fixture")
        out, err = StringIO(), StringIO()
        with patch.object(install, "read_project_config", side_effect=ValueError("Invalid JSON")), \
                patch.object(install, "configure_github_app") as save, \
                patch.object(install, "project_repositories", return_value={"repositories": [{"url": "example/workspace"}]}), \
                patch("builtins.input", side_effect=("configure", "456", "new-app", "", "")) as prompt, \
                redirect_stdout(out), redirect_stderr(err):
            install.select_github_app(self.home)
        self.assertIn("Invalid JSON", err.getvalue())
        self.assertIn("(create/configure/skip) [skip]", prompt.call_args_list[0].args[0])
        self.assertNotIn("[123]", prompt.call_args_list[1].args[0])
        self.assertIn("requires its own PEM", out.getvalue())
        save.assert_not_called()
        self.assertEqual("Existing key fixture", self.host_key.read_text())

    def test_reconfiguring_same_app_accepts_a_new_pem(self):
        _, save, validate, _ = self.choose(("configure", "", "", "", str(self.pem)),
                                           current=self.settings, has_key=True)
        validate.assert_called_once_with(self.pem)
        save.assert_called_once_with(self.home, self.settings, key_path=self.pem, key_only=False)

    def test_create_guides_browser_steps_and_saves_metadata_when_key_is_deferred(self):
        prompt, save, validate, output = self.choose(("create", "456", "new-app", "", ""), repositories=("example/component-fork", "example/workspace"))
        self.assertIn("[example/component-fork, example/workspace]", prompt.call_args_list[3].args[0])
        self.assertIn("https://github.com/settings/apps/new", output)
        self.assertIn("Contents and Pull requests read/write", output)
        self.assertIn("Turn off the webhook", output)
        self.assertIn("Workflows write only", output)
        self.assertIn("https://github.com/apps/new-app/installations/new", output)
        self.assertIn("publication is unavailable", output)
        validate.assert_not_called()
        save.assert_called_once_with(self.home, {"app_id": "456", "slug": "new-app",
                                                 "repositories": ["example/component-fork", "example/workspace"]},
                                     key_path=None, key_only=False)

    def test_app_setup_suggests_configured_repositories(self):
        prompt, save, _, _ = self.choose(("configure", "456", "new-app", "", ""))
        self.assertIn("[example/workspace]", prompt.call_args_list[3].args[0])
        save.assert_called_once()


class DashboardSetupTest(unittest.TestCase):
    def test_dashboard_port_retries_invalid_and_occupied_ports(self):
        settings = {}
        home = Path("/installation/.hermes-local")
        occupied = install.DashboardPortInUse("127.0.0.1:9119 is in use.")
        errors = StringIO()
        with patch("builtins.input", side_effect=("65536", "9119", "9121")) as prompt, \
                patch.object(install, "dashboard_running", side_effect=(occupied, False)) as probe, \
                redirect_stderr(errors):
            install.select_dashboard_port(settings, home)
        self.assertIn("Enter for CLI-only", prompt.call_args.args[0])
        self.assertEqual({"HERMES_DASHBOARD_PORT": "9121"}, settings)
        self.assertEqual([(home, 9119), (home, 9121)], [call.args for call in probe.call_args_list])
        self.assertIn("Port must be an integer", errors.getvalue())
        self.assertIn("9119 is in use", errors.getvalue())

    def test_dashboard_port_can_be_declined_kept_or_cleared(self):
        home = Path("/installation/.hermes-local")
        cases = (({}, "", {}, 0),
                 ({"HERMES_DASHBOARD_PORT": "9121"}, "", {"HERMES_DASHBOARD_PORT": "9121"}, 1),
                 ({"HERMES_DASHBOARD_PORT": "9121"}, "off", {}, 0))
        for settings, answer, expected, probe_count in cases:
            with self.subTest(answer=answer, expected=expected):
                with patch("builtins.input", return_value=answer), \
                        patch.object(install, "dashboard_running", return_value=True) as probe:
                    install.select_dashboard_port(settings, home)
                self.assertEqual(expected, settings)
                self.assertEqual(probe_count, probe.call_count)

    def test_prompts_for_ssh_with_an_optional_client_forwarding_port(self):
        for forwarded in ("", "9124"):
            with self.subTest(forwarded=forwarded):
                settings = {}
                with patch.object(install, "ssh_defaults", return_value=("hermes.example.com", 2222, "operator")):
                    with patch("builtins.input", side_effect=("ssh", "", "", "", forwarded)) as prompts:
                        install.select_dashboard(settings)
                self.assertEqual(5, prompts.call_count)
                self.assertIn("Forwarded port on your client (optional)", prompts.call_args.args[0])
                self.assertEqual("ssh", settings["HERMES_DASHBOARD_ACCESS"])
                self.assertEqual("hermes.example.com", settings["HERMES_DASHBOARD_SSH_HOST"])
                self.assertEqual("operator", settings["HERMES_DASHBOARD_SSH_USER"])
                self.assertEqual("2222", settings["HERMES_DASHBOARD_SSH_PORT"])
                self.assertEqual(forwarded, settings.get("HERMES_DASHBOARD_FORWARD_PORT", ""))
                self.assertNotIn("HERMES_DASHBOARD_PORT", settings)


class InstallRootLauncherTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "Install Root"
        self.template = self.root / ".hermes-kanban-workflow"
        self.workspace = self.root / "Project Workspace"
        self.home = self.root / deployment.HOME_NAME
        self.launcher = self.root / "env.sh"
        self.update_launcher = self.root / "update.sh"
        self.session_launcher = self.root / "session.sh"
        self.quota_launcher = self.root / "quota.sh"
        self.template.mkdir(parents=True)
        self.workspace.mkdir()
        template_env = self.template / "env.sh"
        template_env.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$@\"\n")
        template_env.chmod(0o755)
        template_update = self.template / "update.sh"
        template_update.write_text("#!/usr/bin/env bash\nprintf '%s\\n' 'template update' \"$@\"\n")
        template_update.chmod(0o755)
        template_session = self.template / "workflow" / "session.sh"
        template_session.parent.mkdir()
        template_session.write_text("#!/usr/bin/env bash\nprintf '%s\\n' 'template session' \"$@\"\n")
        template_session.chmod(0o755)
        template_patch = patch.object(install, "TEMPLATE", self.template)
        template_patch.start()
        self.addCleanup(template_patch.stop)

    def test_launcher_dispatches_root_mode_and_is_idempotent(self):
        self.assertEqual(self.launcher, install.install_root_launcher(self.home))
        before = self.launcher.stat()
        self.assertIn(b'"$root"/.hermes-kanban-workflow/env.sh', self.launcher.read_bytes())
        self.assertEqual(b"", self.launcher.read_bytes().splitlines()[3])
        self.assertEqual(self.launcher, install.install_root_launcher(self.home))
        self.assertEqual(before.st_ino, self.launcher.stat().st_ino)
        result = subprocess.run([str(self.launcher)], cwd=self.workspace, capture_output=True, text=True, check=True)
        self.assertEqual(["--deployment-root", str(self.root)], result.stdout.splitlines())

    def test_update_launcher_dispatches_to_template_and_forwards_arguments(self):
        self.assertEqual(self.update_launcher, install.install_root_launcher(self.home, script="update.sh"))
        before = self.update_launcher.stat()
        self.assertIn(b'"$root"/.hermes-kanban-workflow/update.sh', self.update_launcher.read_bytes())
        self.assertEqual(b"", self.update_launcher.read_bytes().splitlines()[3])
        self.assertEqual(self.update_launcher, install.install_root_launcher(self.home, script="update.sh"))
        self.assertEqual(before.st_ino, self.update_launcher.stat().st_ino)
        result = subprocess.run(
            [str(self.update_launcher), "--ref", "project-aware-kanban"],
            cwd=self.workspace, capture_output=True, text=True, check=True,
        )
        self.assertEqual([
            "template update", "--deployment-root", str(self.root), "--ref", "project-aware-kanban",
        ], result.stdout.splitlines())

    def test_session_launcher_forwards_root_and_card_arguments_and_is_idempotent(self):
        self.assertEqual(self.session_launcher,
                         install.install_root_launcher(self.home, script="session.sh"))
        contents = self.session_launcher.read_bytes()
        self.assertEqual(b"# Hermes Kanban session launcher.", contents.splitlines()[3])
        self.assertIn(b'"$root"/.hermes-kanban-workflow/workflow/session.sh', contents)
        before = self.session_launcher.stat()
        self.assertEqual(self.session_launcher,
                         install.install_root_launcher(self.home, script="session.sh"))
        self.assertEqual(before.st_ino, self.session_launcher.stat().st_ino)
        args = ["t_123", "--title", "Project card title"]
        result = subprocess.run([str(self.session_launcher), *args], cwd=self.workspace, capture_output=True,
                                text=True, check=True)
        self.assertEqual(["template session", "--deployment-root", str(self.root), *args], result.stdout.splitlines())

    def test_session_launcher_leaves_unrelated_files_and_symlinks_untouched(self):
        content = b"existing session helper\n"
        other = self.root / "operator script"
        other.write_bytes(content)
        for symlink in (False, True):
            with self.subTest(symlink=symlink):
                self.session_launcher.unlink(missing_ok=True)
                if symlink:
                    self.session_launcher.symlink_to(other)
                else:
                    self.session_launcher.write_bytes(content)
                with redirect_stderr(StringIO()):
                    self.assertIsNone(install.install_root_launcher(self.home, script="session.sh"))
                self.assertEqual(symlink, self.session_launcher.is_symlink())
                self.assertEqual(content, self.session_launcher.read_bytes())
                self.assertEqual(content, other.read_bytes())

    def test_update_collision_keeps_existing_file_and_preserves_env_launcher(self):
        self.update_launcher.write_text("local update command\n")
        stderr = StringIO()
        with redirect_stderr(stderr):
            self.assertIsNone(install.install_root_launcher(self.home, script="update.sh"))
        self.assertIn("template update command", stderr.getvalue())
        self.assertEqual("local update command\n", self.update_launcher.read_text())
        self.assertEqual(self.launcher, install.install_root_launcher(self.home))

    def test_launcher_dispatches_to_a_template_in_a_separate_directory(self):
        external_template = self.root.parent / "Separate Template"
        self.template.rename(external_template)
        with patch.object(install, "TEMPLATE", external_template):
            self.assertEqual(self.launcher, install.install_root_launcher(self.home))
        result = subprocess.run([str(self.launcher)], cwd=self.root, capture_output=True, text=True, check=True)
        self.assertEqual(["--deployment-root", str(self.root)], result.stdout.splitlines())

    def test_existing_unrelated_file_and_symlink_are_preserved(self):
        other = self.root / "other.sh"
        other.write_text("other content\n")
        self.launcher.write_text("local content\n")
        stderr = StringIO()
        with redirect_stderr(stderr):
            self.assertIsNone(install.install_root_launcher(self.home))
        self.assertIn("already occupied", stderr.getvalue())
        self.assertEqual("local content\n", self.launcher.read_text())
        self.launcher.unlink()
        self.launcher.symlink_to(other)
        with redirect_stderr(StringIO()):
            self.assertIsNone(install.install_root_launcher(self.home))
        self.assertTrue(self.launcher.is_symlink())
        self.assertEqual("other content\n", other.read_text())

    def prepare_workflow_checkout(self):
        prompts = self.root / install.WORKPROMPTS_NAME
        checkout(prompts, "https://github.com/example/workflow.git")
        return workprompts.initialize(prompts, sandbox_policy=install.default_sandbox_policy())

class ModelSettingsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)

    def test_prompts_for_codex_independently_of_shipped_profiles(self):
        output = StringIO()
        with patch("builtins.input", side_effect=("developer-model", "reviewer-model", "", "", "codex-model")) as prompt:
            with redirect_stdout(output):
                models, codex = install.model_settings(self.home, {}, False)
        self.assertIn("A Hermes profile has its own model, skills, and memory", output.getvalue())
        self.assertIn("Workflow jobs sent to Codex use a separate model", output.getvalue())
        self.assertEqual([
            "Hermes model for the developer profile [gpt-6.1-terra]: ",
            "Hermes model for the reviewer profile [gpt-6.2-sol]: ",
            "Hermes model for the coordinator profile [gpt-6.2-sol]: ",
            "Hermes model for the architect profile [gpt-6.2-sol]: ",
            "Codex agent model for workflow jobs [gpt-6.2-sol]: ",
        ], [call.args[0] for call in prompt.call_args_list])
        self.assertEqual({
            "developer": "developer-model", "reviewer": "reviewer-model",
            "coordinator": "gpt-6.2-sol", "architect": "gpt-6.2-sol",
        }, models)
        self.assertEqual("codex-model", codex)

    def test_preserves_saved_profiles_and_codex_model(self):
        for role in ("developer", "reviewer", "coordinator"):
            config = self.home / "profiles" / role / "config.yaml"
            config.parent.mkdir(parents=True)
            config.touch()
        model_file = self.home / "kanban-workflow" / "default-codex-model"
        model_file.parent.mkdir()
        model_file.write_text("saved-codex\n")
        saved = {"developer": "saved-developer", "reviewer": None, "coordinator": "saved-coordinator"}
        with patch.object(install, "profile_model", side_effect=lambda home, role, env: saved[role]):
            with patch("builtins.input", return_value="architect-model") as prompt, redirect_stdout(StringIO()):
                models, codex = install.model_settings(self.home, {}, False)
        prompt.assert_called_once_with("Hermes model for the architect profile [gpt-6.2-sol]: ")
        self.assertEqual({
            "developer": "saved-developer", "reviewer": "gpt-6.2-sol",
            "coordinator": "saved-coordinator", "architect": "architect-model",
        }, models)
        self.assertEqual("saved-codex", codex)

    def test_non_interactive_uses_model_defaults_without_prompting(self):
        output = StringIO()
        with patch("builtins.input") as prompt, redirect_stdout(output):
            models, codex = install.model_settings(self.home, {}, True)
        prompt.assert_not_called()
        self.assertEqual("", output.getvalue())
        self.assertEqual({name: distribution.model for name, distribution in install.PROFILE_DISTRIBUTIONS.items()}, models)
        self.assertEqual("gpt-6.2-sol", codex)
