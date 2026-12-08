import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import codex_runner
import kanban
import repository


class PublishedCheckoutTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.primary = self.root / 'primary'
        self.alternate = self.primary / 'target' / 'publish'
        self.primary.mkdir()
        self.git(self.primary, 'init', '-b', 'kanban/t_123')
        (self.primary / '.gitignore').write_text('/target/\n')
        self.git(self.primary, 'add', '.gitignore')
        self.git(self.primary, 'commit', '-m', 'base')
        self.base = self.git(self.primary, 'rev-parse', 'HEAD')
        self.alternate.parent.mkdir()
        self.git(self.primary, 'clone', '--quiet', '.', str(self.alternate))
        for path in (self.primary, self.alternate):
            self.git(path, 'remote', 'set-url' if path == self.alternate else 'add',
                     'origin', 'https://github.com/example/project.git')
        self.git(self.alternate, 'commit', '--allow-empty', '-m', 'published')
        self.head = self.git(self.alternate, 'rev-parse', 'HEAD')
        self.work = dict(cwd=str(self.primary), repository='example/project', target='example/project',
                         initial_pr=None, push_branch='kanban/t_123', push_repository=None,
                         base_branch='develop')
        self.pr = dict(url='https://github.com/example/project/pull/1', state='OPEN',
                       headRefName='kanban/t_123', baseRefName='develop', headRefOid=self.head,
                       headRepository={'nameWithOwner': 'example/project'}, mergeable='MERGEABLE',
                       isDraft=True, body='## Verification\nTested')
        self.artifact = self.alternate.parent / 'test.log'
        self.artifact.write_text('verification evidence')
        self.report: dict[str, Any] = dict(status='ready', summary='Published', verification='Tested',
                                          pr_url=self.pr['url'], verification_checkout='target/publish',
                                          artifacts=['target/test.log'])

    def git(self, path, *args):
        return subprocess.check_output(['git', '-C', str(path), '-c', 'user.name=Test',
                                        '-c', 'user.email=test@example.invalid', *args], text=True).strip()

    def finish(self):
        with patch.object(repository, 'read_pr', return_value=self.pr):
            return codex_runner.finish(self.root, self.work, 'thread', {'status': 'completed'}, self.report, False, None)

    def test_published_head_must_include_the_approved_base_and_previous_head(self):
        self.git(self.primary, 'commit', '--allow-empty', '-m', 'Independent history')
        divergent = self.git(self.primary, 'rev-parse', 'HEAD')
        self.git(self.alternate, 'fetch', str(self.primary), 'HEAD')
        self.git(self.primary, 'reset', '--hard', self.base)
        self.work['base_sha'] = divergent
        self.assertIn(f'does not include the approved base {divergent}', self.finish()['reason'])
        self.work.update(base_sha=self.base, verified_head_sha=divergent)
        self.assertIn(f'does not include the previous checkout head {divergent}', self.finish()['reason'])

    def test_declared_published_checkout_hands_off_without_touching_primary(self):
        result = self.finish()
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['metadata']['head_sha'], self.head)
        self.assertEqual(result['metadata']['verification_checkout'], str(self.alternate))
        self.assertEqual(result['artifacts'], [str(self.artifact)])
        self.assertEqual(self.git(self.primary, 'rev-parse', 'HEAD'), self.base)
        output = io.StringIO()
        with patch.object(kanban, 'card_dir', return_value=self.root), \
                patch.object(repository, 'read_pr', return_value=self.pr), contextlib.redirect_stdout(output):
            kanban.cmd_inspect(SimpleNamespace())
        self.assertEqual(json.loads(output.getvalue())['head_sha'], self.head)

    def test_stale_primary_without_declaration_keeps_recovery_evidence(self):
        self.report['verification_checkout'] = None
        result = self.finish()
        self.assertEqual(result['status'], 'blocked')
        for value in (self.base, self.head, str(self.primary)):
            self.assertIn(value, result['reason'])
        self.assertEqual(result['metadata']['pr_url'], self.pr['url'])
        self.assertEqual(result['artifacts'], [str(self.artifact)])

    def test_dirty_primary_is_rejected_and_preserved(self):
        dirty = self.primary / 'local.txt'
        dirty.write_text('keep this')
        self.assertIn('Uncommitted', self.finish()['reason'])
        self.assertEqual(dirty.read_text(), 'keep this')
        self.assertEqual(self.git(self.primary, 'rev-parse', 'HEAD'), self.base)

    def test_divergent_primary_is_rejected_and_preserved(self):
        self.git(self.primary, 'commit', '--allow-empty', '-m', 'local-only')
        diverged = self.git(self.primary, 'rev-parse', 'HEAD')
        result = self.finish()
        self.assertEqual(result['status'], 'blocked')
        self.assertIn(diverged, result['reason'])
        self.assertEqual(self.git(self.primary, 'rev-parse', 'HEAD'), diverged)

    def test_wrong_pr_identity_is_rejected(self):
        for field, unexpected in [('url', 'https://github.com/other/project/pull/1'),
                                  ('baseRefName', 'other'), ('headRefName', 'other'),
                                  ('headRepository', {'nameWithOwner': 'other/project'})]:
            with self.subTest(field=field), patch.dict(self.pr, {field: unexpected}):
                result = self.finish()
                self.assertEqual(result['status'], 'blocked')
                self.assertNotIn('pr_url', result['metadata'])
                self.assertEqual(self.git(self.primary, 'rev-parse', 'HEAD'), self.base)

    def test_wrong_checkout_repository_is_rejected(self):
        self.git(self.alternate, 'remote', 'set-url', 'origin', 'https://github.com/other/project.git')
        self.assertIn('different repository', self.finish()['reason'])

    def test_checkout_outside_workspace_is_rejected(self):
        self.report['verification_checkout'] = '..'
        self.assertIn('inside', self.finish()['reason'])

    def test_dirty_alternate_is_rejected(self):
        (self.alternate / 'leftover').touch()
        self.assertIn('Uncommitted', self.finish()['reason'])

    def test_published_head_change_is_rejected_even_with_declared_checkout(self):
        self.pr['headRefOid'] = 'e' * 40
        result = self.finish()
        self.assertEqual(result['status'], 'blocked')
        for value in (self.head, self.pr['headRefOid'], str(self.alternate)):
            self.assertIn(value, result['reason'])

    def test_pr_without_url_is_discovered_but_not_certified_at_wrong_head(self):
        self.report.update(pr_url=None, verification_checkout=None)
        real_command = repository.command

        def command(args, **kwargs):
            return json.dumps([self.pr]) if args[0] == 'gh' else real_command(args, **kwargs)

        with patch.object(repository, 'command', side_effect=command):
            result = self.finish()
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['metadata']['pr_url'], self.pr['url'])
