# Copyright (c) 2026

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
import shlex
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import command_approvals
import field_service
import install
import kanban
import project_setup
from deployment import environment, source_checkout
from profile_names import profile_directory
from project_policy import read_yaml
from runtime_sources import capture_runtime
from template_update import INSTALLED_REF, PENDING_REF, SOURCE_REF, verify_runtime_capture
import workprompts
import upgrade_configuration


DESTINATION = "https://git.example.test/team/docs.git"
RULE = f"git push -- {DESTINATION} HEAD:reports/current"
WIKI = "https://github.com/example/reports.wiki.git"
WIKI_BRANCH = "refs/heads/master"
WIKI_RULE = f"git push -- {WIKI} HEAD:{WIKI_BRANCH}"
SYNC = "rsync -a ./reports/ docs.example.test:/srv/reports/"
PROFILES = ("default", "architect", "coordinator", "developer", "reviewer", "custom")


class CommandApprovalsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / ".hermes-local"
        self.template = source_checkout(self.home)
        self.template.mkdir(parents=True)
        self.source = Path(__file__).resolve().parents[2]
        (self.home / "config.yaml").write_text("{}\n")
        python = self.home / "workflow-venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        subprocess.run(["git", "init", "-q", "--template=", "-b", "main", self.template], check=True)
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                        "-c", "commit.gpgsign=false", "-C", self.template, "commit", "-qm", "Fixture",
                        "--allow-empty"], check=True)

    def config(self, profile):
        return profile_directory(self.home, profile) / "config.yaml"

    def set_allowlist(self, profile, entries):
        path = self.config(profile)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**(read_yaml(path) or {}), "command_allowlist": entries}))

    def allowlist(self, profile):
        return read_yaml(self.config(profile)).get("command_allowlist", [])

    def hermes(self, root, *args, profile="default", capture=False):
        self.assertEqual(root, self.root)
        if args[:3] == ("config", "set", "command_allowlist"):
            self.assertTrue(capture)
            self.set_allowlist(profile, json.loads(args[3]))

    def refresh(self, root, env, models=None, model=None, *, verbose=False):
        def command(argv, *, env):
            if argv[1:3] == ["profile", "install"]:
                source = Path(argv[3])
                config = self.config(source.name)
                if not config.exists():
                    config.parent.mkdir(parents=True)
                    config.write_text("{}\n")
                (config.parent / "SOUL.md").write_bytes((source / "SOUL.md").read_bytes())

        with patch.object(kanban, "SOURCE", self.source / "workflow"), \
                patch.object(kanban, "command", side_effect=command), \
                patch.object(kanban.shutil, "which", return_value="/fixture/bin/tool"), \
                patch.object(kanban, "managed_skill_locked", return_value=True), \
                patch.dict(os.environ, env, clear=True), \
                patch.object(sys, "executable", str(self.home / "workflow-venv/bin/python")):
            kanban.cmd_install(SimpleNamespace(refresh=models is None, provider="openai-codex",
                                                codex_model=model, profile_model=list((models or {}).items())))

    def run_init(self, args, *, guided_answers=None):
        return self.run_install("init", args, guided_answers=guided_answers)

    def run_install(self, mode, args=(), *, guided_answers=None, status=0):
        with ExitStack() as context:
            for name in ("initialize_workflow", "check_hermes_features", "protect_if_deployed",
                         "show_next_steps", "configure_cron_jobs", "configure_native_dispatch", "select_github_app", "select_dashboard_port"):
                context.enter_context(patch.object(install, name))
            context.enter_context(patch.object(install, "TEMPLATE", self.template))
            context.enter_context(patch.object(install, "check_prerequisites", return_value=environment(self.root)))
            context.enter_context(patch.object(install, "prepare_board", return_value="default"))
            context.enter_context(patch.object(install, "refresh_workflow", side_effect=self.refresh))
            context.enter_context(patch.object(install, "hermes", side_effect=self.hermes))
            context.enter_context(patch.object(command_approvals, "hermes", side_effect=self.hermes))
            context.enter_context(patch.object(command_approvals, "native_approval_probe",
                                               side_effect=lambda root, source, commands: ["ok"] * len(commands)))
            context.enter_context(patch.object(sys.stdin, "isatty", return_value=guided_answers is not None))
            questions = context.enter_context(patch("builtins.input", side_effect=guided_answers or ()))
            output = StringIO()
            context.enter_context(redirect_stdout(output))
            context.enter_context(redirect_stderr(output))
            self.assertEqual(status, install.main([mode, *args]))
            if guided_answers is not None:
                self.assertEqual(len(guided_answers), questions.call_count)
        return output.getvalue()

    def project_context(self, role="architect"):
        result = subprocess.run(
            [sys.executable, "-B", str(self.home / "kanban-workflow/code/roles.py"),
             "--profile", role, "workprompt-read"],
            cwd=self.root, env=environment(self.root), capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        return json.loads(result.stdout)["context"]

    def project_approvals(self, declarations, *, prompt=None):
        project = self.root / install.WORKPROMPTS_NAME
        if not project.exists():
            workprompts.initialize(project, templates={} if prompt is None else {"architect": prompt})
        (project / command_approvals.SETTINGS).write_text(json.dumps(declarations))
        workprompts._git(project, "add", command_approvals.SETTINGS)
        workprompts._git(project, "commit", "-m", "Set project command approvals")

    def test_guided_init_applies_project_declarations_to_the_selected_profiles(self):
        self.set_allowlist("custom", [])
        self.project_approvals({"architect": [RULE, RULE], "custom": [SYNC], "reviewer": []})
        with patch.object(project_setup, "check_copilot") as check:
            output = self.run_init([], guided_answers=["", "", "", "", "local", "customize",
                                                       "", "", "", "", "",
                                                       "copilot", "fixture-copilot", "", "sandboxed", "", "", ""])
        check.assert_called_once_with(self.home, self.root / install.WORKPROMPTS_NAME, "fixture-copilot",
                                     host_mode=False, require_policy_binding=False)
        deployed = self.home / "kanban-workflow" / "setup.sh"
        result = subprocess.run(
            [str(deployed), "--deployment-root", str(self.root), "worker", "developer"],
            env=environment(self.root), capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("uses copilot with model fixture-copilot", result.stdout)
        self.assertIn(f"  architect: {RULE}", output)
        self.assertEqual(1, output.count(RULE))
        self.assertIn(f"  custom: {SYNC}", output)
        for profile in PROFILES:
            self.assertEqual({"architect": [RULE], "custom": [SYNC]}.get(profile, []), self.allowlist(profile))
        self.assertNotIn(RULE, self.project_context())

    def test_unattended_init_checks_only_the_selected_copilot_profile(self):
        project = self.root / install.WORKPROMPTS_NAME
        self.set_allowlist("custom", [])
        with patch.object(project_setup, "check_copilot") as check:
            self.run_init(["--non-interactive", "--workflow-repo", "", "--copilot-worker", "custom"])
        check.assert_called_once_with(self.home, project, "auto", host_mode=False, require_policy_binding=False)
        self.assertEqual({"agent": "copilot"}, read_yaml(project / "custom/worker.yaml"))
        self.assertIsNone(read_yaml(project / "developer/worker.yaml"))
        self.assertIsNone(read_yaml(project / "reviewer/worker.yaml"))

    def test_unattended_init_keeps_approval_and_operator_entries_on_repeat(self):
        self.project_approvals({"architect": [RULE]})
        output = self.run_init(["--non-interactive", "--workflow-repo", ""])
        self.assertIn(f"  architect: {RULE}", output)
        self.assertEqual([RULE], self.allowlist("architect"))
        self.set_allowlist("architect", ["operator-fixture", RULE])
        self.set_allowlist("developer", ["developer-fixture"])
        preset = self.root / install.WORKPROMPTS_NAME / "developer/worker.yaml"
        preset.parent.mkdir(exist_ok=True)
        preset.write_text("agent: copilot\nmodel: fixture-model\n")
        before = preset.read_bytes()
        self.assertIn(RULE, self.run_init(["--non-interactive"]))
        self.assertEqual(before, preset.read_bytes())
        self.assertEqual(["operator-fixture", RULE], self.allowlist("architect"))
        self.assertEqual(["developer-fixture"], self.allowlist("developer"))

        self.project_approvals({"architect": [SYNC]})
        self.assertIn(SYNC, self.run_init(["--non-interactive"]))
        self.assertEqual(["operator-fixture", SYNC], self.allowlist("architect"))
        self.project_approvals({})
        self.run_init(["--non-interactive"])
        self.assertEqual(["operator-fixture"], self.allowlist("architect"))
        self.assertEqual(["developer-fixture"], self.allowlist("developer"))

    def test_unattended_init_reports_github_push_prerequisites_separately(self):
        rule = "git push -- https://github.com/example/test.wiki.git HEAD:master"
        diagnostic = "GitHub App publication prerequisite for configured pushes (architect)"
        self.project_approvals({"architect": [rule], "developer": [RULE]})
        output = self.run_init(["--non-interactive", "--workflow-repo", ""])
        self.assertIn(f"  architect: {rule}", output)
        self.assertIn(diagnostic, output)
        self.assertEqual([rule], self.allowlist("architect"))

        settings = self.root / install.WORKPROMPTS_NAME / "github-app.yaml"
        settings.write_text(json.dumps({"slug": "fixture-app", "app_id": 123,
                                        "repositories": ["example/test"]}))
        self.assertIn(diagnostic, self.run_init(["--non-interactive"]))
        host_key = self.home / install.PROJECT_KEY
        host_key.parent.mkdir(mode=0o700, exist_ok=True)
        host_key.touch(mode=0o600)
        for unusable_key in (b"", b"not a PEM key\n"):
            with self.subTest(unusable_key=unusable_key):
                host_key.write_bytes(unusable_key)
                output = self.run_init(["--non-interactive"])
                self.assertIn(f"  architect: {rule}", output)
                self.assertIn(diagnostic, output)
                self.assertEqual([rule], self.allowlist("architect"))
        host_key.write_bytes(subprocess.run(
            ["openssl", "genrsa", "2048"], check=True, capture_output=True,
        ).stdout)
        output = self.run_init(["--non-interactive"])
        self.assertIn(f"  architect: {rule}", output)
        self.assertNotIn(diagnostic, output)
        self.assertEqual([rule], self.allowlist("architect"))

    def upgrade(self, args=(), *, status=0):
        with patch.dict(os.environ, {"HERMES_TEMPLATE_UPDATE_COMMIT": "fixture"}), \
                patch("template_update.verify_runtime_capture"):
            return self.run_install("update", args, status=status)

    def test_first_upgrade_reports_declared_wiki_command_without_granting_it(self):
        self.run_init(["--non-interactive", "--workflow-repo", ""])
        self.set_allowlist("architect", ["operator-fixture"])
        self.project_approvals({"architect": [WIKI_RULE]})
        output = self.upgrade()
        self.assertIn(f"Local command approval missing for architect: {WIKI_RULE}", output)
        self.assertIn(f"./update.sh --approve-command={shlex.quote(WIKI_RULE)}", output)
        self.assertIn("GitHub App publication prerequisite", output)
        self.assertIn("Remote access for declared commands is unverified", output)
        self.assertNotIn("Verified local command approval", output)
        self.assertEqual(["operator-fixture"], self.allowlist("architect"))
        self.assertFalse((self.home / upgrade_configuration.AUTHORIZATION).exists())

    def test_unrelated_publication_project_uses_same_upgrade_and_tool_prerequisite_check(self):
        self.run_init(["--non-interactive", "--workflow-repo", ""])
        project = self.root / install.WORKPROMPTS_NAME
        action = "Install the reporting adapter using the project runbook."
        (project / upgrade_configuration.PREREQUISITES).write_text(json.dumps({
            "executables": {"report-adapter-fixture-missing": action, "git": "Install Git."},
        }))
        workprompts._git(project, "add", upgrade_configuration.PREREQUISITES)
        workprompts._git(project, "commit", "-m", "Declare reporting prerequisites")
        self.set_allowlist("coordinator", ["operator-fixture"])

        python = self.home / "workflow-venv/bin/python"
        python.unlink()
        python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
        python.chmod(0o700)
        env = environment(self.root)
        env.pop("PYTHONPATH", None)
        launcher = self.source / "update.sh"
        # This fixture has no native Hermes launcher. Exercise the installed
        # entry point before adding commands that require native validation.
        result = subprocess.run([str(launcher)], cwd=self.root, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn(action, result.stdout)
        self.assertNotIn("Install Git.", result.stdout)

        self.project_approvals({"coordinator": [SYNC]})
        output = self.upgrade()
        self.assertIn(action, output)
        self.assertIn(f"Local command approval missing for coordinator: {SYNC}", output)
        self.assertIn(f"./update.sh --approve-command={shlex.quote(SYNC)}", output)
        self.assertEqual(["operator-fixture"], self.allowlist("coordinator"))
        self.assertFalse((self.home / upgrade_configuration.AUTHORIZATION).exists())
        self.upgrade(["--approve-command", SYNC])
        self.assertEqual(["operator-fixture", SYNC], self.allowlist("coordinator"))

    def test_upgrade_reconciles_exact_opt_in_for_newly_installed_profiles(self):
        self.run_init(["--non-interactive", "--workflow-repo", ""])
        other_branch = WIKI_RULE.replace("master", "main")
        other_wiki = WIKI_RULE.replace("/reports.", "/other.")
        self.project_approvals({"architect": [WIKI_RULE], "custom": [WIKI_RULE, other_branch, other_wiki],
                                "developer": [SYNC]})
        output = self.upgrade(["--approve-command", WIKI_RULE])
        self.assertIn(f"Install the profiles required for `{WIKI_RULE}`: custom.", output)
        self.assertEqual([WIKI_RULE], self.allowlist("architect"))
        self.set_allowlist("custom", ["custom-fixture"])

        output = self.upgrade()
        self.assertIn("Verified local command approval for architect, custom", output)
        self.assertEqual(["custom-fixture", WIKI_RULE], self.allowlist("custom"))
        self.assertEqual([], self.allowlist("developer"))
        self.assertEqual([], self.allowlist("default"))

    def test_upgrade_honors_revoked_wiki_approval_first_granted_by_setup(self):
        self.run_init(["--non-interactive", "--workflow-repo", ""])
        self.project_approvals({"architect": [WIKI_RULE]})
        self.upgrade(["--approve-command", WIKI_RULE])

        self.set_allowlist("custom", ["operator-fixture"])
        self.project_approvals({"architect": [WIKI_RULE], "custom": [WIKI_RULE]})
        self.run_init(["--non-interactive"])
        self.assertEqual(["operator-fixture", WIKI_RULE], self.allowlist("custom"))
        self.assertEqual([WIKI_RULE], read_yaml(self.home / command_approvals.OWNERSHIP)["custom"])
        self.assertNotIn("custom", read_yaml(self.home / upgrade_configuration.AUTHORIZATION)[WIKI_RULE])
        self.set_allowlist("custom", ["operator-fixture"])

        for _ in range(2):
            output = self.upgrade()
            self.assertIn("Local command approval missing for custom", output)
            self.assertIn(f"./update.sh --approve-command={shlex.quote(WIKI_RULE)}", output)
            self.assertEqual(["operator-fixture"], self.allowlist("custom"))
            self.assertEqual([WIKI_RULE], self.allowlist("architect"))
        self.upgrade(["--approve-command", WIKI_RULE])
        self.assertEqual(["operator-fixture", WIKI_RULE], self.allowlist("custom"))

    def test_repeated_upgrades_preserve_other_entries_and_revoked_wiki_approval(self):
        self.run_init(["--non-interactive", "--workflow-repo", ""])
        self.project_approvals({"architect": [WIKI_RULE], "developer": [WIKI_RULE]})
        self.set_allowlist("architect", json.dumps(["local-fixture", SYNC]))
        self.set_allowlist("developer", ["developer-fixture", WIKI_RULE])
        self.upgrade(["--approve-command", WIKI_RULE])
        self.set_allowlist("architect", [SYNC, "operator-fixture"])
        for _ in range(2):
            output = self.upgrade()
            self.assertIn("Local command approval missing for architect", output)
            self.assertEqual([SYNC, "operator-fixture"], self.allowlist("architect"))
            self.assertEqual(["developer-fixture", WIKI_RULE], self.allowlist("developer"))

        self.upgrade(["--approve-command", WIKI_RULE])
        self.assertEqual([SYNC, "operator-fixture", WIKI_RULE], self.allowlist("architect"))

    def test_upgrade_requires_exact_declared_command_before_recording_consent(self):
        self.run_init(["--non-interactive", "--workflow-repo", ""])
        self.project_approvals({"architect": [WIKI_RULE]})
        other = WIKI_RULE.replace("master", "main")
        output = self.upgrade(["--approve-command", other], status=1)
        self.assertIn("Declare the exact command", output)
        self.assertEqual([], self.allowlist("architect"))
        self.assertFalse((self.home / upgrade_configuration.AUTHORIZATION).exists())

    def test_field_service_can_opt_in_without_a_template_refresh(self):
        self.run_init(["--non-interactive", "--workflow-repo", ""])
        self.project_approvals({"architect": [WIKI_RULE]})
        with patch.object(command_approvals, "hermes", side_effect=self.hermes), \
                patch.object(command_approvals, "native_approval_probe", return_value=["ok"]), \
                patch.object(sys, "argv", ["update.sh", "--deployment-root", str(self.root), "--approve-command", WIKI_RULE]), \
                redirect_stdout(StringIO()) as output:
            self.assertEqual(0, field_service.main())
        self.assertIn("Verified local command approval for architect", output.getvalue())
        self.assertEqual([WIKI_RULE], self.allowlist("architect"))

    def test_configured_field_service_capture_and_refresh_preserve_only_prompt_edits(self):
        def git(*args):
            return subprocess.check_output(["git", "-C", self.template, *args], text=True).strip()

        for directory in ("scripts", "workflow"):
            shutil.copytree(self.source / directory, self.template / directory,
                            ignore=shutil.ignore_patterns("__pycache__"))
        for launcher in ("env.sh", ".hermes-env.sh", "update.sh", "quota.sh", "setup.sh"):
            shutil.copy2(self.source / launcher, self.template / launcher)
        git("add", ".")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
            "-c", "commit.gpgsign=false", "commit", "-qm", "Installable template")
        self.source = self.template
        self.project_approvals({"architect": [RULE]}, prompt=f"Publish reports with `{RULE}`.\n")
        self.run_init(["--non-interactive", "--workflow-repo", ""])
        baseline = git("rev-parse", "HEAD")
        git("update-ref", PENDING_REF, baseline)
        self.assertEqual(baseline, capture_runtime(self.template, self.home, baseline))
        verify_runtime_capture(self.template, self.home)
        with patch.dict(os.environ, {"HERMES_TEMPLATE_UPDATE_COMMIT": baseline}):
            self.run_install("update", ["--non-interactive"])
        self.assertIn(RULE, self.project_context())
        self.assertEqual([RULE], self.allowlist("architect"))
        self.assertEqual(baseline, capture_runtime(self.template, self.home, baseline))

        live = self.config("architect").with_name("SOUL.md")
        staged = self.home / "kanban-workflow/profiles/architect/SOUL.md"
        edit = live.read_bytes() + b"\nKeep the operator's architecture guidance.\n"
        live.write_bytes(edit)
        captured = capture_runtime(self.template, self.home, baseline)
        self.assertEqual("workflow/architect.md", git("diff", "--name-only", baseline, captured))
        self.assertEqual(edit.decode().strip(), git("show", f"{captured}:workflow/architect.md"))
        self.assertNotIn(DESTINATION, git("show", f"{captured}:workflow/architect.md"))
        git("reset", "--hard", captured)
        for ref in (SOURCE_REF, PENDING_REF, INSTALLED_REF):
            git("update-ref", ref, captured)
        with patch.dict(os.environ, {"HERMES_TEMPLATE_UPDATE_COMMIT": captured}):
            self.run_install("update", ["--non-interactive"])
        self.assertEqual(edit, live.read_bytes())
        self.assertEqual(edit, staged.read_bytes())
        verify_runtime_capture(self.template, self.home)
        self.assertIn(RULE, self.project_context())

        self.project_approvals({"architect": [SYNC]})
        with patch.dict(os.environ, {"HERMES_TEMPLATE_UPDATE_COMMIT": captured}):
            self.run_install("update", ["--non-interactive"])
        self.assertEqual([RULE], self.allowlist("architect"))
        self.run_init(["--non-interactive"])
        self.assertEqual([SYNC], self.allowlist("architect"))
        self.assertEqual(captured, capture_runtime(self.template, self.home, captured))
        self.project_approvals({})
        self.run_init(["--non-interactive"])
        self.assertEqual([], self.allowlist("architect"))
        self.assertEqual(edit, live.read_bytes())
        self.assertEqual(edit, staged.read_bytes())
        verify_runtime_capture(self.template, self.home)

    def test_unconfigured_init_adds_no_exceptions(self):
        output = self.run_init(["--non-interactive", "--workflow-repo", ""])
        self.assertIn("No project command exceptions are configured", output)
        for profile in ("default", "architect", "coordinator", "developer", "reviewer"):
            self.assertEqual([], self.allowlist(profile))

    def test_reconciler_keeps_preexisting_identical_rules_and_legacy_encoded_lists(self):
        self.set_allowlist("architect", json.dumps(["local-fixture", RULE]))
        with patch.object(command_approvals, "hermes") as hermes, \
                patch.object(command_approvals, "native_approval_probe", return_value=["ok"]):
            command_approvals.reconcile_approvals(self.root, {"architect": (RULE,)})
            command_approvals.reconcile_approvals(self.root, {})
        hermes.assert_not_called()
        self.assertEqual(["local-fixture", RULE], json.loads(self.allowlist("architect")))

    def test_project_declarations_require_profiles_and_literal_commands(self):
        for declarations in ({"../architect": [RULE]}, {"architect": RULE}, {"architect": ["git push *"]},
                             {"architect": ["git push origin\ntrue"]}, {"architect": [None]}):
            with self.subTest(declarations=declarations), \
                    patch.object(command_approvals, "read_project_setting", return_value=declarations):
                with self.assertRaises(ValueError):
                    command_approvals.desired_approvals(self.home)

    def check_credential_rejection(self, *, guided):
        secret = "synthetic-approval-secret-marker"
        self.project_approvals({"architect": [f"git push https://example:{secret}@git.example.test/team.git main"]})
        args = [] if guided else ["--non-interactive", "--workflow-repo", ""]
        answers = ["", "", "", "", "local"] if guided else None
        output = self.run_install("init", args, guided_answers=answers, status=1)
        self.assertIn("must not contain credentials or URL userinfo", output)
        self.assertNotIn(secret, output)
        self.assertFalse((self.home / command_approvals.OWNERSHIP).exists())

    def test_guided_setup_rejects_credentials_without_printing_them(self):
        self.check_credential_rejection(guided=True)

    def test_unattended_setup_rejects_credentials_without_printing_them(self):
        self.check_credential_rejection(guided=False)

    @unittest.skipUnless(os.environ.get("TEST_HERMES_APPROVALS_CLI") == "1", "requires Hermes approvals test")
    def test_native_hermes_matches_only_the_literal_rule(self):
        self.set_allowlist("architect", ["operator-fixture"])
        # Default plugin provisioning can outlive the invoking CLI process.
        # Opt out in every fixture profile before the launcher sees the home.
        for profile in ("default", "architect"):
            path = self.config(profile)
            config = read_yaml(path)
            config["security"] = {"allow_lazy_installs": False}
            path.write_text(json.dumps(config))

        binary = shutil.which("hermes")
        self.assertIsNotNone(binary)
        user_home = self.root / "user"
        user_home.mkdir()
        isolated = {
            "PATH": os.pathsep.join((str(Path(binary).parent), os.defpath)),
            "HOME": str(user_home),
            "XDG_CACHE_HOME": str(user_home / ".cache"),
            "XDG_CONFIG_HOME": str(user_home / ".config"),
            "XDG_DATA_HOME": str(user_home / ".local/share"),
            "HERMES_ENABLE_PROJECT_PLUGINS": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        guard = """
from approval.gate import check_all_command_guards, load_permanent_allowlist
from approval.detection.patterns import _approval_key_aliases, detect_dangerous_command
load_permanent_allowlist()
command, exact = payload
_, category, _ = detect_dangerous_command(command)
print("workflow-approval-results:" + json.dumps({
    "category": category,
    "aliases": sorted(_approval_key_aliases(category) - {category}),
    "blocked": not check_all_command_guards(command, "local")["approved"],
    "exact": check_all_command_guards(exact, "local")["approved"],
}))
"""
        flagged = "git reset --hard"
        exact = WIKI_RULE
        with patch.dict(os.environ, isolated, clear=True):
            guard_env = {**environment(self.root, home=self.config("architect").parent),
                         "HERMES_CRON_SESSION": "1"}

            def evaluate():
                return command_approvals.native_approval_probe(self.root, guard, [flagged, exact], env=guard_env)

            baseline = evaluate()
            self.assertTrue(baseline["blocked"])
            self.assertFalse(baseline["exact"])
            self.assertTrue(baseline["aliases"])
            for category in (baseline["category"], *baseline["aliases"],
                             "git push to main/master (default branch)"):
                with self.subTest(category=category), self.assertRaises(ValueError):
                    command_approvals.reconcile_approvals(self.root, {"architect": (category,)})
            with self.assertRaisesRegex(ValueError, "must not contain credentials") as caught:
                command_approvals.reconcile_approvals(
                    self.root, {"architect": ("curl --password synthetic-approval-secret-marker",)},
                )
            self.assertNotIn("synthetic-approval-secret-marker", str(caught.exception))
            self.assertEqual(["operator-fixture"], self.allowlist("architect"))
            self.assertFalse((self.home / command_approvals.OWNERSHIP).exists())

            command_approvals.reconcile_approvals(self.root, {"architect": (RULE,)})
            with patch.object(upgrade_configuration, "desired_approvals", return_value={"architect": (exact,)}):
                upgrade_configuration.reconcile_upgrade(self.root, self.home, approve_command=exact)
            approved = evaluate()
            self.assertTrue(approved["blocked"])
            self.assertTrue(approved["exact"])
            env = environment(self.root)
        self.assertEqual(["operator-fixture", RULE, exact], self.allowlist("architect"))
        commands = (
            ("architect", RULE, 0, "matches command_allowlist"),
            ("architect", exact, 0, "matches command_allowlist"),
            ("architect", RULE.replace("reports/current", "reports/other"), 0, "no guard matched"),
            ("default", RULE, 0, "no guard matched"),
            ("architect", flagged, 2, "dangerous-command pattern"),
        )
        for profile, command, status, detail in commands:
            with self.subTest(profile=profile, command=command):
                result = subprocess.run(["hermes", "-p", profile, "approvals", "test", "--json", "--", command],
                                        cwd=self.root, env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(status, result.returncode, result.stderr)
                self.assertIn(detail, json.loads(result.stdout)["detail"])
