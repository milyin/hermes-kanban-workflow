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


REPO = "example/component"
IDENTITY = {"app_id": "123", "slug": "example-app"}
LEGACY_CONFIG = {**IDENTITY, "repositories": [REPO]}


class GitHubAppTest(unittest.TestCase):
    def set_up_bound_project(self, root):
        root = Path(root).resolve()
        home = root / ".hermes-local"
        checkout = workprompts.initialize(root / ".hermes-kanban-project-workflow")
        workprompts.register(home, checkout)
        settings = checkout / "github-app.yaml"
        settings.write_text(json.dumps(LEGACY_CONFIG))
        return home, settings

    def test_explicit_legacy_config_remains_available_to_unbound_install(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"HERMES_KANBAN_HOME": temporary}):
            path = Path(temporary) / "explicit-config.json"
            config = {**IDENTITY, "private_key": str(path.with_suffix(".pem"))}
            path.touch(mode=0o600)
            path.write_text(json.dumps({**config, "repositories": [REPO]}))
            self.assertEqual(config, github_app.load_config(path))

    def test_bound_install_does_not_fall_back_to_legacy_configs(self):
        with tempfile.TemporaryDirectory() as temporary:
            home, settings = self.set_up_bound_project(temporary)
            settings.unlink()
            legacy = {**LEGACY_CONFIG, "private_key": str(home / "legacy.pem")}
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
            self.assertEqual({**IDENTITY, "private_key": str(key)}, github_app.load_config(path))
            subprocess.run(["git", "init", "--quiet", "--template=", str(home.parent)], check=True)
            with self.assertRaisesRegex(ValueError, "outside Git"):
                github_app.load_config(path)

    def test_requests_only_selected_repository_and_permissions(self):
        repository = "other/component"
        for config in (LEGACY_CONFIG, IDENTITY):
            with self.subTest(config=config), patch.object(github_app, "sign", return_value="jwt"), \
                    patch.object(github_app, "api", side_effect=[
                        {"slug": "example-app"},
                        {"app_slug": "example-app", "id": 8},
                        {"token": "app-token", "permissions": {"contents": "write"}},
                    ]) as api:
                token = github_app.installation_token(config, repository, required_permissions=("contents",))
                self.assertEqual("app-token", token)
                self.assertEqual((f"/repos/{repository}/installation", "jwt"), api.call_args_list[1].args)
                api.assert_called_with("/app/installations/8/access_tokens", "jwt", {
                    "repositories": ["component"], "permissions": {"contents": "write"},
                })

    def test_scoped_publication_requires_github_to_grant_repository_access(self):
        error = github_app.GitHubError("/repos/other/repo/installation", 404)
        with patch.object(github_app, "sign", return_value="jwt"), \
                patch.object(github_app, "api", side_effect=[{"slug": "example-app"}, error]) as api:
            with self.assertRaisesRegex(github_app.GitHubError, "HTTP 404"):
                github_app.installation_token(IDENTITY, "other/repo")
        self.assertEqual(2, api.call_count)

    def test_invalid_repo_stops_before_signing(self):
        with patch.object(github_app, "sign") as sign, self.assertRaisesRegex(ValueError, "owner/repo"):
            github_app.installation_token(IDENTITY, "invalid")
        sign.assert_not_called()

    def test_deployment_mints_an_unrestricted_installation_token(self):
        config = {**IDENTITY, "installation_id": 8}
        for repository, discovery in ((REPO, f"/repos/{REPO}/installation"),
                                      (None, "/app/installations/8")):
            with self.subTest(discovery=discovery), patch.object(github_app, "sign", return_value="jwt"), \
                    patch.object(github_app, "api", side_effect=[
                        {"slug": "example-app"}, {"app_slug": "example-app", "id": 8},
                        {"token": "app-token"},
                    ]) as api:
                self.assertEqual("app-token", github_app.deployment_token(config, repository))
                self.assertEqual((discovery, "jwt"), api.call_args_list[1].args)
                api.assert_called_with("/app/installations/8/access_tokens", "jwt", {})

    def test_default_installation_discovery_fetches_all_pages_and_skips_suspended_installs(self):
        suspended = {"app_slug": "example-app", "id": 1, "suspended_at": "2026-01-01T00:00:00Z"}
        active = {"app_slug": "example-app", "id": 8}
        with patch.object(github_app, "sign", return_value="jwt"), \
                patch.object(github_app, "api", side_effect=[
                    {"slug": "example-app"}, [suspended] * 100, [active], {"token": "app-token"},
                ]) as api:
            self.assertEqual("app-token", github_app.deployment_token(LEGACY_CONFIG))
        self.assertEqual(["/app", "/app/installations?per_page=100&page=1",
                          "/app/installations?per_page=100&page=2", "/app/installations/8/access_tokens"],
                         [call.args[0] for call in api.call_args_list])

    def test_managed_tokens_use_discovered_installations_and_honor_default_override(self):
        example = {"app_slug": "example-app", "id": 8, "account": {"login": "Example"}}
        other = {"app_slug": "example-app", "id": 9, "account": {"login": "Other"}}
        for config, alternate_owner in ((IDENTITY, "other"), ({**IDENTITY, "installation_id": 9}, "example")):
            with self.subTest(config=config), patch.object(github_app, "sign", return_value="jwt"), \
                    patch.object(github_app, "api", side_effect=[
                        {"slug": "example-app"}, [other, example], {"token": "default"}, {"token": "alternate"},
                    ]) as api:
                self.assertEqual(("default", {alternate_owner: "alternate"}), github_app.deployment_tokens(config))
                default_id = config.get("installation_id", 8)
                self.assertEqual(f"/app/installations/{default_id}/access_tokens", api.call_args_list[2].args[0])

    def test_managed_codex_receives_app_auth_for_the_installation(self):
        with patch.object(github_app, "configured", return_value=True), \
                patch.object(github_app, "load_config", return_value=IDENTITY), \
                patch.object(github_app, "deployment_tokens", return_value=("fixture-token", {})), \
                profile_github.codex_environment(
                    {"PATH": os.environ["PATH"], "GH_TOKEN": "personal"}, Path("/fixture"),
                    require_app=True,
                ) as env:
            self.assertEqual("fixture-token", env["GH_TOKEN"])
            config = Path(env["GH_CONFIG_DIR"])
            self.assertTrue(config.is_dir())
            self.assertEqual(config, Path(env["GIT_EXEC_PATH"]))
            self.assertTrue(os.access(config / "git-remote-https", os.X_OK))
            result = subprocess.run(["git", "config", "--list"], env=env, text=True, capture_output=True, check=True)
            self.assertNotIn("fixture-token", result.stdout)
            self.assertNotIn("Authorization: Basic", result.stdout)
        self.assertFalse(config.exists())

    def test_managed_codex_selects_the_installation_for_each_repository_owner(self):
        installations = [{"app_slug": "example-app", "id": 8, "account": {"login": "example"}},
                         {"app_slug": "example-app", "id": 9, "account": {"login": "other"}}]
        responses = [{"slug": "example-app"}, installations, {"token": "default-fixture"}, {"token": "other-fixture"}]
        with tempfile.TemporaryDirectory() as path, patch.object(profile_github, "app_config", return_value=IDENTITY), \
                patch.object(github_app, "sign", return_value="jwt"), \
                patch.object(github_app, "api", side_effect=responses) as api:
            binary = Path(path) / "gh"
            binary.write_text('#!/bin/sh\ntest -z "${HERMES_GITHUB_INSTALLATION_TOKENS:-}" || exit 1\nprintf "%s" "$GH_TOKEN"\n')
            binary.chmod(0o700)
            environment = {**os.environ, "PATH": f"{path}{os.pathsep}{os.environ['PATH']}"}
            with profile_github.codex_environment(environment, Path(path), require_app=True) as env:
                def gh(*args):
                    return subprocess.check_output(["gh", *args], env=env, cwd=path, text=True)

                self.assertEqual("default-fixture", gh("api", "/installation/repositories"))
                self.assertEqual("other-fixture", gh("pr", "view", "-R", "other/component", "10"))
                self.assertEqual("other-fixture", gh("api", "repos/other/component/pulls/10"))
                self.assertEqual("other-fixture", gh("pr", "view", "https://github.com/other/component/pull/10"))
                with patch.dict(os.environ, env):
                    self.assertEqual("other-fixture", profile_github.worker_token("other/another-granted-repo"))
            self.assertEqual(["/app", "/app/installations?per_page=100&page=1",
                              "/app/installations/8/access_tokens", "/app/installations/9/access_tokens"],
                             [call.args[0] for call in api.call_args_list])

    def test_configured_gh_fails_before_invoking_cli_when_app_auth_fails(self):
        with tempfile.TemporaryDirectory() as path, patch.object(github_app, "configured", return_value=True), \
                patch.object(profile_github.shutil, "which", return_value="/usr/bin/gh"), \
                patch.object(profile_github, "mint", side_effect=ValueError("App authentication failed")), \
                patch.object(profile_github, "gh_repository", return_value=None), \
                patch.object(profile_github.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "App authentication failed"):
                profile_github.cli(Path(path), "gh", ["issue", "list"])
        run.assert_not_called()

    def test_https_transport_uses_the_app_for_wiki_and_preserves_other_hosts(self):
        with patch.dict(os.environ, {"HERMES_GIT_EXEC_PATH": "/git-core"}), \
                patch.object(profile_github.os, "execve") as execute:
            mint = Mock(return_value="fixture-token")
            profile_github.https_transport(mint, "origin", "https://personal@github.com/owner/project.wiki.git")
            mint.assert_called_once_with("owner/project")
            command, argv, env = execute.call_args.args
            self.assertEqual("/git-core/git-remote-https", command)
            self.assertEqual("https://github.com/owner/project.wiki.git", argv[-1])
            self.assertIn("Authorization: Basic ", env["GIT_CONFIG_PARAMETERS"])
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
            (code / "project_policy.py").write_text("def read_project_setting(home, filename): return None\n")
            (code / "github_app.py").write_text(
                "from contextlib import nullcontext\n"
                "def configured(home): return True\n"
                "def app_callback(): return nullcontext()\n"
                "def load_config(path): return {'repositories': ['example/test']}\n"
                "def deployment_token(config, repo): return 'fixture-token'\n"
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
                ["bash", "-c", '. "$1"; git -c http.https://github.com/example/test.wiki.git.extraHeader=personal '
                 'ls-remote https://github.com/example/test.wiki.git', "architect",
                 str(code / "github-shell.sh")],
                cwd=path, text=True, capture_output=True, env={**os.environ, "GIT_EXEC_PATH": path},
            )
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual(f"{'a' * 40}\trefs/heads/master\n", result.stdout)

            subprocess.run(["git", "init", "--quiet", path], check=True)
            subprocess.run(["git", "-C", path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "commit", "--quiet", "--allow-empty", "-m", "Test"], check=True)
            redirect = subprocess.run(
                ["bash", "-c", '. "$1"; git push -- https://github.com/example/test.wiki.git HEAD:master',
                 "architect", str(code / "github-shell.sh")], cwd=path, text=True, capture_output=True,
                env={**os.environ, "GIT_EXEC_PATH": path, "GIT_CONFIG_COUNT": "1",
                     "GIT_CONFIG_KEY_0": "url.https://elsewhere.test/.pushInsteadOf",
                     "GIT_CONFIG_VALUE_0": "https://github.com/"},
            )
            self.assertNotEqual(0, redirect.returncode)
            self.assertIn("Git rewrote the pre-approved GitHub push URL", redirect.stderr)

    def test_native_gh_inherits_terminal_streams_and_discards_personal_repo_override(self):
        with patch.dict(os.environ, {"GH_REPO": "personal/elsewhere", "GH_DEBUG": "api"}), \
                patch.object(github_app, "configured", return_value=True), \
                patch.object(profile_github.shutil, "which", return_value="/usr/bin/gh"), \
                patch.object(profile_github, "mint", return_value="app-token") as mint, \
                patch.object(profile_github.subprocess, "run", return_value=Mock(returncode=0)) as run:
            args = ["pr", "checks", "4", "--repo", "other/component", "--watch"]
            self.assertEqual(0, profile_github.cli(Path("/fixture"), "gh", args))
            mint.assert_called_once_with(Path("/fixture"), "other/component")
            self.assertEqual((["/usr/bin/gh", *args],), run.call_args.args)
            self.assertEqual({"env"}, run.call_args.kwargs.keys())
            self.assertNotIn("GH_REPO", run.call_args.kwargs["env"])
            self.assertNotIn("GH_DEBUG", run.call_args.kwargs["env"])
            self.assertNotIn("GH_PROMPT_DISABLED", run.call_args.kwargs["env"])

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

    def test_run_captures_output_when_requested(self):
        with patch.object(github_app.subprocess, "run", return_value=github_app.subprocess.CompletedProcess(
                ["git"], 0, stdout="sample\n", stderr="")):
            self.assertEqual("sample", github_app.run(["git"], env={}, capture=True))
            self.assertIsNone(github_app.run(["git"], env={}))

    def test_run_preserves_the_failure_diagnostic_and_redacts_the_token(self):
        result = subprocess.CompletedProcess(["gh"], 1, stdout="", stderr="Merge blocked by required checks (app-token)")
        with patch.object(github_app.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(ValueError, r"Merge blocked by required checks \(\[redacted\]\)"):
                github_app.run(["gh"], env={"GH_TOKEN": "app-token"})
