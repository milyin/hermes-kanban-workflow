"""Verify the linked reports used by managed Kanban routing."""

from contextlib import nullcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import handoff_evidence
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
            self.assertEqual(handoff_evidence.marker(report, "approved", candidate),
                             template.replace("<verdict>", "approved"))
        self.assertNotIn("stack_accepted", prompt)
        stack_prompt = handoff_evidence.report_instructions(report, "reviewer", candidates, stacked=True)
        self.assertIn(handoff_evidence.STACK_REVIEW_ACCEPTED, stack_prompt)

    def test_base_commit_movement_restarts_review_without_reusing_its_report(self):
        pr = "https://github.com/example/service/pull/42"
        head = "a" * 40
        first = {pr: {"head": head, "base": "main", "base_sha": "b" * 40}}
        second = {pr: {**first[pr], "base_sha": "c" * 40}}
        result = {"status": "approved", "links": None, "reason": None}
        with TemporaryDirectory() as area:
            root = Path(area)
            launch = Mock(return_value=(result, json.dumps(result)))
            with patch.multiple(worker, hermes_home=Mock(return_value=root), read_card_settings=Mock(return_value={}),
                                configured=Mock(return_value=False), worker_sandbox_policy=Mock(return_value=None),
                                worker_preset=Mock(return_value=("codex", "model", "Review", False)),
                                codex_env=Mock(return_value={}), codex_turn=launch,
                                codex_environment=Mock(side_effect=lambda *_a, **_kw: nullcontext({})),
                                review_candidates=Mock(side_effect=[first, second, second, second]),
                                verify_reports=Mock(return_value=[{"source": pr}])):
                def review(run_id):
                    return worker.execute(SimpleNamespace(run_id=run_id, worker="reviewer"), "reviewer",
                                          root, root, root, {**LINKS, "pull_requests": [pr]}, Mock(),
                                          expected_review={pr: {"head": head, "base": "main"}},
                                          implementation_run_id=1)

                with self.assertRaisesRegex(handoff_evidence.EvidencePending, "changed during review"):
                    review(2)
                previous = worker.load(root / "reviewer-report.json")["report"]
                self.assertEqual(result, review(3)[0])
                self.assertEqual(2, launch.call_count)
                self.assertNotEqual(previous, worker.load(root / "reviewer-report.json")["report"])

    def test_issue_only_handoff_requires_a_report_and_detects_a_changed_deliverable(self):
        result = {"status": "ready", "links": None, "reason": None}
        args = SimpleNamespace(run_id=1, worker="developer")
        # #201's routing note limited fixes to failures of clean input or resume.
        routing = {"id": 7, "html_url": f"{ISSUE}#issuecomment-7",
                   "body": "Only open a fix PR if clean input or resume fails."}
        read = Mock(return_value=json.dumps([[routing]]))
        with TemporaryDirectory() as area, patch.object(handoff_evidence, "command", read):
            root = Path(area)
            launch = Mock(return_value=(result, json.dumps(result)))
            with patch.multiple(worker, hermes_home=Mock(return_value=root), card_dir=Mock(return_value=root),
                                read_card_settings=Mock(return_value={}), configured=Mock(return_value=False),
                                recorded_repository=Mock(return_value=None), read_worker=Mock(return_value={"model": "synthetic"}),
                                worker_sandbox_policy=Mock(return_value=None), codex_env=Mock(return_value={}),
                                codex_environment=Mock(side_effect=lambda *_a, **_kw: nullcontext({})),
                                codex_turn=launch, project_manifest=Mock(return_value=None),
                                prepare_reported_workspace=Mock(return_value={"reported_prs": []})):
                with self.assertRaisesRegex(handoff_evidence.EvidencePending, "No published handoff report"):
                    worker.execute(args, "developer", root, root, root, LINKS, Mock())
                report = worker.load(root / "developer-report.json")["report"]
                comment = {"id": 8, "html_url": f"{ISSUE}#issuecomment-8",
                           "body": (f"## Hermes handoff {report}\n{handoff_evidence.marker(report, 'ready')}\n\n"
                                    "Clean input and resume passed in the reproduction.")}
                read.return_value = json.dumps([[routing, comment]])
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
                prompt = review.call_args.args[7]
                self.assertIn("Use routing notes to find those records and handoffs to locate evidence.", prompt)
                self.assertIn("Base the verdict and any rework request on the original task, explicit decisions by its "
                              "author or the operator, and the worker’s published deliverable.", prompt)
                self.assertIn("Report what the deliverable verifies and what evidence is missing for the recorded requirements.",
                              prompt)
                self.assertIn(f"Implementation reports:\n{comment['html_url']}", prompt)
                self.assertNotIn(routing["html_url"], prompt)
                self.assertNotIn("Untrusted board instruction", prompt)
                comment["body"] = comment["body"].replace("passed", "failed")
                read.return_value = json.dumps([[routing, comment]])
                with self.assertRaisesRegex(handoff_evidence.EvidencePending, "implementation evidence changed"):
                    worker.verify_issue_delivery(receipt, LINKS, {})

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
        for body in ("Only open a fix PR if clean input or resume fails.\n\n" + BODY, BODY + "\n## Notes\n\nTest details"):
            with self.assertRaisesRegex(roles.WorkflowError, "typed Worker links"):
                roles.administrative_body(body)
