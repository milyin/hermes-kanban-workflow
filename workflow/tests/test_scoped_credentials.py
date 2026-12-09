import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import github_app
import profile_github as pg
import scratch_session

REPO = 'example/scratch'
CONFIG = {'repositories': ['example/production', REPO]}


class ScratchCredentials(unittest.TestCase):
    def test_isolated_session_rejects_a_token_without_test_repository_access(self):
        with tempfile.TemporaryDirectory() as path, patch.dict(os.environ, {"GH_TOKEN": "fixture"}), \
             patch.object(pg.subprocess, "run", return_value=subprocess.CompletedProcess(
                 [], 0, stdout="example/production\n")) as run:
            home = Path(path) / ".hermes-local"
            with self.assertRaisesRegex(ValueError, "has no access"):
                scratch_session.run(home, REPO, ["hermes", "gateway", "run"])
            self.assertFalse(home.exists())
            self.assertEqual(1, run.call_count)

    def test_isolated_session_removes_inherited_git_transport_and_binds_the_home(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as path, \
             patch.dict(os.environ, {"GH_TOKEN": "fixture", "GIT_EXEC_PATH": "/session-helper"}):
            home = Path(path) / ".hermes-local"
            credential_file = home / pg.SCRATCH_SESSION_FILE

            def child(command, *, env, **kwargs):
                if command[:2] == ["gh", "api"]:
                    self.assertEqual("fixture", env["GH_TOKEN"])
                    return subprocess.CompletedProcess(command, 0, stdout=f"example/production\n{REPO}\n")
                self.assertEqual((REPO, "fixture"), pg.scratch_transport(home))
                self.assertIsNone(pg.scratch_transport(home.parent))
                self.assertNotIn("GH_TOKEN", env)
                self.assertNotIn("GIT_EXEC_PATH", env)
                self.assertEqual(0o600, credential_file.stat().st_mode & 0o777)
                return subprocess.CompletedProcess(command, 0)

            # The launcher checks the real ancestry. The checkout itself is deliberately Git-owned.
            with patch.object(Path, "exists", return_value=False), \
                 patch.object(scratch_session.subprocess, "run", side_effect=child):
                self.assertEqual(0, scratch_session.run(home, REPO, ["hermes", "gateway", "run"]))
            self.assertFalse(credential_file.exists())

    def test_isolated_transport_refuses_other_repositories_and_wikis(self):
        url = f"https://github.com/{REPO}.wiki.git"
        env = {"HERMES_GIT_EXEC_PATH": "/git-core"}
        with patch.dict(os.environ, env, clear=True), \
             patch.object(pg.os, "execve") as execute:
            pg.https_transport(lambda repo: "fixture", "origin", url, scratch_target=REPO)
            self.assertNotIn("GH_TOKEN", execute.call_args.args[2])
            with self.assertRaisesRegex(ValueError, "outside the isolated test repository"):
                pg.https_transport(lambda repo: "fixture", "origin",
                                   "https://github.com/example/production.git", scratch_target=REPO)
            execute.assert_called_once()

    def test_scoped_host_transport_does_not_select_same_owner_production(self):
        with patch.object(pg, 'app_config', return_value=CONFIG), \
             patch.object(pg, 'scratch_repository', create=True, return_value=REPO), \
             patch.object(github_app, 'installation_token', return_value='scratch-only') as scoped, \
             patch.object(github_app, 'deployment_token', return_value='full'):
            repo = pg.repository_for_url('https://github.com/example/scratch.wiki.git')
            self.assertEqual('scratch-only', pg.mint(Path('/unused'), repo))
            scoped.assert_called_once_with(CONFIG, REPO)

    def test_scoped_worker_both_transports_have_no_full_installation_token(self):
        with tempfile.TemporaryDirectory() as path, \
             patch.object(pg, 'app_config', return_value=CONFIG), \
             patch.object(pg, 'scratch_repository', create=True, return_value=REPO), \
             patch.object(github_app, 'installation_token', return_value='scratch-only') as scoped, \
             patch.object(github_app, 'deployment_tokens', return_value=('full', {})) as full:
            with pg.codex_environment({'PATH': '/usr/bin:/bin'}, Path(path), require_app=True, repository=REPO) as env:
                self.assertEqual('scratch-only', env['GH_TOKEN'])
                self.assertNotIn(pg.INSTALLATION_TOKENS, env)
                with patch.dict('os.environ', env, clear=True):
                    self.assertEqual('scratch-only', pg.worker_token(REPO))
            scoped.assert_called_once_with(CONFIG, REPO)
            full.assert_not_called()
