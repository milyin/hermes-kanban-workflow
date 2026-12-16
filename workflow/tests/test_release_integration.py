"""Replay managed release integration with a native board and synthetic GitHub responses."""

from contextlib import nullcontext
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import handoff_evidence
import role_evidence as release
import role_plugin
import worker
from codex_session import WorkflowError


URL = "https://github.com/example/project/pull/42"
MANIFEST = {"board": "example", "operator": "operator", "repositories": [
    {"url": "example/project", "final_branch": "release", "approvers": ["operator"], "required_checks": []},
]}


def git_history(root, scenario):
    def git(*args, expected=0):
        result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
        if result.returncode != expected:
            raise AssertionError(result.stderr or result.stdout)
        return result.stdout.strip()

    def commit(file, value):
        (root / file).write_text(value + "\n")
        git("add", file)
        git("commit", "-m", file)
        return git("rev-parse", "HEAD")

    git("init", "-b", "release")
    git("config", "user.name", "Integration Fixture")
    git("config", "user.email", "integration@example.invalid")
    git("config", "commit.gpgsign", "false")
    commit("mode", "2")
    old_base = commit("multiplier", "1")
    git("switch", "-c", "feature")
    old_head = commit("mode", "3")
    git("switch", "release")
    conflict = scenario != "clean-material"
    new_base = commit("mode", "2 # comment") if conflict else commit("multiplier", "2")
    git("switch", "feature")
    git("merge", "--no-edit", "release", expected=int(conflict))
    if conflict:
        commit("mode", "4 # comment" if scenario in {"conflict-material", "github-dismissed-material"} else "3 # comment")
    new_head = git("rev-parse", "HEAD")
    git("merge-base", "--is-ancestor", new_base, new_head)

    def behavior(rev):
        return int(git("show", f"{rev}:mode").split("#")[0]) * int(git("show", f"{rev}:multiplier"))

    equivalent = behavior(old_head) == behavior(new_head)
    later = None
    if scenario.startswith("reintegrate-"):
        git("switch", "release")
        later_base = commit("notes", "More release notes")
        git("switch", "feature")
        git("merge", "--no-edit", "release")
        later_head = git("rev-parse", "HEAD")
        if behavior(new_head) != behavior(later_head):
            raise AssertionError("The second integration must preserve behavior")
        later = {"head": later_head, "base": "release", "base_sha": later_base}

    return old_base, old_head, new_base, new_head, equivalent, conflict, later


class IntegrationProtectionTest(unittest.TestCase):
    def test_integrated_release_uses_a_head_pinned_synchronous_merge(self):
        head = "a" * 40
        env = {"GH_CONFIG_DIR": "/fixture"}
        with patch.object(release, "app_github", return_value=nullcontext(env)), \
                patch("github_app.run", return_value='{"merged": true}') as command:
            release.merge_pr("example/project", "42", "squash", head, direct=True)
        command.assert_called_once_with(
            ["gh", "api", "--hostname", "github.com", "--method", "PUT", "repos/example/project/pulls/42/merge",
             "-f", f"sha={head}", "-f", "merge_method=squash"], cwd="/fixture", env=env, capture=True,
        )

    def test_requires_an_enforced_up_to_date_and_non_rewritable_destination(self):
        classic = {"isAdminEnforced": True, "allowsForcePushes": False, "allowsDeletions": False,
                   "requiresStatusChecks": True, "requiresStrictStatusChecks": True,
                   "requiredStatusCheckContexts": ["fixture check"]}
        rules = [{"ruleset_id": 8, "type": kind} for kind in ("deletion", "non_fast_forward")]
        rules.append({"ruleset_id": 8, "type": "required_status_checks",
                      "parameters": {"strict_required_status_checks_policy": True,
                                     "required_status_checks": [{"context": "fixture check"}]}})
        for mode, protection, details in (
            ("classic", classic, None),
            ("ruleset", None, {"enforcement": "active", "bypass_actors": []}),
            ("bypass", None, {"enforcement": "active", "bypass_actors": [{"actor_id": 4}]}),
            ("unprotected", {**classic, "allowsForcePushes": True}, None),
        ):
            with self.subTest(mode=mode), patch.object(release, "command", return_value=json.dumps({
                    "data": {"repository": {"ref": {"branchProtectionRule": protection}}}})), \
                    patch.object(release, "gh_api", side_effect=[rules if details else [], details]):
                if mode in {"classic", "ruleset"}:
                    release.require_protected_integration_base("example/project", "release")
                else:
                    with self.assertRaisesRegex(WorkflowError, "must enforce up-to-date required checks"):
                        release.require_protected_integration_base("example/project", "release")


@unittest.skipUnless(os.environ.get("TEST_HERMES_PROJECT_CLI") == "1", "requires native Hermes")
class ReleaseIntegrationTest(unittest.TestCase):
    def test_release_integration_dispositions(self):
        for scenario in ("mechanical", "conflict-material", "clean-material", "inconclusive", "github-dismissed",
                         "github-dismissed-material"):
            with self.subTest(scenario=scenario), TemporaryDirectory() as area:
                self.replay(Path(area), scenario)

    def test_second_mechanical_integration_preserves_the_fresh_approval_requirement(self):
        for scenario in ("reintegrate-stale", "reintegrate-fresh"):
            with self.subTest(scenario=scenario), TemporaryDirectory() as area:
                self.replay(Path(area), scenario)

    def replay(self, area, scenario):
        from hermes_cli import kanban_db as board, kanban_db_connect

        old_base, old_head, new_base, new_head, equivalent, conflict, later = git_history(area, scenario)
        self.assertEqual("material" not in scenario, equivalent)
        path = area / "kanban.db"
        (area / "kanban-workflow").mkdir()
        pr = {"url": URL, "headRefOid": old_head, "headRefName": "feature", "baseRefName": "release",
              "state": "OPEN", "isDraft": False, "mergeable": "CONFLICTING" if conflict else "MERGEABLE",
              "mergeStateStatus": "CLEAN", "statusCheckRollup": [], "author": {"login": "fixture-app"},
              "reviewDecision": "APPROVED"}
        original = {"id": 1, "commit_id": old_head, "user": {"type": "User", "login": "operator"},
                    "state": "APPROVED", "submitted_at": "2026-01-01T10:00:00Z"}
        unrelated = {**original, "id": 2, "user": {"type": "User", "login": "other"}}
        reviews, dismissed, comments = [original, unrelated], [], []
        base = new_base
        interrupted = scenario == "conflict-material"
        dismissal_message = None

        def api(endpoint, **kwargs):
            if "/compare/" in endpoint:
                return {"status": "ahead"}
            if endpoint.endswith("/timeline"):
                return [{"event": "review_dismissed",
                         "dismissed_review": {"review_id": "1", "dismissal_message": dismissal_message}}]
            self.assertTrue(endpoint.endswith("/reviews"), endpoint)
            return [review.copy() for review in reviews]

        def write(argv, **kwargs):
            nonlocal interrupted, dismissal_message
            if argv[1] == "pr":
                self.assertIn("--undo", argv)
                pr["isDraft"] = True
                return
            self.assertIn("repos/example/project/pulls/42/reviews/1/dismissals", argv)
            dismissal_message = next(arg.removeprefix("message=") for arg in argv if arg.startswith("message="))
            dismissal_message = dismissal_message.replace("\n", "\r\n")
            self.assertIn(URL + "#issuecomment-2", dismissal_message)
            self.assertIn(new_base, dismissal_message)
            self.assertIn(new_head, dismissal_message)
            dismissed.append(1)
            original["state"] = "DISMISSED"
            if interrupted:
                interrupted = False
                raise WorkflowError("Simulated interruption after GitHub dismissed the review")

        def landing(_repo, _number, _method, head, *, direct):
            self.assertTrue(direct)
            self.assertEqual(later["head"] if later else new_head, head)
            pr.update(state="MERGED", mergedAt="2026-01-04T10:00:00Z", mergeCommit={"oid": head})

        with kanban_db_connect.connect_closing(db_path=path) as connection:
            card = board.create_task(connection, title="Release fixture", workspace_kind="scratch",
                                     completion_contract="local-only", assignee="build-fixture",
                                     body=f"## Worker links\n\n- Pull request: [PR #42]({URL})\n")
            args = SimpleNamespace(card=card, url=URL, head=None, actor="release-fixture", method="squash")

            def show(_):
                return {"task": asdict(board.get_task(connection, card)),
                        "events": [asdict(event) for event in board.list_events(connection, card)],
                        "runs": [asdict(run) for run in board.list_runs(connection, card)]}

            def dispatch(head):
                claim = board.claim_task(connection, card, expect_assignee="build-fixture")
                metadata = {"pull_requests": [{"pr_url": URL, "head_sha": head, "base_branch": "release"}],
                            "handoff_evidence": {"references": [{"source": URL, "url": URL + "#verification"}]}}
                self.assertTrue(board.request_review(connection, card, reviewer="review-fixture", metadata=metadata,
                                                     expected_run_id=claim.current_run_id))
                return board.claim_review_task(connection, card).current_run_id

            def accept(run, candidate, reference, **metadata):
                self.assertTrue(board.complete_task(
                    connection, card, expected_run_id=run, summary="Fixture reviewed",
                    metadata={"approved_prs": {URL: candidate["head"]}, **metadata,
                              "review_evidence": {"verdict": "approve_to_merge", "references": [reference]}},
                ))

            with patch.multiple(release, policy=lambda: MANIFEST, show=show, hermes_home=lambda: area,
                                references_db=lambda _: path, gh_api=api, command=write,
                                pull_request=lambda _: ("example/project", "42", pr.copy()),
                                branch_tip=lambda *_: base,
                                app_github=lambda *a, **k: nullcontext({"GH_CONFIG_DIR": str(area)}),
                                require_protected_integration_base=lambda *_: None), \
                    patch.object(release, "merge_pr", side_effect=landing) as merge, \
                    patch.object(handoff_evidence, "command", side_effect=lambda *a, **k: json.dumps([comments])):
                before = {"head": old_head, "base": "release", "base_sha": old_base}
                accept(dispatch(old_head), before, {"source": URL, "candidate": before, "sha256": "e" * 64,
                                                    "url": URL + "#issuecomment-1"})
                # A base change blocks ordinary release before integration, even with a clean merge.
                with self.assertRaisesRegex(WorkflowError, "fresh independent review"):
                    release.merge(args)
                prepared = release.prepare_rework(args, require_conflict=conflict, integrate=not conflict)
                self.assertEqual("APPROVED", original["state"])
                self.assertTrue(pr["isDraft"])
                self.assertIsNone(board.claim_task(connection, card))
                self.assertEqual("ready", role_plugin.reopen_reviewed_card(prepared)["status"])
                integration = prepared["pin"]["integration"]
                self.assertEqual(old_base, integration["prior"]["base_sha"])
                self.assertEqual(1, integration["approval"]["id"])
                pr.update(headRefOid=new_head, mergeable="MERGEABLE")
                run = dispatch(new_head)
                scope = SimpleNamespace(card=card, run_id=run, worker="review-fixture")
                candidate = {"head": new_head, "base": "release", "base_sha": new_base}
                verdict = ("integration_inconclusive" if scenario == "inconclusive" or later else
                           "integration_mechanical" if equivalent else "integration_material")

                def publish_comparison(comment_id, verdict, integration, candidate):
                    report = f"fixture-{comment_id}"
                    review_verdict = "approve_to_merge" if verdict == "integration_mechanical" else None
                    bound = {**candidate, "prior": integration["prior"]}
                    if review_verdict:
                        bound["review_verdict"] = review_verdict
                    stamp = handoff_evidence.marker(report, verdict, bound)
                    comments.append({"id": comment_id, "html_url": f"{URL}#issuecomment-{comment_id}",
                                     "created_at": "2026-01-02T10:00:00Z",
                                     "body": f"## Hermes handoff {report}\n{stamp}\nCompared behavior: {scenario}.\n"})
                    return handoff_evidence.verify_integration_report(
                        report, verdict, integration, candidate, None, review_verdict=review_verdict,
                    )

                evidence = publish_comparison(2, verdict, integration, candidate)

                def add_approval(head=new_head, submitted_at="2026-01-02T11:00:00Z"):
                    review = {**original, "id": len(reviews) + 1, "commit_id": head, "state": "APPROVED",
                              "submitted_at": submitted_at}
                    reviews.append(review)
                    return review

                if verdict == "integration_mechanical":
                    accept(run, candidate, evidence["reference"], integration_evidence=evidence)
                    pr["isDraft"] = False
                    base = "f" * 40
                    with self.assertRaisesRegex(WorkflowError, "fresh independent review"):
                        release.merge(args)
                    base = new_base
                    pr["headRefOid"] = old_head
                    with self.assertRaisesRegex(WorkflowError, "head or base"):
                        release.merge(args)
                    pr["headRefOid"] = new_head
                    original_body = comments[0]["body"]
                    comments[0]["body"] += "Updated after verification.\n"
                    with self.assertRaisesRegex(WorkflowError, "published release integration report changed"):
                        release.merge(args)
                    comments[0]["body"] = original_body
                    with patch.object(release, "branch_tip", side_effect=[new_base, new_base, new_base, "f" * 40]):
                        with self.assertRaisesRegex(WorkflowError, "base changed before merge"):
                            release.merge(args)
                    pr["reviewDecision"] = "REVIEW_REQUIRED"
                    with self.assertRaisesRegex(WorkflowError, "GitHub requires review"):
                        release.merge(args)
                    pr["reviewDecision"] = "APPROVED"
                    if scenario == "github-dismissed":
                        original["state"] = "DISMISSED"
                        with self.assertRaisesRegex(WorkflowError, "GitHub shows.*dismissed"):
                            release.merge(args)
                        add_approval()
                else:
                    with patch.object(worker, "references_db", return_value=path):
                        worker.record_verified_review(scope, evidence)
                    self.assertTrue(board.block_task(connection, card, expected_run_id=run))
                    with self.assertRaisesRegex(WorkflowError, "Done"):
                        release.merge(args)
                    base = "f" * 40
                    with self.assertRaisesRegex(WorkflowError, "draft head, branch or base changed"):
                        release.resolve_integration(args)
                    self.assertFalse(dismissed)
                    base = new_base
                    if interrupted:
                        add_approval()
                        with self.assertRaisesRegex(WorkflowError, "Simulated interruption"):
                            release.resolve_integration(args)
                    if scenario == "github-dismissed-material":
                        original["state"] = "DISMISSED"
                        dismissal_message = None  # Automatic GitHub dismissal has no workflow audit message.
                        disposition = "already_dismissed_on_github"
                    else:
                        disposition = ("workflow_dismissed" if verdict == "integration_material" else
                                       "retained_pending_fresh_review")
                    self.assertEqual(disposition, release.resolve_integration(args)["disposition"])
                    self.assertEqual(disposition, release.resolve_integration(args)["disposition"])
                    self.assertTrue(board.unblock_task(connection, card))
                    self.assertEqual("review", board.get_task(connection, card).status)
                    run = board.claim_review_task(connection, card).current_run_id
                    self.assertIsNotNone(run)
                    with self.assertRaisesRegex(WorkflowError, "Done"):
                        release.merge(args)
                    accept(run, candidate, {**evidence["reference"], "url": URL + "#issuecomment-3"})
                    pr["isDraft"] = False
                    if later:
                        stale = add_approval(submitted_at="2026-01-02T09:00:00Z")
                        with self.assertRaisesRegex(WorkflowError, "fresh formal operator approval"):
                            release.merge(args)
                        if scenario == "reintegrate-fresh":
                            eligible = add_approval()
                        base = later["base_sha"]
                        again = release.prepare_rework(args, integrate=True)
                        self.assertEqual("ready", role_plugin.reopen_reviewed_card(again)["status"])
                        pr["headRefOid"] = later["head"]
                        comparison = publish_comparison(
                            4, "integration_mechanical", again["pin"]["integration"], later,
                        )
                        accept(dispatch(later["head"]), later, comparison["reference"], integration_evidence=comparison)
                        pr["isDraft"] = False
                        if scenario == "reintegrate-stale":
                            with self.assertRaisesRegex(WorkflowError, "fresh formal operator approval"):
                                release.merge(args)
                            self.assertIsNone(again["pin"]["integration"]["approval"])
                            # An exact-head approval from before the finding cannot bypass the cutoff either.
                            add_approval(head=later["head"], submitted_at="2026-01-02T09:30:00Z")
                            with self.assertRaisesRegex(WorkflowError, "fresh formal operator approval"):
                                release.merge(args)
                            add_approval(head=later["head"])
                        else:
                            self.assertEqual(eligible["id"], again["pin"]["integration"]["approval"]["id"])
                        self.assertEqual("APPROVED", stale["state"])
                    elif len(reviews) == 2:
                        with self.assertRaisesRegex(WorkflowError, "fresh formal operator approval"):
                            release.merge(args)
                        add_approval()
                    else:
                        self.assertEqual("APPROVED", reviews[2]["state"])
                merge.assert_not_called()
                self.assertEqual("merged", release.merge(args)["status"])
                self.assertEqual("APPROVED", unrelated["state"])
                self.assertEqual([1] if scenario in {"conflict-material", "clean-material"} else [], dismissed)
                self.assertEqual("DISMISSED" if "material" in scenario or scenario == "github-dismissed" else "APPROVED",
                                 original["state"])


if __name__ == "__main__":
    unittest.main()
