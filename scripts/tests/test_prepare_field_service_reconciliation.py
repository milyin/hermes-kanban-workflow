# Copyright (c) 2026

import argparse
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import prepare_field_service_reconciliation as reconciliation


class ReconciliationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.area = Path(temporary.name)
        self.source = self.area / "source"
        self.source.mkdir()
        self.git("init", "-b", "main")
        base = self.commit("Base", "base\n")
        self.git("switch", "-c", "site")
        local = self.commit("Site change", "site\n")
        installed = self.commit("Capture installed tip")
        self.git("switch", "main")
        self.commit("Upstream change", "upstream\n")
        landed = self.commit("Squash reconciliation", "site and upstream\n")
        reviewed = self.git("commit-tree", f"{landed}^{{tree}}", "-p", local, "-p", f"{landed}^",
                            "-m", "Reviewed reconciliation")
        self.git("update-ref", "refs/pull/42/head", reviewed)
        self.upstream = self.commit("Later upstream update", "site and newer upstream\n")
        self.git("switch", "site")
        self.args = argparse.Namespace(repository="example/workflow", branch="main", pr=42, review=123,
                                       installed=installed, reviewed=reviewed, landed=landed,
                                       snapshot=self.area / "installed.bundle", output=self.area / "candidate.bundle")
        self.snapshot()
        self.pull = {"merged": True, "base": {"ref": "main", "repo": {"full_name": "example/workflow"}},
                     "head": {"sha": reviewed}, "merge_commit_sha": landed,
                     "merged_at": "2026-01-02T00:00:00Z", "user": {"id": 1}}
        self.approval = {"id": 123, "state": "APPROVED", "commit_id": reviewed, "author_association": "OWNER",
                         "user": {"id": 2, "login": "reviewer"}, "submitted_at": "2026-01-01T00:00:00Z",
                         "html_url": "https://github.com/example/workflow/pull/42#pullrequestreview-123"}
        self.reviews = [self.approval]
        self.access = {"permission": "admin", "role_name": "admin", "user": self.approval["user"]}
        self.assertEqual(self.git("merge-base", installed, landed), base)

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.source), *reconciliation.MERGE_IDENTITY, *args], text=True,
        ).strip()

    def commit(self, message, content=None):
        if content is not None:
            (self.source / "shared").write_text(content)
        self.git("add", ".")
        self.git("commit", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def snapshot(self):
        self.git("bundle", "create", str(self.args.snapshot), "HEAD")

    def prepare(self):
        run = subprocess.run

        def fixture_run(command, **options):
            if command[:2] == ["gh", "api"]:
                self.assertEqual(command[2:4], ["--hostname", "github.com"])
                responses = {"repos/example/workflow/pulls/42": self.pull,
                             "repos/example/workflow/pulls/42/reviews": [self.reviews],
                             "repos/example/workflow/collaborators/reviewer/permission": self.access}
                response = responses[command[-1]]
                if response is None:
                    raise subprocess.CalledProcessError(1, command, stderr="gh: Resource not accessible (HTTP 403)")
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps(response))
            upstream = "https://github.com/example/workflow.git"
            if upstream in command:
                command = [str(self.source) if part == upstream else part for part in command]
                command[command.index("protocol.https.allow=always")] = "protocol.file.allow=always"
            return run(command, **options)

        argv = [argument for name, value in vars(self.args).items() for argument in (f"--{name}", str(value))]
        stdout, stderr = StringIO(), StringIO()
        with patch.object(subprocess, "run", side_effect=fixture_run), patch.object(sys, "argv", ["prepare", *argv]), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            status = reconciliation.main()
        return status, stdout.getvalue(), stderr.getvalue()

    def assert_rejected(self, reason):
        status, stdout, stderr = self.prepare()
        self.assertEqual(1, status, stdout + stderr)
        self.assertIn(reason, stderr)
        self.assertFalse(self.args.output.exists())
        return stderr

    def test_candidate_keeps_both_parents_and_merges_later_upstream(self):
        status, stdout, stderr = self.prepare()
        self.assertEqual(0, status, stderr)
        report = json.loads(stdout)
        self.assertIn("CONFLICT (content): Merge conflict in shared", report["direct_conflict"])
        self.assertEqual(self.upstream, report["upstream_checked"])
        self.assertEqual(self.args.installed, self.git("rev-parse", "HEAD"))
        self.assertEqual("", self.git("status", "--porcelain"))
        self.git("bundle", "verify", str(self.args.output))
        self.git("fetch", str(self.args.output), report["ref"])
        self.assertEqual(f"{report['candidate']} {self.args.installed} {self.args.landed}",
                         self.git("rev-list", "--parents", "-n", "1", "FETCH_HEAD"))
        self.assertEqual(self.git("rev-parse", f"{self.args.landed}^{{tree}}"),
                         self.git("rev-parse", "FETCH_HEAD^{tree}"))
        self.assertEqual(self.git("rev-parse", f"{self.upstream}^{{tree}}"),
                         self.git("merge-tree", "--write-tree", "FETCH_HEAD", self.upstream))

    def test_refuses_a_mismatched_reviewed_tree(self):
        reviewed = self.git("commit-tree", f"{self.upstream}^{{tree}}", "-p", self.args.reviewed, "-m", "Different tree")
        self.git("update-ref", "refs/pull/42/head", reviewed)
        self.args.reviewed = self.pull["head"]["sha"] = self.approval["commit_id"] = reviewed
        self.assert_rejected("reviewed and landed trees differ")

    def test_refuses_unverified_review_evidence(self):
        for changes in ({"id": 456}, {"state": "DISMISSED"}, {"commit_id": self.args.landed},
                        {"user": self.pull["user"]}, {"submitted_at": "2026-01-03T00:00:00Z"}):
            with self.subTest(changes=changes), patch.dict(self.approval, changes):
                self.assert_rejected("does not record an independent approval")
        self.reviews.append(dict(self.approval, id=456, state="CHANGES_REQUESTED"))
        self.assert_rejected("approval was superseded")

    def test_refuses_read_and_triage_approvals_for_exact_head(self):
        for affiliation in ("MEMBER", "COLLABORATOR"):
            for role in ("read", "triage"):
                with self.subTest(affiliation=affiliation, role=role), \
                        patch.dict(self.approval, author_association=affiliation), \
                        patch.dict(self.access, permission="read", role_name=role):
                    self.assert_rejected("does not verify Write or higher repository access")

    def test_accepts_maintain_approval_from_effective_write_permission(self):
        self.access.update(permission="write", role_name="maintain")
        status, stdout, stderr = self.prepare()
        self.assertEqual(0, status, stderr)
        self.assertEqual(self.approval["html_url"], json.loads(stdout)["approval"])

    def test_refuses_permission_evidence_for_a_different_account(self):
        self.access["user"] = {"id": 3, "login": "reviewer"}
        self.assert_rejected("does not verify Write or higher repository access")

    def test_refuses_when_permission_lookup_is_unavailable(self):
        self.access = None
        self.assert_rejected("HTTP 403")

    def test_refuses_landing_mismatch_in_github_record(self):
        self.pull["merge_commit_sha"] = self.upstream
        self.assert_rejected("GitHub does not attest")

    def test_refuses_a_snapshot_for_a_different_installed_commit(self):
        self.args.installed = self.git("rev-parse", "HEAD^")
        self.assert_rejected("snapshot HEAD does not match")

    def test_refuses_uncovered_local_changes_after_clean_reviewed_merge(self):
        (self.source / "local-only").write_text("independent change\n")
        self.args.installed = self.commit("Uncovered local change")
        self.snapshot()
        self.assertIn("local-only", self.assert_rejected("uncovered local changes"))

    def test_refuses_and_reports_real_reviewed_merge_conflict(self):
        self.args.installed = self.commit("Conflicting local change", "different site setting\n")
        self.snapshot()
        self.assertIn("Merge conflict in shared", self.assert_rejected("still conflict"))
