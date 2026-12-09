import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import github_app
import profile_github as pg

REPO = 'example/scratch'
CONFIG = {'repositories': ['example/production', REPO]}


class ScratchCredentials(unittest.TestCase):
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
