# Copyright (c) 2026

from contextlib import ExitStack, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import command_approvals
import install
import kanban
from deployment import environment, source_checkout
from profile_names import profile_directory
from project_policy import read_yaml


WIKI = "https://github.com/example/disposable.wiki.git"
RULE = f"git push -- {WIKI} HEAD:reports/current"
PROFILES = ("default", "architect", "coordinator", "developer", "reviewer", "custom")


class CommandApprovalsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / ".hermes-local"
        self.template = source_checkout(self.home)
        self.template.mkdir(parents=True)
        (self.home / "config.yaml").write_text("{}\n")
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

    def run_init(self, args, *, guided_answers=None):
        def command(argv, *, env):
            if argv[1:3] == ["profile", "install"]:
                source = Path(argv[3])
                config = self.config(source.name)
                if not config.exists():
                    config.parent.mkdir(parents=True)
                    config.write_text("{}\n")
                (config.parent / "SOUL.md").write_bytes((source / "SOUL.md").read_bytes())

        def refresh(root, env, models, model):
            with patch.object(kanban, "hermes_home", return_value=self.home), \
                    patch.object(kanban, "command", side_effect=command), \
                    patch.object(kanban.shutil, "which", return_value="/fixture/bin/tool"), \
                    patch.object(kanban, "managed_skill_locked", return_value=True):
                kanban.cmd_install(SimpleNamespace(refresh=False, provider="openai-codex",
                                                    codex_model=model, profile_model=list(models.items())))

        with ExitStack() as context:
            for name in ("initialize_workflow", "check_hermes_features", "protect_if_deployed",
                         "show_next_steps", "configure_cron_jobs", "select_github_app", "select_dashboard_port"):
                context.enter_context(patch.object(install, name))
            context.enter_context(patch.object(install, "TEMPLATE", self.template))
            context.enter_context(patch.object(install, "check_prerequisites", return_value=environment(self.root)))
            context.enter_context(patch.object(install, "prepare_board", return_value="default"))
            context.enter_context(patch.object(install, "model_settings", return_value=({}, "fixture")))
            context.enter_context(patch.object(install, "refresh_workflow", side_effect=refresh))
            context.enter_context(patch.object(install, "hermes", side_effect=self.hermes))
            context.enter_context(patch.object(command_approvals, "hermes", side_effect=self.hermes))
            context.enter_context(patch.object(sys.stdin, "isatty", return_value=guided_answers is not None))
            questions = context.enter_context(patch("builtins.input", side_effect=guided_answers or ()))
            output = context.enter_context(redirect_stdout(StringIO()))
            self.assertEqual(0, install.main(["init", *args]))
            if guided_answers is not None:
                self.assertEqual(len(guided_answers), questions.call_count)
        return output.getvalue()

    def check_installed_approval(self, output):
        self.assertIn(f"  architect: {RULE}", output)
        self.assertIn("needs GitHub App settings and a host PEM key", output)
        self.assertIn("GitHub Wiki access is unverified", output)
        for profile in PROFILES:
            self.assertEqual([RULE] if profile == "architect" else [], self.allowlist(profile))
        self.assertIn(RULE, self.config("architect").with_name("SOUL.md").read_text())

    def test_guided_init_installs_only_the_architect_wiki_rule(self):
        self.set_allowlist("custom", [])
        # Repository, base branch, two Field Service options, dashboard access, then Wiki settings.
        output = self.run_init([], guided_answers=["", "", "", "", "local", WIKI, "reports/current"])
        self.check_installed_approval(output)

    def test_unattended_init_keeps_approval_and_operator_entries_on_repeat(self):
        self.set_allowlist("custom", [])
        output = self.run_init(["--non-interactive", "--workflow-repo", "", "--wiki-url", WIKI,
                                "--wiki-branch", "reports/current"])
        self.check_installed_approval(output)
        self.set_allowlist("architect", ["operator-fixture", RULE])
        self.set_allowlist("developer", ["developer-fixture"])
        self.assertIn(RULE, self.run_init(["--non-interactive"]))
        self.assertEqual(["operator-fixture", RULE], self.allowlist("architect"))
        self.assertEqual(["developer-fixture"], self.allowlist("developer"))

        replacement = self.run_init(["--non-interactive", "--wiki-url", WIKI, "--wiki-branch", "reports/next"])
        self.assertIn(f"git push -- {WIKI} HEAD:reports/next", replacement)
        self.assertEqual(["operator-fixture", f"git push -- {WIKI} HEAD:reports/next"], self.allowlist("architect"))
        self.run_init(["--non-interactive", "--wiki-url", "off"])
        self.assertEqual(["operator-fixture"], self.allowlist("architect"))
        self.assertEqual(["developer-fixture"], self.allowlist("developer"))
        self.assertNotIn(WIKI, self.config("architect").with_name("SOUL.md").read_text())

    def test_unconfigured_init_adds_no_exceptions(self):
        output = self.run_init(["--non-interactive", "--workflow-repo", ""])
        self.assertIn("No workflow exceptions are required", output)
        self.assertIn("needs a destination URL and branch", output)
        self.assertNotIn("GitHub Wiki access is unverified", output)
        for profile in ("default", "architect", "coordinator", "developer", "reviewer"):
            self.assertEqual([], self.allowlist(profile))

    def test_reconciler_keeps_preexisting_identical_rules_and_legacy_encoded_lists(self):
        self.set_allowlist("architect", json.dumps(["local-fixture", RULE]))
        with patch.object(command_approvals, "hermes") as hermes:
            command_approvals.reconcile_approvals(self.root, {"architect": (RULE,)})
            command_approvals.reconcile_approvals(self.root, {})
        hermes.assert_not_called()
        self.assertEqual(["local-fixture", RULE], json.loads(self.allowlist("architect")))

    def test_remote_status_does_not_depend_on_an_access_probe(self):
        wiki = {"url": WIKI, "branch": "reports/current"}
        with patch.object(command_approvals, "read_project_config",
                          return_value={"repositories": ["example/disposable"]}), \
                patch.object(command_approvals, "_project_key", side_effect=ValueError("private-key diagnostic")):
            self.assertIn("private host PEM key", command_approvals.wiki_prerequisites(self.home, wiki))
        with patch.object(command_approvals, "read_project_config",
                          return_value={"repositories": ["example/disposable"]}), \
                patch.object(command_approvals, "_project_key"), \
                patch.object(install, "reconcile_approvals"), redirect_stdout(StringIO()) as output:
            install.configure_approvals(self.root, self.home, wiki)
        self.assertIn(RULE, output.getvalue())
        self.assertIn("GitHub Wiki access is unverified", output.getvalue())
        self.assertNotIn("needs GitHub App", output.getvalue())

    def test_literal_rule_rejects_nonwiki_urls_and_branch_patterns(self):
        for url in ("https://user:secret@github.com/example/wiki.wiki.git", WIKI + "?x=y",
                    "https://github.com/example/disposable.git", "https://github.com/example/*.wiki.git"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "literal GitHub HTTPS Wiki URL"):
                command_approvals.desired_approvals({"url": url, "branch": "master"})
        for branch in ("*", "refs/tags/master", "bad..ref", "master && echo unexpected"):
            with self.subTest(branch=branch), self.assertRaisesRegex(ValueError, "Wiki branch name"):
                command_approvals.desired_approvals({"url": WIKI, "branch": branch})

    @unittest.skipUnless(os.environ.get("TEST_HERMES_APPROVALS_CLI") == "1", "requires Hermes approvals test")
    def test_native_hermes_matches_only_the_literal_rule(self):
        self.set_allowlist("architect", ["operator-fixture"])
        command_approvals.reconcile_approvals(self.root, {"architect": (RULE,)})
        self.assertEqual(["operator-fixture", RULE], self.allowlist("architect"))
        commands = (
            ("architect", RULE, 0, "matches command_allowlist"),
            ("architect", RULE.replace("reports/current", "reports/other"), 0, "no guard matched"),
            ("default", RULE, 0, "no guard matched"),
            ("architect", "git reset --hard", 2, "dangerous-command pattern"),
        )
        for profile, command, status, detail in commands:
            with self.subTest(profile=profile, command=command):
                result = subprocess.run(["hermes", "-p", profile, "approvals", "test", "--json", "--", command],
                                        env=environment(self.root), capture_output=True, text=True)
                self.assertEqual(status, result.returncode, result.stderr)
                self.assertIn(detail, json.loads(result.stdout)["detail"])
