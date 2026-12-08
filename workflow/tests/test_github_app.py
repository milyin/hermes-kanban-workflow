# Copyright (c) 2026

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import github_app
import profile_github
import workprompts
from worker_github import developer_environment


REPO = "example/component"
CONFIG = {"app_id": "123", "slug": "example-app", "repositories": [REPO]}


class GitHubAppTest(unittest.TestCase):
    def set_up_bound_project(self, root):
        root = Path(root).resolve()
        home = root / ".hermes-local"
        checkout = workprompts.initialize(root / ".hermes-kanban-project-workflow")
        workprompts.register(home, checkout)
        settings = checkout / "github-app.yaml"
        settings.write_text(json.dumps(CONFIG))
        return home, settings

    def test_explicit_legacy_config_remains_available_to_unbound_install(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"HERMES_KANBAN_HOME": temporary}):
            path = Path(temporary) / "explicit-config.json"
            legacy = {**CONFIG, "private_key": str(path.with_suffix(".pem"))}
            path.touch(mode=0o600)
            path.write_text(json.dumps(legacy))
            self.assertEqual(legacy, github_app.load_config(path))

    def test_bound_install_does_not_fall_back_to_legacy_configs(self):
        with tempfile.TemporaryDirectory() as temporary:
            home, settings = self.set_up_bound_project(temporary)
            settings.unlink()
            legacy = {**CONFIG, "private_key": str(home / "legacy.pem")}
            deployed = home / "kanban-workflow/github-app.yaml"
            explicit = home / "explicit-config.json"
            for path in (deployed, explicit):
                path.touch(mode=0o600)
                path.write_text(json.dumps(legacy))
            with patch.dict(os.environ, {"HERMES_KANBAN_HOME": str(home)}):
                with self.assertRaisesRegex(ValueError, "has no github-app.yaml"):
                    github_app.load_config(deployed)
                with self.assertRaisesRegex(ValueError, "bound project workflow checkout"):
                    github_app.load_config(explicit)

    def test_bound_config_requires_private_credentials_outside_git(self):
        with tempfile.TemporaryDirectory() as temporary:
            home, settings = self.set_up_bound_project(temporary)
            path = home / "kanban-workflow/github-app.yaml"
            key = home / github_app.PROJECT_KEY
            with self.assertRaisesRegex(ValueError, "host-only file"):
                github_app.load_config(path)
            key.parent.mkdir(mode=0o700)
            key.touch()
            key.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "mode 0600"):
                github_app.load_config(path)
            key.unlink()
            repository_key = settings.with_suffix(".pem")
            repository_key.touch(mode=0o600)
            key.symlink_to(repository_key)
            with self.assertRaisesRegex(ValueError, "regular file"):
                github_app.load_config(path)
            key.unlink()
            os.link(repository_key, key)
            with self.assertRaisesRegex(ValueError, "without hard links"):
                github_app.load_config(path)
            key.unlink()
            key.touch(mode=0o600)
            key.parent.chmod(0o755)
            with self.assertRaisesRegex(ValueError, "mode 0700"):
                github_app.load_config(path)
            key.parent.chmod(0o700)
            self.assertEqual(str(key), github_app.load_config(path)["private_key"])
            subprocess.run(["git", "init", "--quiet", "--template=", str(home.parent)], check=True)
            with self.assertRaisesRegex(ValueError, "outside Git"):
                github_app.load_config(path)

    def test_requests_only_selected_repository_and_permissions(self):
        with patch.object(github_app, "sign", return_value="jwt"), patch.object(github_app, "api", side_effect=[
            {"slug": "example-app"},
            {"app_slug": "example-app", "id": 8},
            {"token": "app-token", "permissions": {"contents": "write"}},
        ]) as api:
            token = github_app.installation_token(CONFIG, REPO, required_permissions=("contents",))
        self.assertEqual("app-token", token)
        api.assert_called_with("/app/installations/8/access_tokens", "jwt", {
            "repositories": ["component"], "permissions": {"contents": "write"},
        })

    def test_disallowed_repo_stops_before_signing(self):
        with patch.object(github_app, "sign") as sign, self.assertRaisesRegex(ValueError, "allowlist"):
            github_app.installation_token(CONFIG, "other/repo")
        sign.assert_not_called()

    def test_deployment_mints_an_unrestricted_installation_token(self):
        for config, discovery in ((CONFIG, f"/repos/{REPO}/installation"),
                                  ({**CONFIG, "installation_id": 8}, "/app/installations/8")):
            with self.subTest(discovery=discovery), patch.object(github_app, "sign", return_value="jwt"), \
                    patch.object(github_app, "api", side_effect=[
                        {"slug": "example-app"}, {"app_slug": "example-app", "id": 8},
                        {"token": "app-token"},
                    ]) as api:
                self.assertEqual("app-token", github_app.deployment_token(config))
                self.assertEqual((discovery, "jwt"), api.call_args_list[1].args)
                api.assert_called_with("/app/installations/8/access_tokens", "jwt", {})

    def test_managed_codex_receives_app_auth_for_the_installation(self):
        with patch.object(github_app, "configured", return_value=True), \
                patch.object(github_app, "load_config", return_value=CONFIG), \
                patch.object(github_app, "deployment_token", return_value="fixture-token"), \
                developer_environment({"PATH": os.environ["PATH"], "GH_TOKEN": "personal"}, []) as env:
            self.assertEqual("fixture-token", env["GH_TOKEN"])
            config = Path(env["GH_CONFIG_DIR"])
            self.assertTrue(config.is_dir())
            self.assertEqual(config, Path(env["GIT_EXEC_PATH"]))
            self.assertTrue(os.access(config / "git-remote-https", os.X_OK))
            result = subprocess.run(["git", "config", "--list"], env=env, text=True, capture_output=True, check=True)
            self.assertNotIn("fixture-token", result.stdout)
            self.assertNotIn("Authorization: Basic", result.stdout)
        self.assertFalse(config.exists())

    def test_configured_gh_fails_before_invoking_cli_when_app_auth_fails(self):
        with tempfile.TemporaryDirectory() as path, patch.object(github_app, "configured", return_value=True), \
                patch.object(profile_github.shutil, "which", return_value="/usr/bin/gh"), \
                patch.object(profile_github, "mint", side_effect=ValueError("App authentication failed")), \
                patch.object(profile_github.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "App authentication failed"):
                profile_github.cli(Path(path), "gh", ["issue", "list"])
        run.assert_not_called()

    def test_https_transport_uses_the_app_for_wiki_and_preserves_other_hosts(self):
        with patch.dict(os.environ, {"HERMES_GIT_EXEC_PATH": "/git-core"}), \
                patch.object(profile_github.os, "execve") as execute:
            mint = Mock(return_value="fixture-token")
            profile_github.https_transport(mint, "origin", "https://personal@github.com/owner/project.wiki.git")
            mint.assert_called_once_with()
            command, argv, env = execute.call_args.args
            self.assertEqual("/git-core/git-remote-https", command)
            self.assertEqual("https://github.com/owner/project.wiki.git", argv[-1])
            self.assertTrue(any(value.startswith("Authorization: Basic ") for value in env.values()))
            mint.reset_mock()
            profile_github.https_transport(mint, "origin", "https://elsewhere.test/owner/project.git")
            mint.assert_not_called()
            self.assertEqual(os.environ, execute.call_args.args[2])

    def test_git_dispatches_the_wiki_transport_from_a_profile_shell(self):
        source = Path(profile_github.__file__).parent
        with tempfile.TemporaryDirectory() as path:
            home = Path(path) / ".hermes-local"
            code = home / "kanban-workflow/code"
            shutil.copytree(source / "code/github-bin", code / "github-bin")
            shutil.copyfile(source / "code/github-shell.sh", code / "github-shell.sh")
            shutil.copyfile(source / "profile_github.py", code / "profile_github.py")
            (code / "github_app.py").write_text(
                "from contextlib import nullcontext\n"
                "def configured(home): return True\n"
                "def app_callback(): return nullcontext()\n"
                "def load_config(path): return {}\n"
                "def deployment_token(config): return 'fixture-token'\n"
            )
            python = home / "workflow-venv/bin/python"
            python.parent.mkdir(parents=True)
            python.symlink_to(sys.executable)
            transport = Path(path) / "git-remote-https"
            transport.write_text(
                '#!/bin/sh\n'
                'test "$2" = https://github.com/example/test.wiki.git || exit 1\n'
                'header=$(git config --get-urlmatch http.extraHeader "$2")\n'
                'test "$header" = "Authorization: Basic eC1hY2Nlc3MtdG9rZW46Zml4dHVyZS10b2tlbg==" || exit 2\n'
                'read -r request\n'
                'test "$request" = capabilities || exit 3\n'
                'printf "\\n"\n'
                'read -r request\n'
                'test "$request" = list || exit 4\n'
                'printf "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa refs/heads/master\\n\\n"\n'
            )
            transport.chmod(0o700)
            result = subprocess.run(
                ["bash", "-c", '. "$1"; git ls-remote https://github.com/example/test.wiki.git', "architect",
                 str(code / "github-shell.sh")],
                cwd=path, text=True, capture_output=True, env={**os.environ, "GIT_EXEC_PATH": path},
            )
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual(f"{'a' * 40}\trefs/heads/master\n", result.stdout)

    def test_approval_opt_in_appends_only_write_keys_for_deployment_profiles(self):
        import deployment

        with tempfile.TemporaryDirectory() as path, patch.object(deployment, "hermes") as hermes:
            root = Path(path)
            home = root / ".hermes-local"
            architect = home / "profiles/architect"
            architect.mkdir(parents=True)
            (home / "config.yaml").write_text("command_allowlist: [some-local-rule]\n")
            (architect / "config.yaml").write_text(json.dumps({"command_allowlist": list(profile_github.APPROVALS)}))
            profile_github.approve_writes(home)
            hermes.assert_called_once_with(root, "config", "set", "command_allowlist",
                                           json.dumps(["some-local-rule", *profile_github.APPROVALS]), profile="default")

    def test_worker_stops_before_opening_credentials(self):
        with patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_123"}):
            with self.assertRaisesRegex(ValueError, "outside the worker"):
                github_app.load_config("/nonexistent/config")

    def test_publication_callback_accepts_the_developer_terminal_environment(self):
        with patch.dict(os.environ, {"HERMES_DELEGATED_CHILD_CONTEXT": "/project/.hermes-local"}):
            with github_app.app_callback():
                github_app.host_only()
            with self.assertRaisesRegex(ValueError, "outside the worker"):
                github_app.host_only()

    def test_github_cli_receives_only_app_authentication(self):
        personal = {
            "GH_TOKEN": "personal", "GITHUB_TOKEN": "personal2", "GH_CONFIG_DIR": "/personal",
            "GH_ENTERPRISE_TOKEN": "personal3", "GH_DEBUG": "api", "HTTPS_PROXY": "http://proxy.test",
        }
        with patch.dict(os.environ, personal), patch.object(github_app, "installation_token", return_value="app-token"), \
                patch.object(github_app, "run", return_value="") as run:
            github_app.gh(CONFIG, REPO, ["pr", "ready", "8"])
        args = run.call_args.args[0]
        env = run.call_args.kwargs["env"]
        self.assertEqual(["gh", "pr", "ready", "8", "--repo", REPO], args)
        self.assertEqual("app-token", env["GH_TOKEN"])
        self.assertNotEqual("/personal", env["GH_CONFIG_DIR"])
        for key in personal.keys() - {"GH_TOKEN", "GH_CONFIG_DIR"}:
            self.assertNotIn(key, env)
        self.assertNotIn("app-token", args)

    def test_merge_requires_exact_head_and_known_method(self):
        invalid = [
            ["pr", "merge", "8", "--squash"],
            ["pr", "merge", "8", "--admin", "--match-head-commit", "a" * 40],
            ["pr", "ready", "https://github.com/elsewhere/project/pull/8"],
        ]
        for args in invalid:
            with self.subTest(args=args), patch.object(github_app, "installation_token") as token:
                with self.assertRaises(ValueError):
                    github_app.gh(CONFIG, REPO, args)
                token.assert_not_called()

    def test_legacy_issue_close_uses_scoped_app_authentication(self):
        args = ["issue", "close", "8", "--reason", "completed"]
        with patch.object(github_app, "installation_token", return_value="app-token") as token, \
                patch.object(github_app, "run", return_value="") as run:
            github_app.gh(CONFIG, REPO, args)
        token.assert_called_once_with(CONFIG, REPO, required_permissions=("issues",))
        self.assertEqual(["gh", *args, "--repo", REPO], run.call_args.args[0])

    def test_legacy_push_checks_checkout_rewrites_before_authentication(self):
        with patch.object(github_app, "run", return_value="git@example.test:example/component"), \
                patch.object(github_app, "installation_token") as token:
            with self.assertRaisesRegex(ValueError, "rewrites"):
                github_app.push(CONFIG, REPO, "a" * 40, "kanban/t_a")
        token.assert_not_called()

    def test_legacy_run_captures_output_for_existing_host_tools(self):
        with patch.object(github_app.subprocess, "run", return_value=github_app.subprocess.CompletedProcess(
                ["git"], 0, stdout="sample\n", stderr="")):
            self.assertEqual("sample", github_app.run(["git"], env={}, capture=True))
            self.assertIsNone(github_app.run(["git"], env={}))

    def test_push_is_exact_nonforced_and_isolated_from_candidate_config(self):
        candidate = "a" * 40
        with tempfile.TemporaryDirectory() as temp:
            checkout = Path(temp)
            common = checkout / ".git"
            (common / "objects").mkdir(parents=True)
            with patch.dict(os.environ, {"GIT_TRACE_CURL": "1", "GIT_CONFIG_COUNT": "2",
                                         "HTTPS_PROXY": "http://proxy.test", "GH_TOKEN": "personal"}), \
                    patch.object(github_app, "run", side_effect=[str(common), "", ""]) as run:
                github_app.push_candidate(checkout, REPO, candidate, "kanban/t_a", "app-token")
            args = run.call_args.args[0]
            env = run.call_args.kwargs["env"]
            self.assertEqual(["--", f"https://github.com/{REPO}.git", f"{candidate}:refs/heads/kanban/t_a"], args[-3:])
            self.assertTrue(all("force" not in arg and "app-token" not in arg for arg in args))
            self.assertNotEqual(str(checkout), args[2])
            self.assertEqual(str(common / "objects"), env["GIT_ALTERNATE_OBJECT_DIRECTORIES"])
            self.assertTrue(env["HERMES_APP_GIT_HEADER"].startswith("Authorization: Basic "))
            for key in ("GIT_TRACE_CURL", "GIT_CONFIG_COUNT", "HTTPS_PROXY", "GH_TOKEN"):
                self.assertNotIn(key, env)
