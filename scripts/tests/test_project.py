# Copyright (c) 2026

from contextlib import closing, ExitStack, redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
import yaml
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import install
import project
import workprompts


MANIFEST = {
    "version": 1,
    "slug": "example",
    "name": "Example project",
    "board": "example",
    "workspace": {"url": "example/workspace"},
    "repositories": [
        {"path": "component", "url": "example/component-fork", "source_url": "upstream/component"},
    ],
    "authoritative_docs": ["AGENTS.md"],
}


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
    flags = ["--workspace-repo", "Example/code", "--workspace-branch", "develop",
             "--workflow-repo", "Example/roles", "--workflow-branch", "policy/stable"]

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.template = self.root / "template"
        self.template.mkdir()
        self.workspace = self.root / project.WORKSPACE_NAME
        callback = patch.object(install, "TEMPLATE", self.template)
        callback.start()
        self.addCleanup(callback.stop)
        self.workflow = self.root / install.WORKPROMPTS_NAME

    def run_installer(self, argv=(), answers=(), *, tty=True, status=0, managed=False):
        out, err = StringIO(), StringIO()
        calls = []
        with ExitStack() as stack:
            parent = str(self.root) if managed else ""
            stack.enter_context(patch.dict(os.environ, {"HERMES_INSTALL_PARENT": parent}))
            stack.enter_context(patch.object(sys.stdin, "isatty", return_value=tty))
            prompt = stack.enter_context(patch("builtins.input", side_effect=answers))
            def acquire_workspace(*args):
                calls.append("workspace")
                return self.workspace

            def acquire_workflow(*args):
                calls.append("workflow")
                return self.workflow

            install_call = stack.enter_context(patch.object(install, "install", side_effect=lambda *a, **k: calls.append("install")))
            clone_source = stack.enter_context(patch.object(install, "acquire_workspace", side_effect=acquire_workspace))
            clone_workflow = stack.enter_context(patch.object(install, "acquire_workprompts", side_effect=acquire_workflow))
            publish = stack.enter_context(patch.object(install, "publish_workprompts"))

            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(err))
            self.assertEqual(status, install.main(list(argv)), err.getvalue())
        return prompt, install_call, clone_source, clone_workflow, publish, calls, out.getvalue(), err.getvalue()

    def test_interactive_setup_requests_each_git_repo_and_defaults_each_branch_to_main(self):
        result = self.run_installer(answers=("Example/code", "", "git@github.com:Example/roles.git", ""))
        prompt, install_call, source, workflow, publish, calls, output, _ = result
        labels = [call.args[0] for call in prompt.call_args_list]
        self.assertIn("source code", labels[0])
        self.assertIn("Project workspace branch [main]", labels[1])
        self.assertIn("role prompts and policy", labels[2])
        self.assertIn("Project workflow prompts branch [main]", labels[3])
        self.assertEqual(4, len(labels))
        source.assert_called_once_with(self.root, "https://github.com/Example/code.git", "main")
        workflow.assert_called_once_with(self.workflow, "git@github.com:Example/roles.git", "main")
        publish.assert_not_called()
        self.assertEqual(["workspace", "workflow", "install"], calls)
        install_call.assert_called_once_with(self.workspace, None, "init", False, False, None,
                                             workprompts=self.workflow, workflow_branch="main")
        self.assertIn(project.WORKSPACE_NAME, output)
        self.assertIn(install.WORKPROMPTS_NAME, output)
        self.assertIn("commits missing role prompts and sandbox settings", output)

    def test_bootstrap_setup_allows_same_repo_and_branch_in_separate_checkouts(self):
        result = self.run_installer(answers=("example/common", "feature/policy", "example/common", "feature/policy"),
                                    managed=True)
        _, _, source, workflow, _, _, output, _ = result
        source.assert_called_once_with(self.root, "https://github.com/example/common.git", "feature/policy")
        workflow.assert_called_once_with(self.workflow, "https://github.com/example/common.git", "feature/policy")
        self.assertNotIn("Hermes Kanban Workflow setup", output)
        self.assertNotEqual(self.workspace, self.workflow)

    def test_unattended_requires_both_repositories_before_cloning(self):
        for flags in ([], self.flags[:4]):
            with self.subTest(flags=flags):
                prompt, installer, source, workflow, _, _, _, error = self.run_installer(flags, tty=False, status=1)
                self.assertIn("Unattended setup requires", error)
                self.assertIn("--workflow-repo", error)
                for operation in (prompt, installer, source, workflow):
                    operation.assert_not_called()

    def test_unattended_defaults_omitted_branches_without_prompting(self):
        flags = ["init", "--non-interactive", "--workspace-repo", "Example/code", "--workflow-repo", "Example/roles"]
        for extra, workspace_branch, workflow_branch in (
                ([], "main", "main"), (["--workspace-branch", "develop"], "develop", "main"),
                (["--workflow-branch", "policy/stable"], "main", "policy/stable")):
            with self.subTest(extra=extra):
                prompt, installer, source, workflow, _, _, _, _ = self.run_installer([*flags, *extra])
                prompt.assert_not_called()
                source.assert_called_once_with(self.root, "https://github.com/Example/code.git", workspace_branch)
                workflow.assert_called_once_with(self.workflow, "https://github.com/Example/roles.git", workflow_branch)
                installer.assert_called_once()

    def test_unattended_setup_uses_explicit_distinct_branches(self):
        result = self.run_installer(["init", "--non-interactive", *self.flags])
        prompt, installer, source, workflow, publish, calls, _, _ = result
        prompt.assert_not_called()
        source.assert_called_once_with(self.root, "https://github.com/Example/code.git", "develop")
        workflow.assert_called_once_with(self.workflow, "https://github.com/Example/roles.git", "policy/stable")
        publish.assert_not_called()
        installer.assert_called_once_with(self.workspace, None, "init", True, False, None,
                                           workprompts=self.workflow, workflow_branch="policy/stable")
        self.assertEqual(["workspace", "workflow", "install"], calls)

    def test_workspace_and_workflow_branches_are_checked_out_and_workflow_defaults_are_pushed(self):
        shared_url = "https://github.com/example/shared.git"
        origin = self.root / "shared.git"
        origin.mkdir()
        git(origin, "init", "--bare", "-b", "main")
        source = self.root / "source"
        checkout(source, shared_url)
        git(source, "branch", "workflow")
        git(source, "push", str(origin), "main", "workflow")
        before = git(origin, "rev-parse", "refs/heads/main")
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{origin.as_uri()}.insteadOf",
               "GIT_CONFIG_VALUE_0": shared_url, "HERMES_INSTALL_PARENT": ""}
        def publish_inside_install(*args, workprompts, workflow_branch):
            install.publish_workprompts(workprompts, workflow_branch, sandbox_policy=install.default_sandbox_policy())

        with patch.dict(os.environ, env), patch.object(install, "install", side_effect=publish_inside_install) as install_call, \
                redirect_stdout(StringIO()):
            self.assertEqual(0, install.main(["init", "--non-interactive", "--workspace-repo", "example/shared",
                                             "--workflow-repo", "example/shared", "--workflow-branch", "workflow"]))
        install_call.assert_called_once_with(self.workspace, None, "init", True, False, None,
                                             workprompts=self.workflow, workflow_branch="workflow")
        self.assertEqual("main", git(self.workspace, "branch", "--show-current"))
        self.assertEqual("workflow", git(self.workflow, "branch", "--show-current"))
        self.assertEqual(before, git(origin, "rev-parse", "refs/heads/main"))
        self.assertEqual(git(self.workflow, "rev-parse", "HEAD"), git(origin, "rev-parse", "refs/heads/workflow"))
        self.assertEqual({"codex-sandbox.yaml", *(f"{role}/prompt.md" for role in install.PROFILE_DISTRIBUTIONS)},
                         set(git(origin, "ls-tree", "-r", "--name-only", "refs/heads/workflow").splitlines()))

    def test_fresh_setup_rejects_positional_local_workspace_and_file_repo_before_cloning(self):
        local = self.root / "local repository"
        checkout(local, "example/local")
        positional = self.run_installer(["init", str(local), "--non-interactive", *self.flags], tty=False, status=1)
        self.assertIn("Omit the workspace path", positional[-1])
        positional[2].assert_not_called()
        flags = self.flags.copy()
        flags[5] = local.as_uri()
        workflow_local = self.run_installer(["init", "--non-interactive", *flags], tty=False, status=1)
        self.assertIn("Expected a GitHub", workflow_local[-1])
        workflow_local[2].assert_not_called()
        workflow_local[3].assert_not_called()

    def test_blank_repository_prompts_select_local_git_independently(self):
        for workspace, workflow in (("", ""), ("example/code", ""), ("", "example/roles")):
            with self.subTest(workspace=workspace, workflow=workflow):
                result = self.run_installer(answers=(workspace, "", workflow, ""))
                prompt, installer, source, prompts, _, _, _, _ = result
                for index in (0, 2):
                    label = prompt.call_args_list[index].args[0]
                    self.assertIn("press Enter for a new local Git repository", label)
                    self.assertNotIn("create", label)
                source.assert_called_once_with(self.root, f"https://github.com/{workspace}.git" if workspace else None,
                                               "main")
                prompts.assert_called_once_with(self.workflow, f"https://github.com/{workflow}.git" if workflow else None,
                                                "main")
                installer.assert_called_once()

    def test_blank_repository_choices_initialize_workspace_and_workflow(self):
        def publish_inside_install(*args, workprompts, workflow_branch):
            install.publish_workprompts(workprompts, workflow_branch, sandbox_policy=install.default_sandbox_policy())

        with patch.dict(os.environ, {"HERMES_INSTALL_PARENT": ""}), \
                patch.object(install, "install", side_effect=publish_inside_install), redirect_stdout(StringIO()):
            self.assertEqual(0, install.main(["init", "--non-interactive", "--workspace-repo", "",
                                             "--workspace-branch", "develop", "--workflow-repo", "",
                                             "--workflow-branch", "policy/stable"]))
        self.assertEqual("develop", git(self.workspace, "branch", "--show-current"))
        self.assertEqual("policy/stable", git(self.workflow, "branch", "--show-current"))
        self.assertEqual("", git(self.workspace, "remote"))
        self.assertEqual("", git(self.workflow, "remote"))
        worktree = self.root / "card worktree"
        git(self.workspace, "worktree", "add", "--detach", str(worktree), "HEAD")
        self.assertEqual(git(self.workspace, "rev-parse", "HEAD"), git(worktree, "rev-parse", "HEAD"))
        self.assertEqual({"codex-sandbox.yaml", *(f"{role}/prompt.md" for role in install.PROFILE_DISTRIBUTIONS)},
                         set(git(self.workflow, "ls-tree", "-r", "--name-only", "HEAD").splitlines()))
        policy = yaml.safe_load(git(self.workflow, "show", "HEAD:codex-sandbox.yaml"))
        self.assertEqual({"enabled": True, "mode": "limited", "allow_local_binding": False,
                          "domains": dict.fromkeys(("api.github.com", "github.com", "index.crates.io",
                                                    "plugins-artifacts.gradle.org", "plugins.gradle.org",
                                                    "static.crates.io"), "allow")},
                         policy["network"])

    def bind_existing(self, *, manifest=False):
        checkout(self.workspace, "example/workspace")
        if manifest:
            (self.workspace / project.MANIFEST_FILE).write_text(json.dumps(MANIFEST))
            (self.workspace / "AGENTS.md").write_text("Approved project instructions.\n")
            git(self.workspace, "add", ".")
            git(self.workspace, "commit", "-m", "Add project definition")
            git(self.workspace, "update-ref", "refs/remotes/origin/main", "HEAD")
        with project.installation_lock(self.workspace, external=True) as home:
            project.bind_workspace(self.workspace, home)
            if manifest:
                (home / project.PROJECT_REF_FILE).write_text("refs/remotes/origin/main\n")
            else:
                (home / project.PLAIN_REPOSITORY_FILE).write_text(json.dumps({
                    "slug": "workspace", "name": "Workspace", "board": "default",
                }))
        return home

    def test_update_and_check_use_a_bound_plain_checkout_without_acquiring_repos(self):
        self.bind_existing()
        for mode in ("update", "check"):
            with self.subTest(mode=mode):
                prompt, installer, clone_source, clone_workflow, _, _, _, _ = self.run_installer([mode])
                for operation in (prompt, clone_source, clone_workflow):
                    operation.assert_not_called()
                installer.assert_called_once_with(self.workspace, None, mode, False, False, None, workprompts=None)

    def test_managed_template_update_only_refreshes_runtime_at_selected_head(self):
        self.bind_existing()
        template = self.root / install.TEMPLATE_NAME
        checkout(template, "example/template")
        head = git(template, "rev-parse", "HEAD")
        for expected, status in ((None, 0), ("f" * 40, 1), (head, 0)):
            with self.subTest(expected=expected), patch.object(install, "TEMPLATE", template), patch.dict(os.environ):
                if expected is None:
                    os.environ.pop("HERMES_TEMPLATE_UPDATE_COMMIT", None)
                else:
                    os.environ["HERMES_TEMPLATE_UPDATE_COMMIT"] = expected
                engine = Mock(return_value=status)
                with patch.dict(sys.modules, {"template_update": SimpleNamespace(update=engine)}):
                    _, installer, *_ = self.run_installer(["update", str(self.workspace)], status=status)
                if expected == head:
                    engine.assert_not_called()
                    installer.assert_called_once_with(self.workspace, None, "update", False, False, None,
                                                      workprompts=None)
                else:
                    engine.assert_called_once_with(template, self.workspace, legacy_entry=True)
                    installer.assert_not_called()

    def test_fresh_trusted_project_ref_is_validated_before_workflow_publication(self):
        checkout(self.workspace, "example/workspace")
        (self.workspace / project.MANIFEST_FILE).write_text(json.dumps(MANIFEST))
        (self.workspace / "AGENTS.md").write_text("Approved project instructions.\n")
        git(self.workspace, "add", ".")
        git(self.workspace, "commit", "-m", "Add project definition")
        ref = "refs/remotes/origin/governing-policy"
        git(self.workspace, "update-ref", ref, "HEAD")
        result = self.run_installer(["--project-ref", ref, *self.flags], tty=False, managed=True)
        result[1].assert_called_once_with(self.workspace, MANIFEST, "init", True, False, ref,
                                         workprompts=self.workflow, workflow_branch="policy/stable")
        with patch.object(install, "approved_manifest", side_effect=ValueError("Invalid project definition")):
            rejected = self.run_installer(["--project-ref", ref, *self.flags], tty=False, managed=True, status=1)
        self.assertIn("Invalid project definition", rejected[-1])
        rejected[4].assert_not_called()
        rejected[1].assert_not_called()

    def test_existing_manifest_deployment_keeps_its_pinned_ref_without_prompting(self):
        self.bind_existing(manifest=True)
        prompt, installer, clone_source, clone_workflow, _, _, _, _ = self.run_installer(["check"])
        for operation in (prompt, clone_source, clone_workflow):
            operation.assert_not_called()
        installer.assert_called_once_with(self.workspace, MANIFEST, "check", False, False,
                                          "refs/remotes/origin/main", workprompts=None)

    def test_interrupted_setup_retries_both_repositories_even_after_local_registration(self):
        home = self.bind_existing()
        (home / install.FRESH_INSTALL_PENDING).write_text("pending\n")
        result = self.run_installer(["init", *self.flags], tty=False)
        self.assertEqual(["workspace", "workflow", "install"], result[5])
        result[1].assert_called_once_with(self.workspace, None, "init", True, False, None,
                                         workprompts=self.workflow, workflow_branch="policy/stable")
        self.assertIn("Finish the interrupted setup", self.run_installer(["check"], status=1)[-1])


class GitHubAppWizardTest(unittest.TestCase):
    settings = {"app_id": "123", "slug": "original-app", "repositories": ["example/workspace"]}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        plan = Path(temp.name).resolve()
        self.workspace = plan / "selected project"
        checkout(self.workspace, "example/workspace")
        self.home = plan / project.HOME_NAME
        self.host_key = self.home / install.PROJECT_KEY
        self.pem = plan / "local app-key.pem"

    def choose(self, answers, *, current=None, has_key=False, manifest=None):
        if has_key:
            self.host_key.parent.mkdir(parents=True, exist_ok=True)
            self.host_key.write_text("Existing key fixture")
        out = StringIO()
        with patch.object(install, "read_project_config", return_value=current), \
                patch.object(install, "configure_github_app", return_value="a" * 40) as save, \
                patch.object(install, "validate_private_key", return_value=self.pem) as validate, \
                patch("builtins.input", side_effect=answers) as prompt, redirect_stdout(out):
            install.select_github_app(self.workspace, self.home, manifest)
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
                patch("builtins.input", side_effect=("configure", "456", "new-app", "", "")) as prompt, \
                redirect_stdout(out), redirect_stderr(err):
            install.select_github_app(self.workspace, self.home, None)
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
        prompt, save, validate, output = self.choose(("create", "456", "new-app", "", ""), manifest=MANIFEST)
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

    def test_plain_setup_suggests_github_origin(self):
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


class InstallNextStepsTest(unittest.TestCase):
    def test_uses_env_script_for_all_deployment_layouts(self):
        for layout in ("standalone", "bound sibling", "explicit workspace"):
            with self.subTest(layout=layout), tempfile.TemporaryDirectory() as temporary:
                parent = Path(temporary).resolve()
                template = parent / "Hermes Template"
                workspace = template if layout == "standalone" else parent / "Project Workspace"
                template.mkdir()
                workspace.mkdir(exist_ok=True)
                (workspace / ".envrc").touch()
                if layout == "bound sibling":
                    with project.installation_lock(workspace, external=True) as home:
                        project.bind_workspace(workspace, home)
                settings_file = project.deployment_home(workspace) / "dashboard.env"
                output = StringIO()
                env = {"DIRENV_FILE": str(workspace / ".envrc"), "DIRENV_DIFF": "active"}
                with patch.object(install, "TEMPLATE", template), patch.dict(os.environ, env), redirect_stdout(output):
                    launcher = install.install_root_launcher(workspace, settings_file.parent)
                    install.show_next_steps(workspace, settings_file, layout != "standalone", launcher)
                instructions = output.getvalue()
                directory = parent if layout == "bound sibling" else template
                command = f"cd {shlex.quote(str(directory))} && ./env.sh"
                if layout == "explicit workspace":
                    command += f" '{workspace}'"
                self.assertIn(f"\n  {command}\n", instructions)
                self.assertNotIn("direnv", instructions)
                self.assertNotIn("PS1", instructions)
                self.assertNotIn("http://", instructions)
                self.assertNotIn("ssh -N", instructions)
                self.assertIn("hermes -p default auth status openai-codex", instructions)


class InstallRootLauncherTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "Install Root"
        self.template = self.root / ".hermes-kanban-workflow"
        self.workspace = self.root / "Project Workspace"
        self.home = self.root / project.HOME_NAME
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
        self.assertEqual(self.launcher, install.install_root_launcher(self.workspace, self.home))
        before = self.launcher.stat()
        self.assertIn(b'"$root"/.hermes-kanban-workflow/env.sh', self.launcher.read_bytes())
        self.assertEqual(b"", self.launcher.read_bytes().splitlines()[3])
        self.assertEqual(self.launcher, install.install_root_launcher(self.workspace, self.home))
        self.assertEqual(before.st_ino, self.launcher.stat().st_ino)
        result = subprocess.run([str(self.launcher)], cwd=self.workspace, capture_output=True, text=True, check=True)
        self.assertEqual(["--deployment-root", str(self.root)], result.stdout.splitlines())

    def test_update_launcher_dispatches_to_template_and_forwards_arguments(self):
        self.assertEqual(self.update_launcher, install.install_root_launcher(self.workspace, self.home, script="update.sh"))
        before = self.update_launcher.stat()
        self.assertIn(b'"$root"/.hermes-kanban-workflow/update.sh', self.update_launcher.read_bytes())
        self.assertEqual(b"", self.update_launcher.read_bytes().splitlines()[3])
        self.assertEqual(self.update_launcher, install.install_root_launcher(self.workspace, self.home, script="update.sh"))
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
                         install.install_root_launcher(self.workspace, self.home, script="session.sh"))
        contents = self.session_launcher.read_bytes()
        self.assertEqual(b"# Hermes Kanban session launcher.", contents.splitlines()[3])
        self.assertIn(b'"$root"/.hermes-kanban-workflow/workflow/session.sh', contents)
        before = self.session_launcher.stat()
        self.assertEqual(self.session_launcher,
                         install.install_root_launcher(self.workspace, self.home, script="session.sh"))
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
                    self.assertIsNone(install.install_root_launcher(self.workspace, self.home, script="session.sh"))
                self.assertEqual(symlink, self.session_launcher.is_symlink())
                self.assertEqual(content, self.session_launcher.read_bytes())
                self.assertEqual(content, other.read_bytes())

    def test_update_collision_keeps_existing_file_and_preserves_env_launcher(self):
        self.update_launcher.write_text("local update command\n")
        stderr = StringIO()
        with redirect_stderr(stderr):
            self.assertIsNone(install.install_root_launcher(self.workspace, self.home, script="update.sh"))
        self.assertIn("template update command", stderr.getvalue())
        self.assertEqual("local update command\n", self.update_launcher.read_text())
        self.assertEqual(self.launcher, install.install_root_launcher(self.workspace, self.home))

    def test_launcher_dispatches_to_a_template_in_a_separate_directory(self):
        external_template = self.root.parent / "Separate Template"
        self.template.rename(external_template)
        with patch.object(install, "TEMPLATE", external_template):
            self.assertEqual(self.launcher, install.install_root_launcher(self.workspace, self.home))
        result = subprocess.run([str(self.launcher)], cwd=self.root, capture_output=True, text=True, check=True)
        self.assertEqual(["--deployment-root", str(self.root)], result.stdout.splitlines())

    def test_existing_unrelated_file_and_symlink_are_preserved(self):
        other = self.root / "other.sh"
        other.write_text("other content\n")
        self.launcher.write_text("local content\n")
        stderr = StringIO()
        with redirect_stderr(stderr):
            self.assertIsNone(install.install_root_launcher(self.workspace, self.home))
        self.assertIn("already occupied", stderr.getvalue())
        self.assertEqual("local content\n", self.launcher.read_text())
        self.launcher.unlink()
        self.launcher.symlink_to(other)
        with redirect_stderr(StringIO()):
            self.assertIsNone(install.install_root_launcher(self.workspace, self.home))
        self.assertTrue(self.launcher.is_symlink())
        self.assertEqual("other content\n", other.read_text())

    def prepare_workflow_checkout(self):
        prompts = self.root / install.WORKPROMPTS_NAME
        checkout(prompts, "https://github.com/example/workflow.git")
        return workprompts.initialize(prompts, sandbox_policy=install.default_sandbox_policy())

    def test_plain_init_binds_runtime_and_registers_existing_git_checkout(self):
        workflow = self.prepare_workflow_checkout()
        git(self.workspace, "init", "-b", "main")

        def register_workspace(workspace):
            self.assertEqual(self.workspace, workspace)
            self.assertEqual(self.workspace, project.bound_workspace(self.home))
            (self.home / project.PLAIN_REPOSITORY_FILE).write_text(json.dumps({
                "slug": "workspace", "name": "Workspace", "board": "default",
            }))
            return "plain-project"

        with ExitStack() as stack:
            for name in ("check_prerequisites", "check_hermes_features", "initialize_workflow", "hermes"):
                stack.enter_context(patch.object(install, name))
            refresh = stack.enter_context(patch.object(install, "refresh_workflow"))
            app = stack.enter_context(patch.object(install, "select_github_app"))
            registration = stack.enter_context(patch.object(install, "register_workspace", side_effect=register_workspace))
            manifest_repos = stack.enter_context(patch.object(install, "prepare_repositories"))

            def ensure_cron(workspace):
                self.assertEqual(self.workspace, workspace)
                refresh.assert_called_once()
                registration.assert_called_once_with(workspace)
                self.assertTrue((self.home / install.FRESH_INSTALL_PENDING).is_file())
                return {"proxy": "created"}

            cron = stack.enter_context(patch.object(install, "ensure_default_jobs", side_effect=ensure_cron))
            output = stack.enter_context(redirect_stdout(StringIO()))
            install.install(self.workspace, None, "init", True, False, None, workprompts=workflow)
        registration.assert_called_once_with(self.workspace)
        cron.assert_called_once_with(self.workspace)
        app.assert_not_called()
        self.assertIn("Created the Proxy cron job.", output.getvalue())
        self.assertIn("start it to run the scheduled jobs", output.getvalue())
        manifest_repos.assert_not_called()
        for path in (".gitignore", project.MANIFEST_FILE):
            self.assertFalse((self.workspace / path).exists())
        self.assertFalse((self.home / project.PROJECT_REF_FILE).exists())
        prompts = workprompts.registered_repository(self.home)
        self.assertEqual(self.root / install.WORKPROMPTS_NAME, prompts)
        self.assertEqual(install.default_sandbox_policy(), yaml.safe_load(git(prompts, "show", "HEAD:codex-sandbox.yaml")))
        self.assertTrue(self.launcher.is_file())
        self.assertTrue(self.update_launcher.is_file())
        self.assertFalse((self.home / install.FRESH_INSTALL_PENDING).exists())

    def test_interactive_bound_init_offers_app_setup_before_workflow_or_jobs_start(self):
        workflow = self.prepare_workflow_checkout()
        checkout(self.workspace, "example/workspace")
        with project.installation_lock(self.workspace, external=True) as home:
            project.bind_workspace(self.workspace, home)
            (home / project.PLAIN_REPOSITORY_FILE).write_text(json.dumps({
                "slug": "workspace", "name": "Workspace", "board": "default",
            }))
            workprompts.register(home, workflow)
        (self.home / "dashboard.env").write_text("HERMES_DASHBOARD_ACCESS=local\nHERMES_DASHBOARD_PORT=9121\n")
        with ExitStack() as stack:
            for name in ("check_prerequisites", "check_hermes_features", "initialize_workflow", "refresh_workflow",
                         "register_workspace", "select_dashboard"):
                stack.enter_context(patch.object(install, name))
            stack.enter_context(patch.object(install, "model_settings", return_value=({}, "test-model")))
            stack.enter_context(redirect_stdout(StringIO()))
            app = stack.enter_context(patch.object(install, "select_github_app"))
            stack.enter_context(patch("builtins.input", return_value="9122"))
            stack.enter_context(patch.object(install, "dashboard_running", return_value=False))

            def initialize(workspace, env):
                app.assert_not_called()
                self.assertEqual(self.workspace, workspace)
                self.assertEqual(workflow, workprompts.registered_repository(self.home))

            install.initialize_workflow.side_effect = initialize
            jobs = stack.enter_context(patch.object(install, "configure_cron_jobs"))
            install.install(self.workspace, None, "init", False, False, None)
        app.assert_called_once_with(self.workspace, self.home, None)
        jobs.assert_called_once_with(self.workspace)
        settings = install.read_dashboard_settings(self.home / "dashboard.env")
        self.assertEqual("9122", settings["HERMES_DASHBOARD_PORT"])

    def test_update_refreshes_existing_plain_deployment_without_registering_board_again(self):
        git(self.workspace, "init", "-b", "main")
        with project.installation_lock(self.workspace, external=True) as home:
            project.bind_workspace(self.workspace, home)
            binding = home / project.PLAIN_REPOSITORY_FILE
            binding.write_text(json.dumps({"slug": "workspace", "name": "Workspace", "board": "default"}))
        workflow = self.prepare_workflow_checkout()
        workprompts.register(home, workflow)
        before = binding.read_bytes()
        with ExitStack() as stack:
            for name in ("check_prerequisites", "check_hermes_features", "check_managed_runtime", "refresh_workflow"):
                stack.enter_context(patch.object(install, name))
            register = stack.enter_context(patch.object(install, "register_workspace"))
            app = stack.enter_context(patch.object(install, "select_github_app"))
            protect = stack.enter_context(patch.object(install, "protect_if_deployed"))
            cron = stack.enter_context(patch.object(install, "ensure_default_jobs", return_value={
                "proxy": "reused",
            }))
            output = stack.enter_context(redirect_stdout(StringIO()))
            install.install(self.workspace, None, "update", False, False, None)
        register.assert_not_called()
        app.assert_not_called()
        cron.assert_called_once_with(self.workspace)
        self.assertIn("Reused the Proxy cron job.", output.getvalue())
        self.assertIn("restart it after active runs finish", output.getvalue())
        self.assertIn("hermes gateway restart", output.getvalue())
        self.assertIn("start it to run the scheduled jobs", output.getvalue())
        protect.assert_called_once_with(self.template, self.workspace, self.home)
        self.assertEqual(before, binding.read_bytes())
        prompts = workprompts.registered_repository(self.home)
        self.assertEqual(self.root / install.WORKPROMPTS_NAME, prompts)
        self.assertEqual(sorted(["codex-sandbox.yaml", *(f"{role}/prompt.md" for role in install.PROFILE_DISTRIBUTIONS)]),
                         git(prompts, "ls-tree", "-r", "--name-only", "HEAD").splitlines())
        self.assertEqual("", git(self.workspace, "status", "--porcelain"))

    def test_check_requires_existing_workflow_binding(self):
        with project.installation_lock(self.workspace, external=True) as home:
            project.bind_workspace(self.workspace, home)
        with patch.object(install, "check_managed_runtime"), patch.object(install, "verify_workspace_registration",
                                                                        return_value="project") as verify:
            with self.assertRaisesRegex(ValueError, "No project workflow checkout is bound"):
                install.check_deployment(self.workspace, None)
            verify.assert_not_called()
            workflow = self.prepare_workflow_checkout()
            with redirect_stdout(StringIO()):
                install.configure_workprompts(self.workspace, self.home, workflow)
            self.assertEqual("project", install.check_deployment(self.workspace, None))
            verify.assert_called_once_with(self.workspace)

    def test_occupied_fixed_workprompts_path_is_preserved(self):
        destination = self.root / install.WORKPROMPTS_NAME
        destination.mkdir()
        unrelated = destination / "local.txt"
        unrelated.write_text("Keep my file\n")
        with self.assertRaisesRegex(ValueError, "Git checkout root"):
            install.configure_workprompts(self.workspace, self.home, destination)
        self.assertEqual("Keep my file\n", unrelated.read_text())
        self.assertIsNone(workprompts.recorded_repository(self.home))
        self.assertEqual([destination], list(self.root.glob(f"{install.WORKPROMPTS_NAME}*")))

    def test_existing_legacy_binding_does_not_move_to_the_new_default(self):
        legacy = workprompts.initialize(self.root / "workprompts")
        workprompts.register(self.home, legacy)
        with patch("builtins.input") as prompt:
            self.assertEqual(legacy, install.configure_workprompts(self.workspace, self.home))
        prompt.assert_not_called()
        self.assertFalse((self.root / install.WORKPROMPTS_NAME).exists())

    def test_fixed_workprompts_cannot_be_a_linked_source_or_template_worktree(self):
        checkout(self.workspace, "https://github.com/example/source.git")
        checkout(self.template, "https://github.com/example/template.git")
        destination = self.root / install.WORKPROMPTS_NAME
        for source in (self.workspace, self.template):
            with self.subTest(source=source):
                git(source, "worktree", "add", "--detach", str(destination), "HEAD")
                with self.assertRaisesRegex(ValueError, "separate Git repository"):
                    install.configure_workprompts(self.workspace, self.home, destination)
                self.assertEqual("", git(destination, "ls-tree", "--name-only", "HEAD"))
                git(source, "worktree", "remove", str(destination))

    def test_standalone_install_leaves_cron_unconfigured(self):
        with ExitStack() as stack:
            for name in ("check_prerequisites", "check_hermes_features", "initialize_workflow", "refresh_workflow"):
                stack.enter_context(patch.object(install, name))
            cron = stack.enter_context(patch.object(install, "ensure_default_jobs"))
            stack.enter_context(redirect_stdout(StringIO()))
            install.install(self.template, None, "init", True, True, None)
        cron.assert_not_called()

    def test_project_init_and_update_install_all_launchers(self):
        for mode in ("init", "update"):
            with self.subTest(mode=mode), ExitStack() as stack:
                self.launcher.unlink(missing_ok=True)
                self.update_launcher.unlink(missing_ok=True)
                self.session_launcher.unlink(missing_ok=True)
                self.quota_launcher.unlink(missing_ok=True)
                for name in ("check_prerequisites", "check_hermes_features", "validate_workspace", "initialize_workflow",
                             "prepare_repositories", "refresh_workflow", "check_managed_runtime", "hermes", "register"):
                    stack.enter_context(patch.object(install, name))
                output = StringIO()
                stack.enter_context(redirect_stdout(output))
                stack.enter_context(patch.dict(os.environ, {"HERMES_DASHBOARD_PORT": "not a port"}))
                cron = stack.enter_context(patch.object(install, "ensure_default_jobs", return_value={
                    "coordinator": "reused", "architect": "reused",
                }))
                workflow = self.prepare_workflow_checkout() if mode == "init" else None
                install.install(self.workspace, MANIFEST, mode, True, False, "refs/remotes/origin/main",
                                workprompts=workflow)
                cron.assert_called_once_with(self.workspace)
                self.assertEqual("HERMES_DASHBOARD_ACCESS=local\n", (self.home / "dashboard.env").read_text())
                self.assertTrue(self.launcher.is_file())
                self.assertTrue(self.update_launcher.is_file())
                self.assertTrue(self.session_launcher.is_file())
                self.assertTrue(self.quota_launcher.is_file())
                self.assertIn(f"cd '{self.root}' && ./env.sh", output.getvalue())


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


class ProjectTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name).resolve()
        checkout(self.workspace, "git@github.com:example/workspace.git")
        (self.workspace / ".gitignore").write_text("/.hermes-local/\n/.worktrees/\n/component/\n")
        (self.workspace / project.MANIFEST_FILE).write_text(json.dumps(MANIFEST))
        (self.workspace / "AGENTS.md").write_text("Approved project instructions.\n")
        git(self.workspace, "add", ".")
        git(self.workspace, "commit", "-m", "Add approved project policy")
        self.revision = git(self.workspace, "rev-parse", "HEAD")
        git(self.workspace, "update-ref", "refs/remotes/origin/main", self.revision)
        checkout(self.workspace / "component", "https://github.com/upstream/component.git")

    def test_reads_only_the_approved_manifest_and_docs(self):
        git(self.workspace, "checkout", "-b", "feature")
        (self.workspace / project.MANIFEST_FILE).write_text('{"version": 999}')
        git(self.workspace, "add", project.MANIFEST_FILE)
        git(self.workspace, "commit", "-m", "Feature changes manifest")
        (self.workspace / "AGENTS.md").write_text("Dirty local edit")
        manifest, revision = project.approved_manifest(self.workspace)
        self.assertEqual(MANIFEST, manifest)
        self.assertEqual(self.revision, revision)
        self.assertEqual("Approved project instructions.\n", project.approved_file(self.workspace, revision, "AGENTS.md"))

    def test_keeps_component_checkout_origin_separate_from_publication_target(self):
        project.validate_workspace(self.workspace, MANIFEST)
        project.prepare_repositories(self.workspace, MANIFEST)
        git(self.workspace / "component", "remote", "set-url", "origin", "https://github.com/example/component-fork")
        with self.assertRaisesRegex(ValueError, "must have origin upstream/component"):
            project.prepare_repositories(self.workspace, MANIFEST)

    def test_manifest_rejects_nonportable_paths_and_credentials(self):
        for path in ("/tmp/component", "../component", ".hermes-local/inner", "component/../other", "dir//repo"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                project.parse_manifest(json.dumps({**MANIFEST, "repositories": [{"path": path, "url": "a/b"}]}))
        with self.assertRaises(ValueError):
            project.github_repo("https://user:credential@github.com/example/component")

    def test_init_rejects_tracked_paths_that_would_enter_the_deployment(self):
        home = self.workspace / ".hermes-local"
        home.mkdir()
        (home / "file").write_text("local")
        git(self.workspace, "add", "-f", ".hermes-local/file")
        with self.assertRaisesRegex(ValueError, "tracked paths"):
            project.validate_workspace(self.workspace, MANIFEST)

    def test_existing_registry_is_selected_by_board_project_id(self):
        home = project.deployment_home(self.workspace)
        owner = "legacy-project-owner"
        bound_id = "p_existing"
        for profile in ("unrelated-project", owner):
            directory = home / "profiles" / profile
            directory.mkdir(parents=True)
            (directory / "config.yaml").touch()
            with closing(sqlite3.connect(directory / "projects.db")) as db, db:
                db.execute("CREATE TABLE projects (id TEXT, slug TEXT, board_slug TEXT, primary_path TEXT, archived INTEGER)")
                db.execute("CREATE TABLE project_folders (project_id TEXT, path TEXT)")
                identity = bound_id if profile == owner else "p_unrelated"
                db.execute("INSERT INTO projects VALUES (?, ?, ?, ?, 0)",
                           (identity, MANIFEST["slug"], MANIFEST["board"], str(self.workspace)))
                db.executemany("INSERT INTO project_folders VALUES (?, ?)",
                               [(identity, str(self.workspace)), (identity, str(self.workspace / "component"))])
        board = {"project_id": bound_id, "archived": False, "default_workdir": str(self.workspace)}
        with patch.object(project, "read_board", return_value=board):
            self.assertEqual(owner, project.project_profile(self.workspace, MANIFEST["board"]))
            self.assertEqual(bound_id, project.verify_registration(self.workspace, MANIFEST))
        self.assertFalse((home / "projects.db").exists())

    @unittest.skipUnless(os.environ.get("TEST_HERMES_PROJECT_CLI") == "1", "requires installed Hermes CLI")
    def test_native_deployment_registry_binding_and_project_linked_card(self):
        home = project.deployment_home(self.workspace)
        home.mkdir()
        (home / "config.yaml").write_text("security:\n  allow_lazy_installs: false\n")
        first = project.register(self.workspace, MANIFEST)
        self.assertEqual(first, project.register(self.workspace, MANIFEST))
        self.assertEqual(first, project.verify_registration(self.workspace, MANIFEST))
        owner = project.project_profile(self.workspace, MANIFEST["board"])
        self.assertEqual("default", owner)
        card = json.loads(project.hermes(
            self.workspace, "kanban", "--board", MANIFEST["board"], "create",
            "--json", "--triage", "--assignee", "coordinator", "Verify project linkage",
            profile=owner, capture=True,
        ))
        self.assertEqual(first, card["project_id"])
        self.assertEqual("worktree", card["workspace_kind"])
        self.assertEqual(self.workspace / ".worktrees" / card["id"], Path(card["workspace_path"]))
        self.assertTrue(card["branch_name"].startswith(MANIFEST["slug"] + "/"))
        self.assertTrue((home / "projects.db").is_file())
