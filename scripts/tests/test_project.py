# Copyright (c) 2026

from contextlib import ExitStack, redirect_stderr, redirect_stdout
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
        acquire.assert_called_once_with(checkout_path, "https://github.com/example/prompts.git", "main", verbose=False)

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
        git(self.root, "init", "-b", "main", str(workflow))

        def check_features(probe_env):
            initialize.assert_called_once_with(self.root, probe_env, verbose=False)

        with patch.object(install, "check_prerequisites", return_value=env), \
                patch.object(install, "initialize_workflow") as initialize, \
                patch.object(install, "check_hermes_features", side_effect=check_features) as check, \
                patch.object(install, "configure_workprompts", side_effect=RuntimeError("stop after feature checks")):
            with self.assertRaisesRegex(RuntimeError, "stop after feature checks"):
                install.install(self.root, "init", True, workprompts=workflow)
        check.assert_called_once_with(env)

    def test_workspace_flags_are_rejected(self):
        with redirect_stderr(StringIO()) as errors, self.assertRaises(SystemExit) as result:
            install.main(["init", "--workspace-repo", "example/code"])
        self.assertEqual(2, result.exception.code)
        self.assertIn("unrecognized arguments", errors.getvalue())


class ProjectPublicationConsentTest(unittest.TestCase):
    repository = "example/policy"
    url = f"https://github.com/{repository}.git"

    def setUp(self):
        area = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = area / "installation"
        self.home = deployment.deployment_home(self.root)
        self.source = deployment.source_checkout(self.home)
        self.project = self.root / install.WORKPROMPTS_NAME
        self.remote = area / "policy.git"
        self.source.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {
            "PATH": "/usr/bin:/bin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{self.remote.as_uri()}.insteadOf",
            "GIT_CONFIG_VALUE_0": self.url,
            "GIT_ALLOW_PROTOCOL": "file",
            "HERMES_INSTALL_PARENT": str(self.root),
        }, clear=True))
        checkout(self.source, "https://github.com/example/shared.git")
        git(area, "init", "--bare", "-b", "main", str(self.remote))
        seed = area / "seed"
        checkout(seed, self.url)
        git(seed, "push", "origin", "main")
        git(seed, "switch", "-c", "policy-start")
        (seed / "github-app.yaml").write_text(
            "app_id: '123'\nslug: fixture-app\nrepositories: [example/code]\n"
        )
        git(seed, "add", "github-app.yaml")
        git(seed, "commit", "-m", "Record public App settings")
        git(seed, "push", "origin", "policy-start")
        self.enterContext(patch.object(install, "TEMPLATE", self.source))

    def refs(self):
        return dict(line.split() for line in git(
            self.root, "--git-dir", str(self.remote), "for-each-ref", "--format=%(refname) %(objectname)",
        ).splitlines())

    def run_init(self, args=(), *, answers=None, status=0):
        output = StringIO()
        with ExitStack() as context:
            for name in ("check_prerequisites", "initialize_workflow", "check_hermes_features", "refresh_workflow",
                         "select_dashboard_port", "configure_approvals", "configure_cron_jobs",
                         "configure_native_dispatch", "protect_if_deployed", "show_next_steps"):
                context.enter_context(patch.object(install, name))
            context.enter_context(patch.object(install, "prepare_board", return_value="default"))
            context.enter_context(patch.object(install, "model_settings", return_value=({}, "fixture")))
            context.enter_context(patch.object(sys.stdin, "isatty", return_value=answers is not None))
            prompt = context.enter_context(patch("builtins.input", side_effect=answers or ()))
            context.enter_context(redirect_stdout(output))
            context.enter_context(redirect_stderr(output))
            self.assertEqual(status, install.main(["init", *args]), output.getvalue())
        self.assertEqual(len(answers or ()), prompt.call_count, output.getvalue())
        return output.getvalue(), [call.args[0] for call in prompt.call_args_list]

    def test_enter_selects_local_git_and_leaves_both_directions_off(self):
        before = self.refs()
        output, prompts = self.run_init(answers=["", "", "", "", "", "local", ""])
        self.assertIn("policy repository", prompts[0])
        self.assertIn("repositories.yaml", output)
        self.assertIn("Setup makes no project push", output)
        self.assertIn("publication is unavailable", output)
        self.assertEqual({"upstream": False, "downstream": False}, install.directions(self.home))
        self.assertEqual("", git(self.project, "remote"))
        self.assertEqual(before, self.refs())

    def test_default_no_cancels_then_authorized_sync_only_updates_installation_branch(self):
        before = self.refs()
        output, prompts = self.run_init(answers=[self.repository, "policy-start", ""], status=1)
        self.assertIn("publish this policy branch (yes/no) [no]", prompts[-1])
        self.assertIn(f"GitHub {self.repository}", output)
        self.assertIn("Starting branch — policy-start", output)
        self.assertIn("Installation cancelled before publishing", output)
        self.assertIsNone(workprompts.registered_repository(self.home))
        self.assertEqual(before, self.refs())

        output, prompts = self.run_init(answers=[self.repository, "policy-start", "yes", "yes", "", "", "", "local", ""])
        self.assertIn("(create/configure/import/skip) [import]", prompts[5])
        self.assertIn("PEM path (Enter to defer)", prompts[6])
        self.assertIn("publication is unavailable", output)
        self.assertIn("current shared upstream", output)
        self.assertFalse((self.home / install.PROJECT_KEY).exists())
        branch = git(self.project, "branch", "--show-current")
        head = git(self.project, "rev-parse", "HEAD")
        self.assertIn(f"Installation branch — {branch}", output)
        self.assertEqual(before["refs/heads/policy-start"], git(self.project, "rev-parse", "HEAD^"))
        self.assertEqual(before | {f"refs/heads/{branch}": head}, self.refs())
        self.assertEqual({"upstream": True, "downstream": False}, install.directions(self.home))

        _, prompts = self.run_init(answers=["yes", "", "", "", "", ""])
        self.assertIn("[yes]", prompts[1])
        self.assertIn("[no]", prompts[2])
        self.assertEqual({"upstream": True, "downstream": False}, install.directions(self.home))
        self.assertEqual(before | {f"refs/heads/{branch}": head}, self.refs())
        self.assertEqual(branch, git(self.project, "branch", "--show-current"))

    def test_unattended_remote_and_downstream_choices_need_no_prompt(self):
        before = self.refs()
        self.run_init(["--non-interactive", "--workflow-repo", self.repository, "--enable-field-service-downstream"])
        branch = git(self.project, "branch", "--show-current")
        head = git(self.project, "rev-parse", "HEAD")
        self.assertEqual(before | {f"refs/heads/{branch}": head}, self.refs())
        self.assertEqual({"upstream": False, "downstream": True}, install.directions(self.home))
        self.run_init(["--non-interactive"])
        self.assertEqual({"upstream": False, "downstream": True}, install.directions(self.home))
        self.assertEqual(before | {f"refs/heads/{branch}": head}, self.refs())

    def test_missing_bootstrap_write_access_stops_without_app_setup_or_secret_output(self):
        secret = "synthetic-credential-marker"
        hook = self.remote / "hooks/pre-receive"
        hook.write_text(f"#!/bin/sh\necho {secret} >&2\nexit 1\n")
        hook.chmod(0o700)
        before = self.refs()
        output, _ = self.run_init(answers=[self.repository, "", "yes"], status=1)
        self.assertIn("Could not publish", output)
        self.assertNotIn(secret, output)
        self.assertNotIn("deployment GitHub App supplies", output)
        self.assertEqual(before, self.refs())
        self.assertFalse((self.home / install.FIELD_SERVICE_SETTINGS).exists())

    def test_mismatched_push_url_cannot_publish_or_echo_credentials(self):
        checkout(self.project, self.url)
        secret = "synthetic-url-password"
        git(self.project, "config", "remote.origin.pushurl", f"https://example:{secret}@github.com/example/policy.git")
        before = self.refs()
        output, _ = self.run_init(answers=[self.repository, ""], status=1)
        self.assertIn("Use one credential-free GitHub repository", output)
        self.assertNotIn(secret, output)
        self.assertEqual(before, self.refs())

    def test_explicit_local_git_rejects_an_unbound_existing_installation_branch_with_origin(self):
        checkout(self.project, self.url)
        install.configure_branch(self.project, self.home)
        before = self.refs()
        output, _ = self.run_init(["--non-interactive", "--workflow-repo", ""], status=1)
        self.assertIn("occupied by a different checkout", output)
        self.assertEqual(before, self.refs())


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
        self.template = self.root / ".hermes-local/kanban-workflow"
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
        template_session = self.template / "session.sh"
        template_session.write_text("#!/usr/bin/env bash\nprintf '%s\\n' 'template session' \"$@\"\n")
        template_session.chmod(0o755)
        template_patch = patch.object(install, "TEMPLATE", self.template)
        template_patch.start()
        self.addCleanup(template_patch.stop)

    def test_launcher_dispatches_root_mode_and_is_idempotent(self):
        self.assertEqual(self.launcher, install.install_root_launcher(self.home))
        before = self.launcher.stat()
        self.assertIn(b'"$root"/.hermes-local/kanban-workflow/env.sh', self.launcher.read_bytes())
        self.assertEqual(b"", self.launcher.read_bytes().splitlines()[3])
        self.assertEqual(self.launcher, install.install_root_launcher(self.home))
        self.assertEqual(before.st_ino, self.launcher.stat().st_ino)
        result = subprocess.run([str(self.launcher)], cwd=self.workspace, capture_output=True, text=True, check=True)
        self.assertEqual(["--deployment-root", str(self.root)], result.stdout.splitlines())

    def test_update_launcher_dispatches_to_template_and_forwards_arguments(self):
        self.assertEqual(self.update_launcher, install.install_root_launcher(self.home, script="update.sh"))
        before = self.update_launcher.stat()
        self.assertIn(b'"$root"/.hermes-local/kanban-workflow/update.sh', self.update_launcher.read_bytes())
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
        self.assertIn(b'"$root"/.hermes-local/kanban-workflow/session.sh', contents)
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

    def test_launcher_does_not_depend_on_the_source_checkout(self):
        external_template = self.root.parent / "Separate Template"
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
        self.assertEqual({name: distribution.model for name, distribution in install.profile_distributions(self.home).items()}, models)
        self.assertEqual("gpt-6.2-sol", codex)
