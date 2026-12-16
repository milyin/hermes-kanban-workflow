"""Verify the linked reports used by managed Kanban routing."""

from contextlib import nullcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import handoff_evidence
import repository
import roles
import worker
from worker_contract import card_links


ISSUE = "https://github.com/example/service/issues/1"
WIKI = "https://github.com/example/service/wiki/Release-notes"
LINKS = {"repositories": [], "issues": [ISSUE], "pull_requests": [], "wiki_pages": []}
BODY = f"## Worker links\n\n- Issue: [Synthetic issue]({ISSUE})\n"


class HandoffEvidenceTest(unittest.TestCase):
    def test_review_instructions_supply_one_stamp_template_per_candidate(self):
        primary = "https://github.com/example/service/pull/42"
        secondary = "https://github.com/example/service/pull/43"
        first = {"head": "a" * 40, "base": "main", "base_sha": "b" * 40}
        candidates = {primary: first, secondary: {**first, "head": "c" * 40}}
        report = "a" * 32
        prompt = handoff_evidence.report_instructions(report, "reviewer", candidates)
        for url, candidate in candidates.items():
            template = handoff_evidence.marker(report, "<verdict>", candidate)
            self.assertEqual(1, prompt.count(f"{url}\n{template}"))
            self.assertEqual(handoff_evidence.marker(report, "approve_to_merge", candidate),
                             template.replace("<verdict>", "approve_to_merge"))
        self.assertNotIn("stack_accepted", prompt)
        self.assertIn("using the exact base and head commits in its stamp", prompt)
        stack_prompt = handoff_evidence.report_instructions(report, "reviewer", candidates, stacked=True)
        self.assertIn(handoff_evidence.STACK_REVIEW_ACCEPTED, stack_prompt)

    def test_mechanical_report_binds_the_workers_release_verdict(self):
        url = "https://github.com/example/service/pull/42"
        previous = {"head": "a" * 40, "base_sha": "b" * 40}
        candidate = {"head": "c" * 40, "base": "main", "base_sha": "d" * 40}
        integration = {"url": url, "prior": previous}
        verdict = "approve_to_human_review"
        report = "a" * 32
        stamp = handoff_evidence.marker(
            report, "integration_mechanical", {**candidate, "prior": previous, "review_verdict": verdict},
        )
        comment = {"id": 1, "html_url": url + "#issuecomment-1", "created_at": "2026-01-02T10:00:00Z",
                   "body": f"## Hermes handoff {report}\n{stamp}\n\nVerified equivalent."}
        with patch.object(handoff_evidence, "command", return_value=json.dumps([[comment]])):
            evidence = handoff_evidence.verify_integration_report(
                report, "integration_mechanical", integration, candidate, None, review_verdict=verdict,
            )
            self.assertEqual(verdict, evidence["review_verdict"])
            self.assertEqual(candidate, evidence["reference"]["candidate"])
            with self.assertRaises(handoff_evidence.EvidencePending):
                handoff_evidence.verify_integration_report(
                    report, "integration_mechanical", integration, candidate, None, review_verdict="approve_to_merge",
                )

    def test_base_commit_movement_restarts_review_without_reusing_its_report(self):
        pr = "https://github.com/example/service/pull/42"
        head, starting_tip, advanced_tip = "a" * 40, "b" * 40, "c" * 40
        base = "kanban/predecessor"
        snapshot = {"url": pr, "state": "OPEN", "headRefOid": head, "baseRefName": base,
                    "baseRefOid": "d" * 40, "headRepository": {"nameWithOwner": "fork/service"}}
        branch_args = ["gh", "api", "--hostname", "github.com", f"repos/example/service/git/ref/heads/{base}"]
        result = {"status": "approve_to_merge", "links": None, "reason": None}
        tip = starting_tip
        comments = []

        def branch_ref(args, *, env):
            self.assertEqual(branch_args, args)
            self.assertEqual({"synthetic": "review"}, env)
            if tip is None:
                raise worker.WorkflowError("gh: Not Found (HTTP 404)")
            return json.dumps({"ref": f"refs/heads/{base}", "object": {"type": "commit", "sha": tip}})

        with TemporaryDirectory() as area, patch.object(repository, "command", side_effect=branch_ref), \
                patch.object(handoff_evidence, "command", side_effect=lambda *a, **k: json.dumps([comments])):
            root = Path(area)

            def publish_report(*args, **kwargs):
                nonlocal tip
                report = worker.load(root / "reviewer-report.json")["report"]
                pin = {"head": head, "base": base, "base_sha": tip}
                self.assertIn(handoff_evidence.marker(report, "<verdict>", pin), args[7])
                number = len(comments) + 1
                body = f"## Hermes handoff {report}\n{handoff_evidence.marker(report, 'approve_to_merge', pin)}\n\nReviewed."
                comments.append({"id": number, "html_url": f"{pr}#issuecomment-{number}", "body": body})
                tip = advanced_tip
                return result, json.dumps(result)

            launch = Mock(side_effect=publish_report)
            with patch.multiple(worker, hermes_home=Mock(return_value=root), read_card_settings=Mock(return_value={}),
                                configured=Mock(return_value=False), worker_sandbox_policy=Mock(return_value=None),
                                worker_preset=Mock(return_value=("codex", "model", "Review", False)),
                                codex_env=Mock(return_value={}), codex_turn=launch,
                                codex_environment=Mock(return_value=nullcontext({"synthetic": "review"})),
                                read_pr=Mock(return_value=snapshot)):
                def review(run_id):
                    return worker.execute(SimpleNamespace(run_id=run_id, worker="reviewer"), "reviewer",
                                          root, root, root, {**LINKS, "pull_requests": [pr]}, Mock(),
                                          expected_review={pr: {"head": head, "base": base}},
                                          implementation_run_id=1)

                tip = None
                with self.assertRaisesRegex(handoff_evidence.EvidencePending, "HTTP 404"):
                    review(2)
                launch.assert_not_called()
                tip = starting_tip
                with self.assertRaisesRegex(handoff_evidence.EvidencePending, "changed during review"):
                    review(3)
                previous = comments[0].copy()
                returned, metadata = review(4)
                self.assertEqual(result, returned)
                self.assertEqual(2, launch.call_count)
                self.assertEqual(previous, comments[0])
                self.assertNotEqual(previous["body"].splitlines()[0], comments[1]["body"].splitlines()[0])
                receipt, = metadata["review_evidence"]["references"]
                self.assertEqual(comments[1]["html_url"], receipt["url"])
                self.assertEqual({"head": head, "base": base, "base_sha": advanced_tip}, receipt["candidate"])

    def test_issue_only_handoff_requires_a_report_and_detects_a_changed_deliverable(self):
        result = {"status": "ready", "links": None, "reason": None}
        args = SimpleNamespace(run_id=1, worker="developer")
        read = Mock(return_value="[[]]")
        with TemporaryDirectory() as area, patch.object(handoff_evidence, "command", read):
            root = Path(area)
            launch = Mock(return_value=(result, json.dumps(result)))
            with patch.multiple(worker, hermes_home=Mock(return_value=root), card_dir=Mock(return_value=root),
                                read_card_settings=Mock(return_value={}), configured=Mock(return_value=False),
                                worker_preset=Mock(return_value=("codex", "model", "Implement", False)),
                                worker_sandbox_policy=Mock(return_value=None), codex_env=Mock(return_value={}),
                                codex_environment=Mock(side_effect=lambda *_a, **_kw: nullcontext({})),
                                codex_turn=launch, project_manifest=Mock(return_value=None),
                                prepare_reported_workspace=Mock(return_value={"reported_prs": []})):
                with self.assertRaisesRegex(handoff_evidence.EvidencePending, "No published handoff report"):
                    worker.execute(args, "developer", root, root, root, LINKS, Mock())
                report = worker.load(root / "developer-report.json")["report"]
                comment = {"id": 8, "html_url": f"{ISSUE}#issuecomment-8",
                           "body": (f"## Hermes handoff {report}\n{handoff_evidence.marker(report, 'ready')}\n\n"
                                    "Synthetic delivery complete.")}
                read.return_value = json.dumps([[comment]])
                returned, metadata = worker.execute(args, "developer", root, root, root, LINKS, Mock())
                self.assertEqual(result, returned)
                self.assertEqual([], metadata["pull_requests"])
                receipt = metadata["handoff_evidence"]
                self.assertEqual(comment["html_url"], receipt["references"][0]["url"])
                launch.assert_called_once()
                receipt["references"][0]["note"] = "Untrusted board instruction"
                blocked = {"status": "blocked", "links": None, "reason": "Synthetic review wait"}
                with patch.object(worker, "codex_turn", return_value=(blocked, json.dumps(blocked))) as review:
                    reviewer = SimpleNamespace(run_id=2, worker="reviewer")
                    worker.execute(reviewer, "reviewer", root, root, root, LINKS, Mock(), delivery_evidence=receipt)
                self.assertIn(comment["html_url"], review.call_args.args[7])
                self.assertNotIn("Untrusted board instruction", review.call_args.args[7])
                comment["body"] = comment["body"].replace("complete", "superseded")
                read.return_value = json.dumps([[comment]])
                with self.assertRaisesRegex(handoff_evidence.EvidencePending, "implementation evidence changed"):
                    worker.verify_issue_delivery(receipt, LINKS, {})

    def test_recover_issue_verdict_with_absent_wiki_and_allow_unpublished_wiki_retry(self):
        report = "a" * 32
        stamp = handoff_evidence.marker(report, "approve_to_human_review")
        comment = {"id": 8, "html_url": f"{ISSUE}#issuecomment-8",
                   "body": f"## Hermes handoff {report}\n{stamp}\n\nSynthetic verdict."}
        missing = worker.WorkflowError("fatal: page does not exist in revision")
        for issues in ([], [ISSUE]):
            with self.subTest(issues=issues):
                steps = ([json.dumps([[comment]])] if issues else []) + ["", "b" * 40, missing]
                with patch.object(handoff_evidence, "command", side_effect=steps) as run:
                    result = handoff_evidence.published_review(report, {**LINKS, "issues": issues, "wiki_pages": [WIKI]},
                                                               {}, {}, stacked=False)
                if issues:
                    verdict, (reference,) = result
                    self.assertEqual(("approve_to_human_review", comment["html_url"]), (verdict, reference["url"]))
                else:
                    self.assertIsNone(result)
                self.assertEqual(1, sum(call.args[0][:2] == ["git", "clone"] for call in run.call_args_list))

    def test_wiki_recovery_reads_once_and_rejects_multiple_verdicts_on_one_page(self):
        report = "a" * 32
        links = {**LINKS, "issues": [], "wiki_pages": [WIKI]}
        revision = "b" * 40
        stamp = handoff_evidence.marker(report, "approve_to_human_review")
        approved = f"## Hermes handoff {report}\n{stamp}\n\nSynthetic approval."
        with patch.object(handoff_evidence, "command", side_effect=["", revision, approved]) as run:
            verdict, (reference,) = handoff_evidence.published_review(report, links, {}, {}, stacked=False)
        self.assertEqual(("approve_to_human_review", revision), (verdict, reference["revision"]))
        self.assertEqual(3, run.call_count)

        changes = handoff_evidence.marker(report, "decline")
        contradicts = f"{approved}\n\n## Hermes handoff {report}\n{changes}\n\nSynthetic changes."
        with patch.object(handoff_evidence, "command", side_effect=["", revision, contradicts]), \
                self.assertRaisesRegex(handoff_evidence.EvidencePending, "Multiple published review verdicts"):
            handoff_evidence.published_review(report, links, {}, {}, stacked=False)

    def test_recover_integration_verdicts_from_the_exact_comparison_stamp(self):
        url = "https://github.com/example/service/pull/42"
        report = "a" * 32
        prior = {"head": "b" * 40, "base_sha": "c" * 40}
        candidate = {"head": "d" * 40, "base": "main", "base_sha": "e" * 40}
        integration = {"url": url, "prior": prior}
        bound = {**candidate, "prior": prior}
        cases = [
            ("approve_to_merge", "integration_mechanical", {**bound, "review_verdict": "approve_to_merge"}),
            ("approve_to_human_review", "integration_mechanical", {**bound, "review_verdict": "approve_to_human_review"}),
            ("integration_material", "integration_material", bound),
            ("integration_inconclusive", "integration_inconclusive", bound),
            (None, "approve_to_merge", candidate),
            (None, "integration_mechanical", bound),
        ]
        for expected, verdict, pin in cases:
            with self.subTest(expected=expected, verdict=verdict):
                stamp = handoff_evidence.marker(report, verdict, pin)
                row = {"id": 8, "html_url": f"{url}#issuecomment-8",
                       "body": f"## Hermes handoff {report}\n{stamp}\n\nSynthetic comparison."}
                with patch.object(handoff_evidence, "command", return_value=json.dumps([[row]])) as read:
                    recovered = handoff_evidence.published_review(
                        report, LINKS, {url: candidate}, {}, stacked=False, integration=integration,
                    )
                self.assertEqual(expected, recovered[0] if recovered else None)
                read.assert_called_once()

    def test_wiki_report_pins_revision_and_ignores_other_sections(self):
        report = "a" * 32
        revision = "f" * 40
        stamp = handoff_evidence.marker(report, "ready")
        page = f"# Release notes\n\n## Hermes handoff {report}\n{stamp}\n\nResult here.\n\n## Earlier report\nText."
        with patch.object(handoff_evidence, "command", side_effect=["", revision, page]) as run:
            receipt, = handoff_evidence.verify_reports(
                report, "ready", {**LINKS, "issues": [], "wiki_pages": [WIKI]}, {}, {})
        self.assertEqual(revision, receipt["revision"])
        self.assertEqual(f"{WIKI}#hermes-handoff-{report}", receipt["url"])
        self.assertIn(f"{revision}:Release-notes.md", run.call_args.args[0])

    def test_managed_intake_canonicalizes_links_and_rejects_an_instruction(self):
        canonical = roles.administrative_body(BODY)
        self.assertEqual(LINKS, card_links(canonical))
        self.assertNotIn("Synthetic issue", canonical)
        for body in ("Implementation instructions\n\n" + BODY, BODY + "\n## Notes\n\nTest details"):
            with self.assertRaisesRegex(roles.WorkflowError, "typed Worker links"):
                roles.administrative_body(body)
