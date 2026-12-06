# Copyright (c) 2026

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from codex_session import WorkflowError
import github_app
import publication


REPO = "example/component"
WORKSPACE = "example/workspace"
BRANCH = "kanban/t_a"
CARD = "t_a"
POLICY = {
    "repositories": [{"url": REPO, "base_branch": "main"}, {"url": WORKSPACE, "base_branch": "main"}],
}


def git(workspace, *args):
    return subprocess.run(
        ["git", "-C", str(workspace), *args], check=True, capture_output=True, text=True,
    ).stdout.strip()


def reference(branch, sha):
    return {"ref": f"refs/heads/{branch}", "object": {"type": "commit", "sha": sha}}


class DraftRemote:
    def __init__(self, base, repo=REPO, *, branch=BRANCH):
        self.base = base
        self.base_branch = "main"
        self.predecessor = None
        self.repo = repo
        self.branch = branch
        self.head = None
        self.pr = None
        self.writes = []
        self.timeout_after_create = False
        self.ignore_evidence_update = False
        self.head_after_evidence = None

    def request(self, path, token, body=None, *, method=None):
        prefix = f"/repos/{self.repo}"
        if path == f"{prefix}/git/ref/heads/{self.base_branch}":
            return reference(self.base_branch, self.base)
        if path == f"{prefix}/pulls/9" and self.predecessor:
            return self.predecessor
        if path == f"{prefix}/git/ref/heads/{self.branch}":
            if self.head:
                return reference(self.branch, self.head)
            raise github_app.GitHubError(path, 404)
        if path.startswith(f"{prefix}/pulls?"):
            return [{"number": 7}] if self.pr is not None else []
        if path == f"{prefix}/pulls/7":
            if method == "PATCH":
                if set(body) != {"body"}:
                    raise AssertionError(body)
                self.writes.append(("evidence", body["body"]))
                if not self.ignore_evidence_update:
                    self.pr["body"] = body["body"]
                if self.head_after_evidence:
                    self.head = self.pr["head"]["sha"] = self.head_after_evidence
            return self.pr
        if path == f"{prefix}/pulls" and body:
            self.writes.append(("draft", body))
            self.create_draft(body["body"])
            if self.timeout_after_create:
                raise github_app.GitHubError(path)
            return self.pr
        raise AssertionError(path)

    def push(self, checkout, repository, sha, branch, token):
        if repository != self.repo or branch != self.branch:
            raise AssertionError((repository, branch))
        self.writes.append(("push", sha))
        self.head = sha
        if self.pr:
            self.pr["head"]["sha"] = sha

    def create_draft(self, body=""):
        self.pr = {
            "number": 7, "html_url": f"https://github.com/{self.repo}/pull/7",
            "state": "open", "draft": True, "user": {"login": "example-app[bot]", "type": "Bot"},
            "body": body,
            "base": {"ref": self.base_branch, "sha": self.base, "repo": {"full_name": self.repo}},
            "head": {"ref": self.branch, "sha": self.head, "repo": {"full_name": self.repo}},
        }


class PublishCandidateTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.checkout = Path(folder.name).resolve()
        git(self.checkout, "init", "-b", "main")
        git(self.checkout, "config", "user.email", "test@example.com")
        git(self.checkout, "config", "user.name", "Hermes test")
        git(self.checkout, "config", "commit.gpgsign", "false")
        git(self.checkout, "config", "core.hooksPath", "/dev/null")
        git(self.checkout, "remote", "add", "origin", f"https://github.com/{REPO}")
        git(self.checkout, "commit", "--allow-empty", "-m", "Base")
        self.base = git(self.checkout, "rev-parse", "HEAD")
        git(self.checkout, "commit", "--allow-empty", "-m", "Candidate")
        self.head = git(self.checkout, "rev-parse", "HEAD")
        self.evidence = {
            "name": "component", "mode": "pr", "repository": f"https://github.com/{REPO}",
            "target": REPO, "checkout": str(self.checkout), "head_sha": self.head, "base_sha": self.base,
            "base_branch": "main", "push_branch": BRANCH, "pr_url": None,
        }
        self.remote = DraftRemote(self.base)
        for name, kwargs in (
            ("load_config", {"return_value": {"slug": "example-app"}}),
            ("installation_token", {"return_value": "token"}),
            ("api", {"side_effect": self.remote.request}),
            ("push_candidate", {"side_effect": self.remote.push}),
        ):
            patcher = patch.object(github_app, name, **kwargs)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

    def publish(self, changes=None):
        return publication.publish_candidate(POLICY, {**self.evidence, **(changes or {})}, CARD, "Card title")

    def test_first_publication_and_exact_retry(self):
        published = self.publish()
        self.assertEqual(self.head, published["published_head_sha"])
        self.assertEqual(f"https://github.com/{REPO}/pull/7", published["pr_url"])
        self.assertEqual("push", self.remote.writes[0][0])
        self.assertTrue(self.remote.writes[1][1]["draft"])
        self.assertEqual(published, self.publish())
        self.push_candidate.assert_called_once()

    def test_resume_after_push_and_ambiguous_draft_response(self):
        self.remote.head = self.head
        self.remote.timeout_after_create = True
        self.assertEqual(self.head, self.publish()["head_sha"])
        self.assertEqual(["draft"], [kind for kind, _ in self.remote.writes])

    def test_known_prior_draft_can_fast_forward(self):
        git(self.checkout, "commit", "--allow-empty", "-m", "Revision")
        updated = git(self.checkout, "rev-parse", "HEAD")
        self.remote.head = self.head
        self.remote.create_draft()
        result = self.publish({"head_sha": updated, "pr_url": self.remote.pr["html_url"]})
        self.assertEqual(updated, result["published_head_sha"])
        self.assertEqual(("push", updated), self.remote.writes[0])
        self.assertEqual("evidence", self.remote.writes[1][0])

    def test_existing_draft_refreshes_managed_evidence_and_keeps_other_text(self):
        first = publication.publish_candidates(POLICY, [self.evidence], CARD, "Card title", verification="Old tests. See #67.")[0]
        human = "\n\nOperator note with https://github.com/example/component/issues/18.\n"
        self.remote.pr["body"] += human
        git(self.checkout, "commit", "--allow-empty", "-m", "Revision")
        updated = git(self.checkout, "rev-parse", "HEAD")
        component = {**self.evidence, "head_sha": updated, "pr_url": first["pr_url"]}
        result = publication.publish_candidates(POLICY, [component], CARD, "New title", verification="Current tests passed.")[0]
        self.assertEqual(first["pr_url"], result["pr_url"])
        self.assertIn(f"Verified commit: `{updated}`.", self.remote.pr["body"])
        self.assertIn("Current tests passed.", self.remote.pr["body"])
        self.assertIn("#67", self.remote.pr["body"])
        self.assertTrue(self.remote.pr["body"].endswith(human))
        self.assertNotIn("Old tests.", self.remote.pr["body"])
        self.assertEqual(["push", "draft", "push", "evidence"], [kind for kind, _ in self.remote.writes])
        self.assertEqual(result, publication.publish_candidates(POLICY, [component], CARD, "New title",
                                                                 verification="Current tests passed.")[0])
        self.assertEqual(4, len(self.remote.writes))

    def test_repair_updates_only_evidence_on_the_already_published_head(self):
        old = f"Candidate for Hermes Kanban card `{CARD}`.\n\nAddresses #67.\n\nDeveloper-verified head: `{self.base}`.\n\nOld receipts."
        self.remote.head = self.head
        self.remote.create_draft(old)
        component = {**self.evidence, "pr_url": self.remote.pr["html_url"]}
        result = publication.publish_candidates(POLICY, [component], CARD, "Title", verification="Exact-head tests passed.",
                                                update_only=True)[0]
        self.assertEqual(self.head, result["head_sha"])
        self.assertEqual(["evidence"], [kind for kind, _ in self.remote.writes])
        self.assertIn(f"Earlier verification for commit: `{self.base}`.", self.remote.pr["body"])
        self.assertIn("Addresses #67.", self.remote.pr["body"])
        self.assertIn("Old receipts.", self.remote.pr["body"])
        self.assertIn("Exact-head tests passed.", self.remote.pr["body"])
        self.push_candidate.assert_not_called()

    def test_repair_fails_if_head_moves_or_github_does_not_confirm_evidence(self):
        for condition, expected in (("ignore_evidence_update", "requested test evidence"),
                                    ("head_after_evidence", "exact launcher-verified commit")):
            with self.subTest(condition=condition):
                self.remote.head = self.head
                self.remote.create_draft("Operator text")
                setattr(self.remote, condition, True if condition == "ignore_evidence_update" else "b" * 40)
                component = {**self.evidence, "pr_url": self.remote.pr["html_url"]}
                with self.assertRaisesRegex(WorkflowError, expected):
                    publication.publish_candidates(POLICY, [component], CARD, "Title", verification="Tests passed.",
                                                   update_only=True)
                setattr(self.remote, condition, None)
        self.push_candidate.assert_not_called()

    def test_ready_or_foreign_draft_blocks_even_at_exact_head(self):
        self.remote.head = self.head
        self.remote.create_draft()
        self.remote.pr["draft"] = False
        with self.assertRaisesRegex(WorkflowError, "closed or ready"):
            self.publish()
        self.remote.pr["draft"] = True
        self.remote.pr["user"] = {"login": "someone-else[bot]", "type": "Bot"}
        with self.assertRaisesRegex(WorkflowError, "not authored"):
            self.publish()
        self.assertEqual([], self.remote.writes)

    def test_policy_scope_dirty_checkout_and_base_drift_block_before_writes(self):
        with self.assertRaisesRegex(WorkflowError, "approved base"):
            self.publish({"base_branch": "release"})
        (self.checkout / "untracked").write_text("dirty")
        with self.assertRaisesRegex(WorkflowError, "must remain clean"):
            self.publish()
        self.assertFalse(self.installation_token.called)
        (self.checkout / "untracked").unlink()
        self.remote.base = "b" * 40
        with self.assertRaisesRegex(WorkflowError, "approved base moved"):
            self.publish()
        self.assertEqual([], self.remote.writes)

    def predecessor_receipt(self):
        stack = {
            "card": "t_b", "pr_url": f"https://github.com/{REPO}/pull/9",
            "head_sha": self.base, "branch": "kanban/t_b",
        }
        self.remote.predecessor = {
            "number": 9, "html_url": stack["pr_url"], "state": "open",
            "base": {"repo": {"full_name": REPO}},
            "head": {"ref": stack["branch"], "sha": stack["head_sha"], "repo": {"full_name": REPO}},
        }
        return stack

    def test_stacked_candidate_rechecks_parent_authority_and_live_head(self):
        stack = self.predecessor_receipt()
        self.remote.base_branch = stack["branch"]
        candidate = {**self.evidence, "base_branch": stack["branch"], "stack_parent": stack["card"], "stack_base": stack}
        with self.assertRaisesRegex(WorkflowError, "current authorization"):
            publication.publish_candidate(POLICY, candidate, CARD, "Card title")
        verify = Mock()
        self.remote.predecessor["head"]["sha"] = "b" * 40
        with self.assertRaisesRegex(WorkflowError, "predecessor PR"):
            publication.publish_candidate(POLICY, candidate, CARD, "Card title", stack_verifier=verify)
        self.assertEqual([], self.remote.writes)
        self.remote.predecessor["head"]["sha"] = stack["head_sha"]
        result = publication.publish_candidate(POLICY, candidate, CARD, "Card title", stack_verifier=verify)
        self.assertEqual(stack["branch"], result["base_branch"])
        self.assertGreaterEqual(verify.call_count, 2)

    def test_retargeted_candidate_requires_same_draft_and_verified_merge(self):
        stack = self.predecessor_receipt()
        stack["merge_sha"] = self.base
        self.remote.predecessor.update(state="closed", merged=True, merge_commit_sha=self.base)
        self.remote.base_branch = "release"
        self.remote.head = self.head
        self.remote.create_draft()
        signed_policy = {
            **POLICY,
            "repositories": [{**POLICY["repositories"][0], "final_branch": "release"}],
        }
        candidate = {**self.evidence, "base_branch": "release", "stack_parent": stack["card"], "stack_base": stack,
                     "stack_retargeted": True, "pr_url": self.remote.pr["html_url"]}
        verify = Mock()
        publication.publish_candidate(signed_policy, candidate, CARD, "Card title", stack_verifier=verify)
        self.assertEqual(["evidence"], [kind for kind, _ in self.remote.writes])
        self.remote.predecessor["merge_commit_sha"] = "b" * 40
        with self.assertRaisesRegex(WorkflowError, "predecessor merge"):
            publication.publish_candidate(signed_policy, candidate, CARD, "Card title", stack_verifier=verify)

    def test_multi_repository_retry_preserves_first_draft(self):
        second = "example/second"
        other = DraftRemote(self.base, second)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        checkout = Path(folder.name).resolve() / "second"
        shutil.copytree(self.checkout, checkout)
        git(checkout, "remote", "set-url", "origin", f"https://github.com/{second}")
        batch_policy = {
            **POLICY,
            "repositories": [*POLICY["repositories"], {"url": second, "base_branch": "main"}],
        }
        candidates = [self.evidence, {
            **self.evidence, "name": "second", "repository": second, "target": second, "checkout": str(checkout),
        }]

        def request(path, *args, **kwargs):
            remote = other if path.startswith(f"/repos/{second}/") else self.remote
            return remote.request(path, *args, **kwargs)

        def push(checkout, repository, *args):
            if repository == second and not other.head:
                raise github_app.GitHubError("push")
            remote = other if repository == second else self.remote
            return remote.push(checkout, repository, *args)

        self.api.side_effect = request
        self.push_candidate.side_effect = push
        with self.assertRaises(github_app.GitHubError):
            publication.publish_candidates(batch_policy, candidates, CARD, "Card title")
        self.assertEqual(["push", "draft"], [kind for kind, _ in self.remote.writes])
        self.assertEqual([], other.writes)
        other.head = self.head  # A retry can recover a push completed before the transport failed.
        result = publication.publish_candidates(batch_policy, candidates, CARD, "Card title")
        self.assertEqual([REPO, second], [entry["repository"] for entry in result])
        self.assertEqual(["push", "draft"], [kind for kind, _ in self.remote.writes])
        self.assertEqual(["draft"], [kind for kind, _ in other.writes])

    def test_checkout_config_cannot_execute_programs_during_host_verification(self):
        git(self.checkout, "config", "filter.local.clean", "private-filter-command")
        with self.assertRaisesRegex(ValueError, "Git clean or process filter") as raised:
            self.publish()
        self.assertNotIn("private-filter-command", str(raised.exception))
        self.installation_token.assert_not_called()
        self.assertEqual([], self.remote.writes)

    def test_invalid_component_blocks_entire_batch(self):
        with self.assertRaisesRegex(WorkflowError, "outside the approved project"):
            publication.publish_candidates(POLICY, [self.evidence, {
                **self.evidence, "target": "other/repo", "repository": "other/repo", "name": "outside",
            }], CARD, "Card title")
        self.assertFalse(self.installation_token.called)
        self.assertEqual([], self.remote.writes)
