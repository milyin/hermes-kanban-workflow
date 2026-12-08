# Copyright (c) 2026

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime_packages as packages


class RuntimePackageTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.template = self.root / "template"
        self.home = self.root / "home"
        for path in packages.BUILTINS.values():
            self.write(self.template / path, b"# Managed module\n")
        for role in packages.PROFILE_DISTRIBUTIONS:
            self.write(self.template / "workflow" / "skills" / role / "SKILL.md", b"Managed skill\n")
        self.code = self.home / packages.CODE_ROOT
        self.skill = self.home / packages.SKILL_ROOTS["developer"]

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
        return path

    def install(self):
        packages.deploy(packages.prepare(self.template, self.home))

    def legacy_profile(self, role):
        staging = self.home / "kanban-workflow" / "profiles" / role
        self.write(staging / "distribution.yaml", packages.distribution_yaml(role).encode())
        self.write(staging / "SOUL.md", b"Managed legacy staging\n")

    def test_installs_complete_trees_and_builtins_with_relative_aliases(self):
        script = self.write(self.template / "workflow/code/helpers/run", b"#!/usr/bin/env bash\n")
        script.chmod(0o755)
        self.write(self.template / "workflow/code/helpers/__pycache__/x.py", b"ignored")
        self.write(self.template / "workflow/code/a.pyo", b"ignored")
        self.write(self.template / "workflow/skills/developer/data/example.bin", b"\x00\xff")
        credentials = self.write(self.home / "kanban-workflow/credentials/github-app.pem", b"Host credential")
        self.assertIsNone(packages.read_ownership(self.home))
        self.install()
        for name in packages.BUILTINS:
            alias = self.code.parent / name
            canonical = self.code / name
            self.assertTrue(alias.is_symlink())
            self.assertEqual(Path("code") / name, alias.readlink())
            self.assertFalse(canonical.is_symlink())
            self.assertEqual(canonical.read_bytes(), alias.read_bytes())
        self.assertEqual(0o700, (self.code / "helpers/run").stat().st_mode & 0o777)
        self.assertFalse((self.code / "helpers/__pycache__").exists())
        self.assertFalse((self.code / "a.pyo").exists())
        self.assertEqual(b"\x00\xff", (self.skill / "data/example.bin").read_bytes())
        self.assertEqual(b"Host credential", credentials.read_bytes())
        ownership = packages.read_ownership(self.home)
        self.assertEqual("workflow/code/helpers/run", ownership["kanban-workflow/code/helpers/run"])
        self.assertEqual("workflow/skills/developer/data/example.bin",
                         ownership["profiles/developer/skills/hermes-kanban-developer/data/example.bin"])
        self.assertNotIn("kanban-workflow/project.py", ownership)

    def test_preflight_refuses_unrelated_code_and_skills_even_when_empty(self):
        for root in (self.code, self.skill):
            with self.subTest(root=root):
                root.mkdir(parents=True, exist_ok=True)
                with self.assertRaisesRegex(ValueError, "without installer ownership"):
                    self.install()
                self.assertEqual([], list(root.iterdir()))
                self.assertIsNone(packages.read_ownership(self.home))
                root.rmdir()

    def test_legacy_requires_staged_evidence_and_preserves_unrecorded_assets(self):
        original = self.write(self.skill / "SKILL.md", b"Old skill\n")
        local = self.write(self.skill / "operator.txt", b"Manual addition\n")
        flat = self.write(self.code.parent / "project.py", b"Old managed module\n")
        with self.assertRaisesRegex(ValueError, "without installer ownership"):
            self.install()
        self.legacy_profile("developer")
        self.install()
        self.assertEqual(b"Managed skill\n", original.read_bytes())
        self.assertTrue(flat.is_symlink())
        self.assertEqual(b"Manual addition\n", local.read_bytes())
        self.assertNotIn(local.relative_to(self.home).as_posix(), packages.read_ownership(self.home))

    def test_managed_removal_preserves_unknown_and_adopts_exact_matching_assets(self):
        obsolete = self.write(self.template / "workflow/skills/developer/old.txt", b"old")
        self.install()
        unrelated = self.write(self.skill / "personal.txt", b"local")
        contributed = self.write(self.skill / "contributed.txt", b"captured into source")
        self.write(self.template / "workflow/skills/developer/contributed.txt", contributed.read_bytes())
        obsolete.unlink()
        for retired_source in packages.RETIRED_BUILTINS.values():
            (self.template / retired_source).unlink()
        self.install()
        self.assertFalse((self.skill / "old.txt").exists())
        self.assertEqual(b"local", unrelated.read_bytes())
        self.assertEqual(b"captured into source", contributed.read_bytes())
        self.assertIn(contributed.relative_to(self.home).as_posix(), packages.read_ownership(self.home))
        for retired_name in packages.RETIRED_BUILTINS:
            self.assertFalse((self.code / retired_name).exists())
            self.assertFalse((self.code.parent / retired_name).is_symlink())
            self.assertNotIn((packages.CODE_ROOT / retired_name).as_posix(), packages.read_ownership(self.home))

    def test_retiring_architect_skill_removes_owned_files_and_preserves_local_files(self):
        source = self.template / "workflow/skills/architect"
        self.write(source / "reference.md", b"Packaged reference\n")
        self.install()
        skill = self.home / packages.SKILL_ROOTS["architect"]
        self.assertTrue((skill / "SKILL.md").is_file())
        local = self.write(skill / "operator.txt", b"Local reference\n")

        (source / "SKILL.md").unlink()
        self.install()
        self.assertEqual([local], list(skill.iterdir()))
        self.assertEqual(b"Local reference\n", local.read_bytes())
        self.assertFalse(any(name.startswith(packages.SKILL_ROOTS["architect"].as_posix() + "/")
                             for name in packages.read_ownership(self.home)))
        self.install()
        self.assertEqual([local], list(skill.iterdir()))

    def test_unowned_destination_collision_leaves_state_untouched(self):
        self.install()
        previous = (self.home / packages.OWNERSHIP_FILE).read_bytes()
        unrelated = self.write(self.code / "helper.py", b"local")
        self.write(self.template / "workflow/code/helper.py", b"different bytes")
        with self.assertRaisesRegex(ValueError, "replace an unowned file"):
            self.install()
        self.assertEqual(b"local", unrelated.read_bytes())
        self.assertEqual(previous, (self.home / packages.OWNERSHIP_FILE).read_bytes())

    def test_source_links_and_unsafe_existing_aliases_are_rejected(self):
        private = self.write(self.root / "private.pem", b"Secret")
        source = self.template / "workflow/skills/developer/secret.txt"
        for hardlink in (False, True):
            with self.subTest(hardlink=hardlink):
                if hardlink:
                    os.link(private, source)
                else:
                    source.symlink_to(private)
                with self.assertRaisesRegex(ValueError, "single-link regular managed file"):
                    self.install()
                source.unlink()
        self.code.parent.mkdir(parents=True)
        alias = self.code.parent / "project.py"
        alias.symlink_to(private)
        with self.assertRaisesRegex(ValueError, "alias is occupied"):
            self.install()
        self.assertEqual(private, alias.readlink())
        self.assertIsNone(packages.read_ownership(self.home))

    def test_nested_git_directory_does_not_enter_managed_package(self):
        metadata = self.write(self.template / "workflow/code/helpers/.git/config", b"Local Git config")
        with self.assertRaisesRegex(ValueError, "cannot contain Git metadata"):
            self.install()
        self.assertTrue(metadata.is_file())
        self.assertIsNone(packages.read_ownership(self.home))

    def test_destination_parent_symlink_does_not_redirect_managed_writes(self):
        self.install()
        sentinel = self.write(self.root / "external/keep.txt", b"Host state")
        (self.code / "helpers").symlink_to(sentinel.parent, target_is_directory=True)
        self.write(self.template / "workflow/code/helpers/new.txt", b"New package source")
        with self.assertRaisesRegex(ValueError, "Expected a regular directory"):
            self.install()
        self.assertEqual([sentinel], list(sentinel.parent.iterdir()))
        self.assertEqual(b"Host state", sentinel.read_bytes())

    def test_interrupted_deployment_is_retryable(self):
        real_write = packages.write_atomic

        def interrupted(path, content, mode):
            if path.name == "repository.py":
                raise OSError("interrupted")
            real_write(path, content, mode)

        with patch.object(packages, "write_atomic", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.install()
        state = packages.read_state(self.home)
        self.assertIn("kanban-workflow/code/repository.py", state["pending_files"])
        self.assertEqual({}, state["files"])
        self.assertFalse((self.code / "repository.py").exists())
        self.install()
        self.assertIsNone(packages.read_state(self.home)["pending_files"])
        self.assertTrue((self.code.parent / "project.py").is_symlink())
