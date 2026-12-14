# Copyright (c) 2026

import json
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest
import yaml
from unittest.mock import patch

import github_app
import github_app_setup
from upgrade_configuration import reconcile_upgrade
import workprompts


SETTINGS = {"app_id": "123", "slug": "workflow-app"}


def git(checkout, *args):
    return subprocess.run(["git", "-C", str(checkout), *args], check=True, capture_output=True, text=True).stdout.strip()


class GitHubAppSetupTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.home = root / ".hermes-local"
        self.repository = workprompts.initialize(root / ".hermes-kanban-project-workflow")
        workprompts.register(self.home, self.repository)
        self.settings = self.repository / "github-app.yaml"
        self.host_key = self.home / github_app.PROJECT_KEY
        self.source = root / "download.pem"
        self.source.write_bytes(self.generate_key())

    def generate_key(self):
        return subprocess.run(["openssl", "genrsa", "1024"], check=True, capture_output=True).stdout

    def setup_app(self, config=SETTINGS, **kwargs):
        return github_app_setup.configure_github_app(self.home, config, **kwargs)

    def test_migration_preserves_staged_edits_and_is_idempotent(self):
        self.settings.write_text(json.dumps({**SETTINGS, "repositories": ["example/old"]}))
        git(self.repository, "add", "github-app.yaml")
        git(self.repository, "commit", "-m", "Record legacy App settings")
        staged = self.repository / "staged.txt"
        staged.write_text("Operator work")
        git(self.repository, "add", staged.name)
        revision = workprompts.migrate_github_app_repositories(self.repository)
        self.assertEqual("github-app.yaml", git(self.repository, "diff-tree", "--no-commit-id", "--name-only", "-r", revision))
        self.assertEqual(SETTINGS, yaml.safe_load(self.settings.read_text()))
        self.assertEqual(staged.name, git(self.repository, "diff", "--cached", "--name-only"))
        self.assertIsNone(workprompts.migrate_github_app_repositories(self.repository))
        self.assertEqual(revision, git(self.repository, "rev-parse", "HEAD"))

    def test_migration_does_not_overwrite_uncommitted_app_settings(self):
        original = {**SETTINGS, "repositories": ["example/old"]}
        self.settings.write_text(json.dumps(original))
        git(self.repository, "add", "github-app.yaml")
        git(self.repository, "commit", "-m", "Record legacy App settings")
        draft = {**original, "installation_id": 789}
        self.settings.write_text(json.dumps(draft))
        with self.assertRaisesRegex(ValueError, "local or staged changes"):
            workprompts.migrate_github_app_repositories(self.repository)
        self.assertEqual(draft, json.loads(self.settings.read_text()))
        self.assertEqual(original, json.loads(git(self.repository, "show", "HEAD:github-app.yaml")))

    def test_reconfiguring_same_app_removes_saved_repository_list(self):
        self.setup_app(key_path=self.source)
        self.settings.write_text(json.dumps({**SETTINGS, "repositories": ["example/old"]}))
        git(self.repository, "add", "github-app.yaml")
        git(self.repository, "commit", "-m", "Record legacy App settings")
        key_inode = self.host_key.stat().st_ino
        self.setup_app()
        self.assertEqual(SETTINGS, yaml.safe_load(git(self.repository, "show", "HEAD:github-app.yaml")))
        self.assertEqual(key_inode, self.host_key.stat().st_ino)

    def test_import_commits_only_public_settings_and_only_copies_key_to_host(self):
        staged = self.repository / "staged.txt"
        staged.write_text("Operator work")
        git(self.repository, "add", "--", staged.name)
        dirty = self.repository / "developer/prompt.md"
        dirty.write_text("Operator draft")
        self.assertEqual(self.source, github_app_setup.validate_private_key(self.source))
        commit = self.setup_app(key_path=self.source)
        self.assertEqual(commit, git(self.repository, "rev-parse", "HEAD"))
        self.assertEqual("github-app.yaml", git(self.repository, "diff-tree", "--no-commit-id", "--name-only", "-r", commit))
        self.assertEqual(staged.name, git(self.repository, "diff", "--cached", "--name-only"))
        self.assertEqual("Operator draft", dirty.read_text())
        self.assertEqual(SETTINGS, yaml.safe_load(git(self.repository, "show", "HEAD:github-app.yaml")))
        self.assertEqual(0o600, stat.S_IMODE(self.host_key.stat().st_mode))
        self.assertEqual(0o700, stat.S_IMODE(self.host_key.parent.stat().st_mode))
        self.assertTrue(self.host_key.read_bytes() == self.source.read_bytes())
        self.assertEqual(str(self.host_key), github_app.load_config(self.home / "kanban-workflow/github-app.yaml")["private_key"])
        self.assertFalse(any(self.repository.glob("*.pem")))
        before = self.host_key.stat()
        self.assertEqual(commit, self.setup_app(key_path=self.source))
        self.assertEqual(before.st_ino, self.host_key.stat().st_ino)

    def test_public_config_and_key_only_import_preserve_existing_json_draft(self):
        revision = self.setup_app()
        self.assertFalse(self.host_key.exists())
        draft = json.dumps({**SETTINGS, "app_id": 123}, separators=(",", ":"))
        self.settings.write_text(draft)
        self.assertEqual(revision, self.setup_app(key_path=self.source, key_only=True))
        self.assertEqual(draft, self.settings.read_text())
        self.assertEqual(revision, git(self.repository, "rev-parse", "HEAD"))
        changed = {**SETTINGS, "slug": "another-app"}
        with self.assertRaisesRegex(ValueError, "settings changed"):
            self.setup_app(changed, key_path=self.source, key_only=True)

    def test_invalid_key_or_config_and_conflicting_json_leave_existing_state_intact(self):
        revision = self.setup_app(key_path=self.source)
        original_key = self.host_key.read_bytes()
        original_settings = self.settings.read_bytes()
        invalid_key = self.source.with_suffix(".invalid.pem")
        invalid_key.write_bytes(b"not an RSA key. DO NOT LOG ME")
        changed = {**SETTINGS, "slug": "another-app"}
        with self.assertRaisesRegex(ValueError, "RSA private key") as error:
            self.setup_app(changed, key_path=invalid_key)
        self.assertNotIn("DO NOT LOG ME", str(error.exception))
        with self.assertRaisesRegex(ValueError, "accepts app_id and slug"):
            self.setup_app({**changed, "private_key": str(self.source)}, key_path=self.source)
        self.assertEqual(original_settings, self.settings.read_bytes())
        self.settings.write_text('{"operator":"draft"}')
        git(self.repository, "add", "--", self.settings.name)
        self.source.write_bytes(self.generate_key())
        with self.assertRaisesRegex(ValueError, "local or staged changes"):
            self.setup_app(changed, key_path=self.source)
        self.assertEqual('{"operator":"draft"}', self.settings.read_text())
        self.assertEqual(revision, git(self.repository, "rev-parse", "HEAD"))
        self.assertTrue(original_key == self.host_key.read_bytes())

    def test_existing_key_requires_new_pem_when_app_id_changes(self):
        revision = self.setup_app(key_path=self.source)
        changed = {**SETTINGS, "app_id": "456"}
        with self.assertRaisesRegex(ValueError, "App ID requires its own PEM"):
            self.setup_app(changed)
        with self.assertRaisesRegex(ValueError, "App ID requires its own PEM"):
            self.setup_app(changed, key_path=self.source)
        self.assertEqual(revision, git(self.repository, "rev-parse", "HEAD"))
        self.assertEqual(SETTINGS, yaml.safe_load(self.settings.read_text()))
        self.source.write_bytes(self.generate_key())
        self.assertNotEqual(revision, self.setup_app(changed, key_path=self.source))
        self.assertEqual(changed, yaml.safe_load(self.settings.read_text()))

    def test_git_commit_failure_keeps_original_key_and_removes_host_stage(self):
        self.setup_app(key_path=self.source)
        previous = self.host_key.read_bytes()
        self.source.write_bytes(self.generate_key())
        with patch.object(workprompts, "_commit_prompts", side_effect=ValueError("test Git failure")):
            with self.assertRaisesRegex(ValueError, "test Git failure"):
                self.setup_app({**SETTINGS, "slug": "new-app"}, key_path=self.source)
        self.assertTrue(previous == self.host_key.read_bytes())
        self.assertEqual(SETTINGS, yaml.safe_load(self.settings.read_text()))
        self.assertEqual([self.host_key], list(self.host_key.parent.iterdir()))

    def test_credentials_directory_symlink_never_writes_key_into_checkout(self):
        self.host_key.parent.symlink_to(self.repository, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "credentials directory"):
            self.setup_app(key_path=self.source)
        self.assertFalse((self.repository / self.host_key.name).exists())
        self.assertFalse(self.settings.exists())

    def test_key_install_failure_preserves_existing_key_and_allows_key_only_retry(self):
        self.setup_app(key_path=self.source)
        previous = self.host_key.read_bytes()
        self.source.write_bytes(self.generate_key())
        changed = {**SETTINGS, "slug": "new-app"}
        with patch.object(Path, "replace", side_effect=OSError("test filesystem failure")):
            with self.assertRaisesRegex(ValueError, "public settings are saved.*Retry the private key import"):
                self.setup_app(changed, key_path=self.source)
        self.assertTrue(previous == self.host_key.read_bytes())
        revision = git(self.repository, "rev-parse", "HEAD")
        self.assertEqual(changed, yaml.safe_load(git(self.repository, "show", "HEAD:github-app.yaml")))
        self.assertEqual(revision, self.setup_app(changed, key_path=self.source, key_only=True))
        self.assertTrue(self.host_key.read_bytes() == self.source.read_bytes())


class LegacyAppUpdateTest(unittest.TestCase):
    def test_update_removes_only_the_repo_list_from_active_host_config(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            home = root / ".hermes-local"
            path = home / "kanban-workflow/github-app.yaml"
            path.parent.mkdir(parents=True)
            settings = {**SETTINGS, "private_key": str(root / "test.pem"), "installation_id": 789}
            path.touch(mode=0o600)
            path.write_text(json.dumps({**settings, "repositories": ["example/old"]}))
            reconcile_upgrade(root, home)
            self.assertEqual(settings, yaml.safe_load(path.read_text()))
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
