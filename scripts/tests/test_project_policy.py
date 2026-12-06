# Copyright (c) 2026

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import project_policy
import workprompts


class ProjectPolicyTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / ".hermes-local"
        self.checkout = workprompts.initialize(self.root / ".hermes-kanban-project-workflow")
        workprompts.register(self.home, self.checkout)
        self.name = "codex-sandbox.yaml"
        self.path = self.checkout / self.name

    def read(self):
        return project_policy.read_project_setting(self.home, self.name)

    def test_reads_current_file_without_git_or_a_runtime_snapshot(self):
        receipt = self.home / "kanban-workflow/approved-project-policy.json"
        receipt.write_text("obsolete snapshot")
        self.assertIsNone(self.read())
        for data in ({"filesystem": "workspace"}, {"filesystem": "read-only"}):
            self.path.write_text(json.dumps(data))
            self.assertEqual(data, self.read())
        self.path.unlink()
        self.assertIsNone(self.read())
        self.assertEqual("obsolete snapshot", receipt.read_text())

    def test_missing_binding_and_missing_checkout_are_distinct(self):
        self.assertIsNone(project_policy.read_project_setting(self.root / "other-home", self.name))
        self.checkout.rename(self.root / "moved-checkout")
        with self.assertRaisesRegex(ValueError, "checkout is unavailable"):
            self.read()

    def test_validates_each_file_independently(self):
        (self.checkout / "github-app.yaml").write_text("invalid")
        for text, expected in (("{", "valid YAML"), ("null", "YAML mapping"), ("[]", "YAML mapping")):
            with self.subTest(text=text):
                self.path.write_text(text)
                with self.assertRaisesRegex(ValueError, expected):
                    self.read()
        self.path.write_text('{"filesystem": "workspace"}')
        self.assertEqual({"filesystem": "workspace"}, self.read())

    def test_requires_regular_files(self):
        target = self.root / "outside.json"
        target.write_text("{}")
        self.path.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "regular YAML file"):
            self.read()
        self.path.unlink()
        os.mkfifo(self.path)
        with self.assertRaisesRegex(ValueError, "regular YAML file"):
            self.read()


    def test_reads_source_and_release_settings_from_the_workflow(self):
        path = self.checkout / "repositories.yaml"
        path.write_text("""
operator: Maintainer
repositories:
  Example/Service:
    source_url: Upstream/Service
    base_branch: develop
    path: components/service
    approvers: [Maintainer]
  example/client:
    base_branch: main
    final_branch: release
""")
        policy = project_policy.project_repositories(self.home)
        service, client = policy["repositories"]
        self.assertEqual("Maintainer", policy["operator"])
        self.assertEqual(("example/service", "upstream/service", "develop", "components/service"),
                         (service["url"], service["source_url"], service["final_branch"], service["path"]))
        self.assertEqual("release", client["final_branch"])

    def test_rejects_checkout_paths_outside_the_card(self):
        path = self.checkout / "repositories.yaml"
        for directory in ("../escape", "/absolute", "component/.git"):
            with self.subTest(directory=directory):
                path.write_text(json.dumps({"repositories": {
                    "example/service": {"base_branch": "main", "path": directory},
                }}))
                with self.assertRaisesRegex(ValueError, "repository-relative"):
                    project_policy.project_repositories(self.home)
