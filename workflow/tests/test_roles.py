"""Regression tests for the coordinator and Architect boundaries."""
# Copyright (c) 2026

from contextlib import nullcontext, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import github_app
import deployment
import repository
import roles
import role_evidence
import workprompts
from codex_session import WorkflowError


HEAD = "a" * 40
OLD_HEAD = "b" * 40
URL = "https://github.com/example/project/pull/42"
MANIFEST = {"board": "example", "operator": "operator", "repositories": [{
    "url": "example/project", "final_branch": "develop", "approvers": ["operator"],
}]}


def review(state="APPROVED", sha=HEAD, actor_type="User", review_id=1):
    return {"id": review_id, "user": {"type": actor_type, "login": "Operator"}, "state": state,
            "commit_id": sha, "submitted_at": "2026-01-01T10:00:00Z"}


def reviewed_card(implementer="developer", reviewer="reviewer"):
    return {
        "task": {"status": "done", "body": "## References\n\n- <" + URL + ">\n"},
        "events": [
            {"kind": "review_requested", "run_id": 1, "payload": {"implementer": implementer, "reviewer": reviewer}},
            {"kind": "claimed", "run_id": 2, "payload": {"source_status": "review"}},
            {"kind": "completed", "run_id": 2},
        ],
        "runs": [
            {"id": 2, "profile": reviewer, "outcome": "completed", "metadata": {"approved_prs": {URL: HEAD}}},
            {"id": 1, "profile": implementer, "outcome": "review_requested",
             "metadata": {"pull_requests": [{"pr_url": URL}]}},
        ],
    }


def managed_reviewed_card():
    card = reviewed_card()
    reviewed, delivered = card["runs"]
    delivered["metadata"]["handoff_evidence"] = {"references": [{"source": URL, "url": URL + "#verification"}]}
    delivered["metadata"]["pull_requests"][0].update(head_sha=HEAD, base_branch="develop")
    reviewed["metadata"]["review_evidence"] = {
        "verdict": "approve_to_merge",
        "references": [{"source": URL, "url": URL + "#issuecomment-1", "sha256": "e" * 64,
                        "candidate": {"head": HEAD, "base": "develop", "base_sha": OLD_HEAD}}],
    }
    return card


def retried_review_card():
    card = reviewed_card()
    completed, delivery = card["runs"]
    delivery.update(ended_at=1)
    delivery["metadata"]["pull_requests"][0].update(head_sha=HEAD, base_branch="develop")
    completed["id"] = 4
    requested, claimed, completion = card["events"]
    claimed["run_id"] = completion["run_id"] = 4
    card["events"][1:1] = [
        {"kind": "claimed", "run_id": 2, "payload": {"source_status": "review"}},
        {"kind": "blocked", "run_id": 2, "payload": {"source_status": "review"}},
        {**requested, "run_id": 3},
    ]
    card["events"].insert(0, {"kind": "claimed", "run_id": delivery["id"], "payload": {}})
    card["runs"][1:1] = [
        {"id": 3, "profile": "developer", "outcome": "review_requested",
         "metadata": None, "started_at": 3, "ended_at": 3},
        {"id": 2, "profile": "reviewer", "outcome": "blocked"},
    ]
    return card


def project_app_settings(path, repository="example/shared", *, slug="workflow-app"):
    settings = {"app_id": "123", "slug": slug, "repositories": [repository]}
    roles.save(path, settings)


def bound_app_settings(home):
    repository = workprompts.initialize(home.parent / ".hermes-kanban-project-workflow")
    workprompts.register(home, repository)
    path = repository / "github-app.yaml"
    project_app_settings(path)
    return path


class RolesTest(unittest.TestCase):
    def test_managed_release_requires_linked_review_evidence_for_the_delivered_base(self):
        card = managed_reviewed_card()
        reviewed = card["runs"][0]["metadata"]
        report = reviewed.pop("review_evidence")
        with self.assertRaisesRegex(WorkflowError, "lacks a verified review report"):
            role_evidence.all_reviewed_prs(card)
        reviewed["review_evidence"] = report
        candidate = report["references"][0]["candidate"]
        candidate["base"] = "main"
        with self.assertRaisesRegex(WorkflowError, "lacks a verified review report"):
            role_evidence.all_reviewed_prs(card)
        candidate["base"] = "develop"
        live = {"state": "OPEN", "headRefOid": HEAD, "baseRefName": "main", "baseRefOid": OLD_HEAD}
        with patch.object(role_evidence, "pull_request", return_value=("example/project", "42", live)), \
                patch.object(role_evidence, "branch_tip", return_value=OLD_HEAD) as tip:
            with self.assertRaisesRegex(WorkflowError, "verified review report's head or base"):
                role_evidence.all_reviewed_prs(card)
            tip.assert_not_called()
            live["baseRefName"] = "develop"
            self.assertEqual({URL: (URL, HEAD)}, role_evidence.all_reviewed_prs(card))
            tip.assert_called_once_with("example/project", "develop")
        self.assertFalse(role_evidence.exact_approval([], "operator", HEAD))

    def test_managed_release_requires_the_reviewed_base_commit_for_open_prs(self):
        card = managed_reviewed_card()
        live = {"state": "OPEN", "headRefOid": HEAD, "baseRefName": "develop", "baseRefOid": OLD_HEAD}
        with patch.object(role_evidence, "pull_request", return_value=("example/project", "42", live)), \
                patch.object(repository, "command") as read:
            read.return_value = json.dumps({"ref": "refs/heads/develop", "object": {"type": "commit", "sha": "f" * 40}})
            with self.assertRaisesRegex(WorkflowError, "Request fresh independent review"):
                role_evidence.all_reviewed_prs(card)
            read.assert_called_once_with(["gh", "api", "--hostname", "github.com", "repos/example/project/git/ref/heads/develop"], env=None)
            read.return_value = json.dumps({"ref": "refs/heads/develop/child",
                                           "object": {"type": "commit", "sha": OLD_HEAD}})
            with self.assertRaisesRegex(WorkflowError, "did not return the exact branch commit"):
                role_evidence.all_reviewed_prs(card)
            read.side_effect = WorkflowError("gh: Not Found (HTTP 404)")
            with self.assertRaisesRegex(WorkflowError, r"Cannot verify refs/heads/develop .*HTTP 404"):
                role_evidence.all_reviewed_prs(card)
            read.reset_mock()
            self.assertEqual({URL: (URL, HEAD)}, role_evidence.all_reviewed_prs(card, check_open_base=False))
            live["state"] = "MERGED"
            self.assertEqual({URL: (URL, HEAD)}, role_evidence.all_reviewed_prs(card))
            read.assert_not_called()
            live["baseRefName"] = "main"
            with self.assertRaisesRegex(WorkflowError, "verified review report's head or base"):
                role_evidence.all_reviewed_prs(card)

    def test_human_review_and_legacy_approval_cannot_authorize_managed_merge(self):
        args = role_evidence.parser().parse_args(["merge", "t_a", URL, "--method", "squash"])
        card = managed_reviewed_card()
        live = {"url": URL, "state": "OPEN", "headRefOid": HEAD, "baseRefName": "develop",
                "isDraft": False, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        with patch.object(role_evidence, "policy", return_value=MANIFEST), patch.object(role_evidence, "show", return_value=card), \
                patch.object(role_evidence, "lock", return_value=nullcontext()), \
                patch.object(role_evidence, "pull_request", return_value=("example/project", "42", live)), \
                patch.object(role_evidence, "branch_tip", return_value=OLD_HEAD), \
                patch.object(role_evidence, "gh_api", return_value=[review()]) as api, \
                patch.object(role_evidence, "merge_pr") as merge:
            evidence = card["runs"][0]["metadata"]["review_evidence"]
            for verdict in ("approve_to_human_review", "approved"):
                with self.subTest(verdict=verdict):
                    evidence["verdict"] = verdict
                    self.assertEqual({URL: (URL, HEAD)}, role_evidence.all_reviewed_prs(card))
                    with self.assertRaisesRegex(WorkflowError, "approve_to_merge"):
                        args.handler(args)
            api.assert_not_called()
            merge.assert_not_called()

    def test_managed_merge_stops_if_the_base_moves_after_the_release_checks(self):
        args = role_evidence.parser().parse_args(["merge", "t_a", URL, "--method", "squash"])
        card = managed_reviewed_card()
        live = {"url": URL, "state": "OPEN", "headRefOid": HEAD, "baseRefName": "develop", "baseRefOid": OLD_HEAD,
                "isDraft": False, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        approved = [review()]
        advanced = "f" * 40
        landing = "c" * 40

        def finish_merge(*args):
            live.update(state="MERGED", mergedAt="2026-01-03T10:00:00Z", mergeCommit={"oid": landing})

        with patch.object(role_evidence, "policy", return_value=MANIFEST), patch.object(role_evidence, "show", return_value=card), \
                patch.object(role_evidence, "lock", return_value=nullcontext()), \
                patch.object(role_evidence, "pull_request", return_value=("example/project", "42", live)), \
                patch.object(role_evidence, "branch_tip", side_effect=[OLD_HEAD, advanced]) as tip, \
                patch.object(role_evidence, "gh_api", return_value=approved) as api, \
                patch.object(role_evidence, "merge_pr", side_effect=finish_merge) as merge:
            with self.assertRaisesRegex(WorkflowError, "Request fresh independent review"):
                args.handler(args)
            api.assert_called_once_with("repos/example/project/pulls/42/reviews", paginate=True)
            self.assertEqual(2, tip.call_count)
            merge.assert_not_called()

            report = card["runs"][0]["metadata"]["review_evidence"]["references"][0]
            new_review = deepcopy(card["runs"][0])
            new_review["id"] = 3
            fresh, = new_review["metadata"]["review_evidence"]["references"]
            fresh.update(url=URL + "#issuecomment-2", candidate={**fresh["candidate"], "base_sha": advanced})
            card["runs"].insert(0, new_review)
            card["events"].extend({**event, "run_id": 3} for event in card["events"][-2:])
            tip.side_effect = None
            tip.return_value = advanced
            api.return_value = [review(sha=OLD_HEAD)]
            with self.assertRaisesRegex(WorkflowError, "lacks a current formal approval"):
                args.handler(args)
            api.return_value = approved
            live["statusCheckRollup"] = [{"conclusion": "FAILURE"}]
            with self.assertRaisesRegex(WorkflowError, "incomplete or unsuccessful head checks"):
                args.handler(args)
            merge.assert_not_called()

            live["statusCheckRollup"] = [{"conclusion": "SUCCESS"}]
            api.side_effect = lambda endpoint, **_: {"status": "ahead"} if "/compare/" in endpoint else approved
            self.assertEqual({"status": "merged", "url": URL, "merge_sha": landing}, args.handler(args))
            merge.assert_called_once_with("example/project", "42", "squash", HEAD)
            self.assertEqual(OLD_HEAD, report["candidate"]["base_sha"])
            tip.reset_mock()
            tip.return_value = "d" * 40
            self.assertEqual({URL: (URL, HEAD)}, role_evidence.all_reviewed_prs(card))
            self.assertEqual(landing, role_evidence.inspect_release(MANIFEST, URL, HEAD, merged=True)[2]["mergeCommit"]["oid"])
            tip.assert_not_called()

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        gettempdir = patch.object(roles.tempfile, "gettempdir", return_value=temporary.name)
        gettempdir.start()
        self.addCleanup(gettempdir.stop)

    def test_scheduled_architect_prints_summary_for_cron(self):
        output = StringIO()
        summary = {"status": "reconciled", "summary": "# Architecture plan\n"}
        with patch.object(sys, "argv", ["roles.py", "run", "planner", "--prompt", "Plan the project."]), \
                patch.dict(os.environ), patch.object(roles, "hermes_home", return_value=Path("/test/runtime")), \
                patch.object(roles, "scheduled_run", return_value=summary) as run, redirect_stdout(output):
            self.assertEqual(0, roles.main())
        run.assert_called_once_with("planner", "Plan the project.")
        self.assertEqual("# Architecture plan\n", output.getvalue())

    def test_installed_profile_names_are_routing_data_and_review_is_independent(self):
        args = roles.parser().parse_args(["--profile", "release-audit", "assign", "t_a", "build-local"])
        with patch.object(roles, "show", return_value={"task": {"status": "ready"}}), \
                patch.object(roles, "kanban") as native:
            roles.perform(args)
        native.assert_called_once_with("assign", "--", "t_a", "build-local")

        card = reviewed_card("build-local", "review-local")
        self.assertEqual({URL: (URL, HEAD)}, role_evidence.all_reviewed_prs(card))
        self.assertEqual("review-local", roles.review_target(card, "build-local"))
        card["runs"][0]["profile"] = "build-local"
        with self.assertRaisesRegex(WorkflowError, "independent reviewer"):
            role_evidence.all_reviewed_prs(card)

    def test_project_review_target_applies_only_without_a_recorded_destination(self):
        with TemporaryDirectory() as temporary:
            project = Path(temporary)
            (project / "board.yaml").write_text("review_profile: qa-checker\n")
            with patch.object(roles, "workprompt_repository", return_value=project):
                self.assertEqual("qa-checker", roles.review_target({"events": []}, "build-local"))
                self.assertEqual("review-local", roles.review_target(
                    reviewed_card("build-local", "review-local"), "build-local"))
                with self.assertRaisesRegex(WorkflowError, "independent review"):
                    roles.review_target({"events": []}, "qa-checker")

    def test_human_approval_must_be_current_and_exact(self):
        self.assertTrue(role_evidence.exact_approval([review()], "operator", HEAD))
        self.assertTrue(role_evidence.exact_approval([review(), review("COMMENTED", review_id=2)], "operator", HEAD))
        self.assertFalse(role_evidence.exact_approval([review(sha=OLD_HEAD)], "operator", HEAD))
        self.assertFalse(role_evidence.exact_approval([review(actor_type="Bot")], "operator", HEAD))
        signed = {**review(), "body": "Outcomes confirmed.\n\n— Codex (GPT-5)"}
        self.assertFalse(role_evidence.exact_approval([signed], "operator", HEAD))
        self.assertFalse(role_evidence.exact_approval([review(), review("DISMISSED", review_id=2)], "operator", HEAD))

    def test_last_completion_and_all_developer_handoff_prs_are_required(self):
        card = reviewed_card()
        self.assertEqual(role_evidence.all_reviewed_prs(card), {URL: (URL, HEAD)})
        card["runs"][1]["metadata"]["pull_requests"].append({"pr_url": URL.replace("42", "43")})
        with self.assertRaisesRegex(WorkflowError, "every pull request"):
            role_evidence.all_reviewed_prs(card)
        card["events"].append({"kind": "completed", "run_id": 3})
        with self.assertRaisesRegex(WorkflowError, "independent reviewer"):
            role_evidence.latest_review(card)

    def test_notify_merges_validates_a_settled_routing_retry_without_rewriting_history(self):
        card = retried_review_card()
        original = deepcopy(card)
        args = role_evidence.parser().parse_args(["notify-merges", "t_a"])
        live = {"headRefOid": HEAD, "baseRefName": "develop", "state": "OPEN"}
        with patch.object(role_evidence, "policy", return_value=MANIFEST), \
                patch.object(role_evidence, "show", return_value=card), \
                patch.object(role_evidence, "lock", return_value=nullcontext()), \
                patch.object(role_evidence, "pull_request", return_value=("example/project", "42", live)):
            self.assertEqual({"status": "checked", "notified": []}, args.handler(args))
        self.assertEqual(original, card)

    def test_newer_delivery_is_authoritative_even_when_followed_by_a_routing_retry(self):
        card = retried_review_card()
        card["runs"].append({"id": 3, "profile": "developer", "outcome": "review_requested",
                             "metadata": {"pull_requests": [{
                                 "pr_url": URL, "head_sha": OLD_HEAD, "base_branch": "develop",
                             }]},
                             "started_at": 2, "ended_at": 3})
        card["runs"][0]["id"] = 5
        card["runs"][1].update(id=4, started_at=4, ended_at=4)
        request = card["events"][4]
        claim = {"kind": "claimed", "run_id": 3, "payload": {}}
        card["events"][4:5] = [claim, request, {**request, "run_id": 4}]
        card["events"][-2]["run_id"] = card["events"][-1]["run_id"] = 5
        with patch.object(role_evidence, "pull_request") as pull:
            with self.assertRaisesRegex(WorkflowError, "different PR heads"):
                role_evidence.all_reviewed_prs(card)
        pull.assert_not_called()
        card["runs"][0]["metadata"]["approved_prs"][URL] = OLD_HEAD
        with patch.object(role_evidence, "pull_request", return_value=("example/project", "42", {
            "headRefOid": OLD_HEAD, "baseRefName": "develop", "state": "OPEN",
        })):
            self.assertEqual({URL: (URL, OLD_HEAD)}, role_evidence.all_reviewed_prs(card))

        card["events"].remove(claim)
        card["runs"][0]["metadata"]["approved_prs"][URL] = HEAD
        with patch.object(role_evidence, "pull_request") as pull:
            with self.assertRaisesRegex(WorkflowError, "no unique implementation claim"):
                role_evidence.all_reviewed_prs(card)
            pull.assert_not_called()

    def test_recovered_delivery_requires_exact_live_pr_and_unambiguous_history(self):
        for field, value in (("headRefOid", OLD_HEAD), ("baseRefName", "other"), ("state", "CLOSED")):
            with self.subTest(field=field):
                live = {"headRefOid": HEAD, "baseRefName": "develop", "state": "OPEN"}
                live[field] = value
                with patch.object(role_evidence, "pull_request", return_value=("example/project", "42", live)), \
                        self.assertRaisesRegex(WorkflowError, "recovered delivery handoff"):
                    role_evidence.all_reviewed_prs(retried_review_card())

        for scenario in ("missing base", "extra PR", "claimed retry", "non-implementation claim",
                         "duplicate claim", "changed provenance", "changes requested"):
            with self.subTest(scenario=scenario), patch.object(role_evidence, "pull_request") as pull:
                card = retried_review_card()
                pulls = card["runs"][-1]["metadata"]["pull_requests"]
                if scenario == "missing base":
                    del pulls[0]["base_branch"]
                elif scenario == "extra PR":
                    pulls.append({**pulls[0], "pr_url": URL.replace("/42", "/43")})
                elif scenario == "claimed retry":
                    card["events"].insert(3, {"kind": "claimed", "run_id": 3, "payload": {"source_status": "ready"}})
                elif scenario == "non-implementation claim":
                    card["events"][0]["payload"]["source_status"] = "review"
                elif scenario == "duplicate claim":
                    card["events"].insert(0, deepcopy(card["events"][0]))
                elif scenario == "changed provenance":
                    card["events"][1]["payload"] = {"implementer": "other", "reviewer": "reviewer"}
                else:
                    card["events"].insert(3, {"kind": "changes_requested", "run_id": 2})
                with self.assertRaises(WorkflowError):
                    role_evidence.all_reviewed_prs(card)
                pull.assert_not_called()

    def test_conflict_rework_requires_reviewed_head_and_approved_live_base(self):
        card = reviewed_card()
        card["task"]["title"] = "Test release"
        card["runs"][1]["metadata"]["pull_requests"][0].update(head_sha=HEAD, base_branch="develop")
        args = role_evidence.parser().parse_args(["rework-conflict", "t_a", URL])
        candidate = {"headRefOid": HEAD, "headRefName": "feature", "baseRefName": "develop", "state": "OPEN",
                     "mergeable": "CONFLICTING", "isDraft": True, "reviewDecision": None}
        with patch.object(role_evidence, "policy", return_value=MANIFEST), patch.object(role_evidence, "show", return_value=card), \
                patch.object(role_evidence, "references_db", return_value=Path("/fixture/kanban.db")), \
                patch.object(role_evidence, "record_rework"), patch.object(role_evidence, "gh_api", return_value=[]), \
                patch.object(role_evidence, "pull_request") as pull:
            stale = role_evidence.parser().parse_args(["rework", "--head", OLD_HEAD, "t_a", URL])
            with self.assertRaisesRegex(WorkflowError, "differs from the current independent acceptance"):
                stale.handler(stale)
            pull.assert_not_called()
            for changes in ({"headRefOid": OLD_HEAD}, {"mergeable": "UNKNOWN"}, {"state": "MERGED"},
                            {"baseRefName": "main"}):
                with self.subTest(changes=changes):
                    pull.return_value = ("example/project", "42", {**candidate, **changes})
                    with self.assertRaises(WorkflowError):
                        args.handler(args)
            pull.return_value = ("example/project", "42", candidate)
            result = args.handler(args)
            self.assertEqual(("rework_prepared", 2, "developer"),
                             (result["status"], result["review_run_id"], result["implementer"]))
            self.assertIn(f"example/project#42 at {HEAD}", result["reason"])
            card["task"]["workspace_kind"] = "worktree"
            pull.reset_mock()
            with self.assertRaisesRegex(WorkflowError, "needs a scratch workspace"):
                args.handler(args)
            pull.assert_not_called()

    def test_rework_pins_approval_from_a_previous_independent_acceptance(self):
        card = reviewed_card()
        previous = reviewed_card()
        previous["runs"][0]["metadata"]["approved_prs"][URL] = OLD_HEAD
        for event in card["events"]:
            event["run_id"] += 2
        for run in card["runs"]:
            run["id"] += 2
        card["runs"].extend(previous["runs"])
        card["events"][:0] = previous["events"]
        unrelated = review(sha="c" * 40, review_id=2)
        self.assertEqual({"id": 1, "head": OLD_HEAD, "operator": "operator"}, role_evidence.rework_approval(
            card, URL, HEAD, [review(sha=OLD_HEAD), unrelated], "operator"))
        self.assertIsNone(role_evidence.rework_approval(card, URL, HEAD, [unrelated], "operator"))
        self.assertEqual({"id": 3, "head": HEAD, "operator": "operator"}, role_evidence.rework_approval(
            card, URL, HEAD, [review(sha=OLD_HEAD), unrelated, review("DISMISSED", review_id=3)], "operator"))

    def test_stacked_candidate_needs_fresh_final_base_evidence(self):
        card = reviewed_card()
        component = card["runs"][1]["metadata"]["pull_requests"][0]
        component["stack_parent"] = "t_b"
        with self.assertRaisesRegex(WorkflowError, "final branch"):
            role_evidence.all_reviewed_prs(card)
        self.assertEqual(role_evidence.all_reviewed_prs(card, allow_stacked=True), {URL: (URL, HEAD)})
        component["stack_retargeted"] = True
        self.assertEqual(role_evidence.all_reviewed_prs(card), {URL: (URL, HEAD)})

    def test_required_statuses_must_exist_on_the_exact_head(self):
        pr = {"headRefOid": HEAD, "url": URL,
              "statusCheckRollup": [{"name": "unrelated", "conclusion": "SUCCESS"}]}
        entry = {"required_checks": ["build", "tests"]}
        runs = [{"name": "build", "head_sha": HEAD, "conclusion": "success"},
                {"name": "tests", "head_sha": OLD_HEAD, "conclusion": "success"}]
        with patch.object(role_evidence, "gh_api", side_effect=[runs, {"statuses": []}]):
            with self.assertRaisesRegex(WorkflowError, "exact PR head: tests"):
                role_evidence.require_head_checks("example/project", pr, entry)
        runs[1]["head_sha"] = HEAD
        with patch.object(role_evidence, "gh_api", side_effect=[runs, {"statuses": []}]):
            role_evidence.require_head_checks("example/project", pr, entry)

    def test_coordinator_merge_needs_explicit_repository_authority(self):
        pr = {"url": URL, "baseRefName": "develop", "headRefOid": HEAD}
        with patch.object(role_evidence, "pull_request", return_value=("example/project", "42", pr)), \
                patch.object(role_evidence, "gh_api") as api:
            for entry in ({"base_branch": "develop", "approvers": ["operator"]},
                          {"base_branch": "develop", "final_branch": "develop"}):
                with self.subTest(entry=entry):
                    policy = {**MANIFEST, "repositories": [{"url": "example/project", **entry}]}
                    with self.assertRaisesRegex(WorkflowError, "No final-branch merge authority"):
                        role_evidence.inspect_release(policy, URL, HEAD, merged=False)
        api.assert_not_called()

    def test_coordinator_merge_passes_the_exact_reviewed_head_to_gh(self):
        args = role_evidence.parser().parse_args(["merge", "t_a", URL, "--method", "squash"])
        card = managed_reviewed_card()
        landed = {"mergeCommit": {"oid": OLD_HEAD}}
        with patch.object(role_evidence, "policy", return_value=MANIFEST), patch.object(role_evidence, "show", return_value=card), \
                patch.object(role_evidence, "lock", return_value=nullcontext()), \
                patch.object(role_evidence, "pull_request", return_value=("example/project", "42", {
                    "state": "OPEN", "headRefOid": HEAD, "baseRefName": "develop",
                })), patch.object(role_evidence, "branch_tip", return_value=OLD_HEAD), \
                patch.object(role_evidence, "inspect_release", side_effect=[
                    ("example/project", "42", {}), ("example/project", "42", landed),
                ]) as inspect, patch.object(role_evidence, "merge_pr") as gh:
            self.assertEqual({"status": "merged", "url": URL, "merge_sha": OLD_HEAD}, args.handler(args))
        gh.assert_called_once_with("example/project", "42", "squash", HEAD)
        self.assertEqual([False, True], [entry.kwargs["merged"] for entry in inspect.call_args_list])

    def test_reads_committed_project_workflow_document(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            home = deployment.deployment_home(root)
            directory = workprompts.initialize(root / ".hermes-kanban-project-workflow")
            workprompts.register(home, directory)
            document = directory / "AGENTS.md"
            document.write_text("Review the parser first.\n")
            roles.git(directory, "add", "AGENTS.md")
            roles.git(directory, "-c", "user.name=Test", "-c", "user.email=test@example.org",
                      "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "commit", "-m", "Instructions")
            document.write_text("Uncommitted draft")
            with patch.object(roles, "hermes_home", return_value=home), \
                    patch.object(roles, "workprompt_repository", return_value=directory):
                self.assertEqual("Review the parser first.",
                                 roles.project_document(SimpleNamespace(path="AGENTS.md"))["text"])

    def test_app_only_project_settings_keep_the_default_worker_sandbox(self):
        import codex_runner
        import worker_sandbox

        with TemporaryDirectory() as temporary:
            home = Path(temporary).resolve() / ".hermes-local"
            bound_app_settings(home)
            with patch.object(codex_runner, "hermes_home", return_value=home):
                self.assertEqual(worker_sandbox.DEFAULT_POLICY, codex_runner.worker_sandbox_policy())

    def test_release_runs_gh_directly_with_scoped_app_authentication(self):
        with TemporaryDirectory() as temporary:
            home = Path(temporary).resolve() / ".hermes-local"
            path = bound_app_settings(home)
            key = home / github_app.PROJECT_KEY
            key.parent.mkdir(mode=0o700)
            key.touch(mode=0o600)
            personal = {"GH_TOKEN": "personal", "GH_CONFIG_DIR": "/personal", "GH_DEBUG": "api",
                        "PATH": str(home / "kanban-workflow/code/github-bin") + os.pathsep + os.environ["PATH"]}

            with patch.dict(os.environ, personal), patch.object(role_evidence, "hermes_home", return_value=home), \
                    patch.object(github_app, "installation_token", return_value="app-token") as token, \
                    patch.object(github_app, "run") as run:
                role_evidence.merge_pr("example/shared", "8", "squash", HEAD)
                config, repository = token.call_args.args
                self.assertEqual("workflow-app", config["slug"])
                self.assertEqual(str(key), config["private_key"])
                self.assertEqual("example/shared", repository)
                self.assertEqual(["gh", "pr", "merge", "8", "--squash", "--match-head-commit", HEAD, "--repo", repository], run.call_args.args[0])
                env = run.call_args.kwargs["env"]
                self.assertEqual("app-token", env["GH_TOKEN"])
                self.assertNotEqual("/personal", env["GH_CONFIG_DIR"])
                self.assertNotIn("GH_DEBUG", env)
                self.assertNotIn(str(home / "kanban-workflow/code/github-bin"), env["PATH"].split(os.pathsep))
                project_app_settings(path, "example/other", slug="renamed-app")
                role_evidence.merge_pr("example/other", "8", "squash", HEAD)
                self.assertEqual("renamed-app", token.call_args.args[0]["slug"])
                self.assertNotIn("repositories", token.call_args.args[0])
                path.unlink()
                with self.assertRaisesRegex(ValueError, "has no github-app.yaml"):
                    role_evidence.merge_pr("example/other", "8", "squash", HEAD)
                self.assertEqual(2, run.call_count)

    def test_scheduled_role_uses_a_clean_context_outside_the_dirty_workspace(self):
        manifest = {**MANIFEST, "slug": "example"}
        with TemporaryDirectory() as temporary:
            workspace = Path(temporary).resolve() / "workspace"
            workspace.mkdir()
            (workspace / "AGENTS.md").write_text("UNAPPROVED LOCAL DIRECTIONS")
            home = deployment.deployment_home(workspace)
            home.mkdir()
            state = home / "kanban-workflow" / "coordinator-scheduled-session.json"
            roles.save(state, {"session_id": "old-gateway-session", "cwd": str(workspace)})

            launches = []
            prompts = []

            def launch(argv, *, cwd, env, timeout):
                self.assertTrue(cwd.is_relative_to(home / "cache" / "scratch"))
                self.assertFalse((cwd / "AGENTS.md").exists())
                self.assertEqual(argv[argv.index("--in") + 1], str(cwd))
                self.assertNotIn("--no-restore-cwd", argv)
                self.assertNotIn("--skills", argv)
                self.assertEqual(argv[argv.index("--toolsets") + 1], roles.ROLE_TOOLSETS)
                self.assertNotIn(cwd, launches)
                self.assertTrue({"--resume", "--continue", "--create-if-missing"}.isdisjoint(argv))
                launches.append(cwd)
                prompts.append(argv[argv.index("-q") + 1])
                self.assertEqual(env["TERMINAL_CWD"], str(cwd))
                self.assertEqual(env["HERMES_KANBAN_HOME"], str(home))
                return '{"type":"result","exit_code":0,"text":"Reconciled the board","session_id":"gateway-session-id"}'

            with patch.object(roles, "hermes_home", return_value=home), \
                    patch.object(roles, "lock", return_value=nullcontext(object())), \
                    patch.object(roles, "policy", return_value=manifest), \
                    patch.object(roles, "workprompt_repository", return_value=workspace), \
                    patch.object(roles, "git") as git, \
                    patch.object(roles, "command", side_effect=launch):
                self.assertEqual(roles.scheduled_run("coordinator", "Project coordination prompt.")["status"], "reconciled")
                self.assertEqual(roles.scheduled_run("queue-audit", "Project coordination prompt.")["status"], "reconciled")
                self.assertEqual(roles.scheduled_run("architect", "Plan the project.")["status"], "reconciled")
            self.assertEqual(3, len(launches))
            self.assertTrue(prompts[0].startswith(f"Kanban board: {manifest['board']}\nProject workflow: {workspace}\n"))
            self.assertIn("Project repositories:", prompts[0])
            self.assertTrue(prompts[1].endswith("\n\nProject coordination prompt."))
            self.assertTrue(all(not path.exists() for path in launches))
            self.assertEqual("old-gateway-session", roles.load(state)["session_id"])
            self.assertFalse((home / "kanban-workflow" / "coordinator-scheduled-revision.json").exists())
            git.assert_not_called()

    def test_manual_memory_review_discovers_profiles_and_reports_failures(self):
        with TemporaryDirectory() as temporary, patch.dict(os.environ):
            parent = Path(temporary).resolve()
            workspace = parent / "workspace"
            workspace.mkdir()
            home = deployment.deployment_home(workspace)
            home.mkdir()
            workprompts.register(home, workprompts.initialize(parent / "project-workflow"))
            profiles = ("architect", "coordinator", "developer", "qa-checker", "reviewer")
            for profile in profiles:
                config = home / "profiles" / profile / "config.yaml"
                config.parent.mkdir(parents=True)
                config.write_text("{}\n")
            launches = {}

            def launch(argv, *, cwd, env, timeout):
                self.assertEqual(["hermes", "-p"], argv[:2])
                profile = argv[2]
                self.assertTrue(cwd.is_relative_to(home / "cache" / "scratch"))
                self.assertEqual(str(cwd), env["TERMINAL_CWD"])
                self.assertEqual("0", env["HERMES_ENABLE_PROJECT_PLUGINS"])
                self.assertEqual(f"skills,{roles.MEMORY_TOOLSET}", argv[argv.index("--toolsets") + 1])
                self.assertIn("--oneshot", argv)
                self.assertTrue({"--resume", "--continue", "--skills"}.isdisjoint(argv))
                self.assertIn("hermes-kanban-role:project-memory", argv[-1])
                launches[profile] = cwd
                if profile == "developer":
                    raise WorkflowError("Model unavailable")
                return '{"type":"result","exit_code":0,"text":"Memory reviewed"}'

            with patch.object(roles, "hermes_home", return_value=home), \
                    patch.object(roles, "command", side_effect=launch), \
                    patch.object(sys, "argv", ["roles.py", "refresh-memory"]), redirect_stdout(StringIO()) as output:
                self.assertEqual(1, roles.main())
            self.assertEqual(profiles, tuple(launches))
            self.assertEqual(len(profiles), len(set(launches.values())))
            self.assertTrue(all(not path.exists() for path in launches.values()))
            self.assertIn("developer (blocked) | Model unavailable", output.getvalue())
            self.assertIn("reviewer (completed) | Memory reviewed", output.getvalue())

    def test_gateway_role_tools_ignore_previous_scheduled_revision_state(self):
        with TemporaryDirectory() as temporary, patch.dict(os.environ):
            home = Path(temporary).resolve()
            roles.save(home / "kanban-workflow" / "coordinator-scheduled-revision.json", "obsolete state")
            with patch.object(roles, "hermes_home", return_value=home), \
                    patch.object(sys, "argv", ["roles.py", "--role", "coordinator", "project"]), \
                    patch.object(roles, "policy", return_value=MANIFEST), \
                    redirect_stdout(StringIO()) as output:
                self.assertEqual(0, roles.main())
            self.assertIn("example/project", output.getvalue())

    def test_archive_rechecks_every_accepted_pull_request(self):
        args = role_evidence.parser().parse_args(["archive", "t_a"])
        card = reviewed_card()
        secondary = URL.replace("42", "43")
        card["task"]["body"] += f"- <{secondary}>\n"
        card["runs"][0]["metadata"]["approved_prs"][secondary] = OLD_HEAD
        card["runs"][1]["metadata"]["pull_requests"].append({"pr_url": secondary})
        with patch.object(role_evidence, "policy", return_value=MANIFEST), \
                patch.object(role_evidence, "lock", return_value=nullcontext()), \
                patch.object(role_evidence, "show", return_value=card), \
                patch.object(role_evidence, "inspect_release", side_effect=[
                    ("example/project", "42", {"url": URL, "mergeCommit": {"oid": OLD_HEAD}}),
                    WorkflowError("not merged"),
                ]) as gate, \
                patch.object(role_evidence, "notify_planning_profile") as notify, \
                patch.object(role_evidence, "kanban") as native:
            with self.assertRaisesRegex(WorkflowError, "not merged"):
                args.handler(args)
        self.assertEqual(gate.call_count, 2)
        notify.assert_not_called()
        native.assert_not_called()

    def test_merge_handoff_ignores_approval_and_records_confirmed_revision_once(self):
        args = role_evidence.parser().parse_args(["notify-merges", "t_a"])
        card = managed_reviewed_card()
        secondary = URL.replace("/42", "/43")
        card["task"]["body"] += f"- <{secondary}>\n"
        reviewed, delivered = (run["metadata"] for run in card["runs"])
        reviewed["approved_prs"][secondary] = HEAD
        references = reviewed["review_evidence"]["references"]
        references.append({**references[0], "source": secondary, "url": secondary + "#issuecomment-2"})
        delivered["pull_requests"].append({**delivered["pull_requests"][0], "pr_url": secondary})
        merged = {"url": URL, "state": "MERGED", "mergedAt": "2026-01-03T10:00:00Z",
                  "baseRefName": "develop", "baseRefOid": "f" * 40, "headRefOid": HEAD,
                  "mergeCommit": {"oid": OLD_HEAD}}
        approved = {**merged, "url": secondary, "state": "OPEN", "mergedAt": None, "reviewDecision": "APPROVED"}
        with TemporaryDirectory() as temporary:
            project = workprompts.initialize(Path(temporary) / "project")
            (project / "cron.yaml").write_text("""jobs:
  strategic:
    elements:
      plan:
        profile: project-planner
""")
            with patch.object(role_evidence, "policy", return_value=MANIFEST), \
                    patch.object(role_evidence, "show", return_value=card), \
                    patch.object(role_evidence, "lock", return_value=nullcontext()), \
                    patch.object(role_evidence, "workprompt_repository", return_value=project), \
                    patch.object(role_evidence, "pull_request",
                                 side_effect=lambda url: ("example/project", url.rsplit("/", 1)[1],
                                                          merged if url == URL else approved)), \
                    patch.object(role_evidence, "gh_api", return_value={"status": "diverged"}) as api:
                baseline = workprompts.prompt_commit(project)
                result = args.handler(args)
                self.assertEqual("blocked", result["status"])
                self.assertIn("absent from develop", result["reason"])
                self.assertEqual([], result["notified"])
                self.assertEqual(baseline, workprompts.prompt_commit(project))
                api.return_value = {"status": "ahead"}
                self.assertEqual({"status": "checked", "notified": [URL]}, args.handler(args))
                revision = workprompts.prompt_commit(project)
                facts = workprompts.read_memory(project, "project-planner", revision)["facts"]
                [(name, notification)] = facts.items()
                self.assertEqual({}, workprompts.read_memory(project, "architect", revision)["facts"])
                self.assertIn("example/project#42", notification)
                self.assertIn(OLD_HEAD, notification)
                self.assertIn(URL, notification)
                self.assertEqual({"status": "checked", "notified": []}, args.handler(args))
                self.assertEqual(revision, workprompts.prompt_commit(project))
                integrated = workprompts.edit_memory(project, "project-planner", expected_commit=revision,
                                                    facts={name: f"Integrated {URL} at {OLD_HEAD}."}, escalations={})
                self.assertEqual({"status": "checked", "notified": []}, args.handler(args))
                self.assertEqual(integrated, workprompts.prompt_commit(project))
                api.assert_called_with(f"repos/example/project/compare/{OLD_HEAD}...develop")

    def test_merge_handoff_reports_missing_planning_assignment(self):
        with TemporaryDirectory() as temporary:
            project = workprompts.initialize(Path(temporary) / "project")
            (project / "cron.yaml").write_text("jobs: {strategic: {elements: {plan: null}}}\n")
            baseline = workprompts.prompt_commit(project)
            with patch.object(role_evidence, "workprompt_repository", return_value=project):
                with self.assertRaisesRegex(WorkflowError, r"jobs\.strategic\.elements\.plan\.profile"):
                    role_evidence.notify_planning_profile([("example/project", "42", URL, OLD_HEAD)])
            self.assertEqual(baseline, workprompts.prompt_commit(project))

    def test_archived_merge_handoff_backfills_each_verified_merge_once(self):
        args = role_evidence.parser().parse_args(["notify-merges", "t_a"])
        card = reviewed_card()
        card["task"]["status"] = "archived"
        card["events"].append({"kind": "archived"})
        card["runs"][1]["metadata"]["artifact_receipts"] = [
            {"filename": "verification.txt", "sha256": "a" * 64, "size": 12},
        ]
        secondary, unmerged, changed, wrong_base = [URL.replace("/42", f"/{number}") for number in range(43, 47)]
        merged = {"url": URL, "state": "MERGED", "mergedAt": "2026-01-03T10:00:00Z",
                  "baseRefName": "develop", "headRefOid": HEAD, "mergeCommit": {"oid": OLD_HEAD}}
        secondary_head, secondary_revision = "c" * 40, "d" * 40
        prs = {URL: merged,
               secondary: {**merged, "headRefOid": secondary_head, "mergeCommit": {"oid": secondary_revision}},
               unmerged: {**merged, "state": "OPEN", "mergedAt": None, "reviewDecision": "APPROVED"},
               changed: {**merged, "headRefOid": OLD_HEAD},
               wrong_base: {**merged, "baseRefName": "other"}}
        for url in (secondary, unmerged, changed, wrong_base):
            card["task"]["body"] += f"- <{url}>\n"
            card["runs"][0]["metadata"]["approved_prs"][url] = secondary_head if url == secondary else HEAD
            card["runs"][1]["metadata"]["pull_requests"].append({"pr_url": url})
        archived = deepcopy(card)

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "runtime"
            project = workprompts.initialize(root / "project")
            workprompts.register(home, project)
            with patch.object(role_evidence, "policy", return_value=MANIFEST), \
                    patch.object(role_evidence, "show", return_value=card), \
                    patch.object(role_evidence, "hermes_home", return_value=home), \
                    patch.object(role_evidence, "workprompt_repository", return_value=project), \
                    patch.object(role_evidence, "pull_request",
                                 side_effect=lambda url: ("example/project", url.rsplit("/", 1)[1],
                                                          {**prs[url], "url": url})), \
                    patch.object(role_evidence, "gh_api", return_value={"status": "ahead"}) as api, \
                    patch.object(role_evidence, "kanban") as native, \
                    patch.object(role_evidence, "board_write") as board_write:
                result = args.handler(args)
                self.assertEqual("blocked", result["status"])
                self.assertEqual([URL, secondary], result["notified"])
                self.assertEqual(
                    [f"{url}: {url} does not match the reviewed head and intended final branch"
                     for url in (changed, wrong_base)], result["reason"].splitlines())
                self.assertEqual([(f"repos/example/project/compare/{sha}...develop",)
                                  for sha in (OLD_HEAD, secondary_revision)],
                                 [call.args for call in api.call_args_list])
                revision = workprompts.prompt_commit(project)
                facts = workprompts.read_memory(project, "architect", revision)["facts"]
                expected = {}
                for number, url, sha in ((42, URL, OLD_HEAD), (43, secondary, secondary_revision)):
                    key = f"merged-pr-{sha256(f'example/project#{number}@{sha}'.encode()).hexdigest()}"
                    self.assertIn(f"example/project#{number} at merged revision `{sha}`", facts[key])
                    self.assertIn(url, facts[key])
                    expected[key] = f"Integrated {url} at {sha}."
                self.assertEqual(set(expected), set(facts))
                self.assertEqual({**result, "notified": []}, args.handler(args))
                self.assertEqual(revision, workprompts.prompt_commit(project))
                integrated = workprompts.edit_memory(project, "architect", expected_commit=revision,
                                                    facts=expected, escalations={})
                self.assertEqual({**result, "notified": []}, args.handler(args))
                self.assertEqual(integrated, workprompts.prompt_commit(project))
                self.assertEqual(expected, workprompts.read_memory(project, "architect", integrated)["facts"])
                self.assertEqual(archived, card)
                native.assert_not_called()
                board_write.assert_not_called()

    def test_archived_backfill_still_requires_independent_review(self):
        args = role_evidence.parser().parse_args(["notify-merges", "t_a"])
        card = reviewed_card()
        with patch.object(role_evidence, "lock", return_value=nullcontext()), \
                patch.object(role_evidence, "policy", return_value=MANIFEST), \
                patch.object(role_evidence, "show", return_value=card), \
                patch.object(role_evidence, "pull_request") as pull:
            card["task"]["status"] = "review"
            with self.assertRaisesRegex(WorkflowError, "must be Done"):
                args.handler(args)
            card["task"]["status"] = "archived"
            with self.assertRaisesRegex(WorkflowError, "must be Done"):
                role_evidence.merge(SimpleNamespace(card="t_a", url=URL))
            card["runs"][0]["profile"] = "developer"
            with self.assertRaisesRegex(WorkflowError, "independent reviewer"):
                args.handler(args)
            pull.assert_not_called()

    def test_merge_handoff_persists_verified_pr_when_a_sibling_fails(self):
        secondary = URL.replace("/42", "/43")
        card = reviewed_card()
        card["task"]["body"] += f"- <{secondary}>\n"
        card["runs"][0]["metadata"]["approved_prs"] = {secondary: HEAD, URL: HEAD}
        card["runs"][1]["metadata"]["pull_requests"].append({"pr_url": secondary})
        merged = {"url": URL, "state": "MERGED", "mergedAt": "2026-01-03T10:00:00Z",
                  "baseRefName": "develop", "headRefOid": HEAD, "mergeCommit": {"oid": OLD_HEAD}}
        secondary_revision = "c" * 40
        prs = {URL: ("example/project", "42", merged),
               secondary: ("example/project", "43", {**merged, "url": secondary,
                                                        "mergeCommit": {"oid": secondary_revision}})}

        def compare(endpoint):
            if OLD_HEAD in endpoint:
                return {"status": "ahead"}
            self.assertIn(secondary_revision, endpoint)
            return {"status": "diverged"}

        with TemporaryDirectory() as temporary, patch.dict(os.environ):
            root = Path(temporary)
            project = workprompts.initialize(root / "project")
            home = root / "runtime"
            workprompts.register(home, project)
            with patch.object(role_evidence, "policy", return_value=MANIFEST), \
                    patch.object(role_evidence, "show", return_value=card), \
                    patch.object(role_evidence, "hermes_home", return_value=home), \
                    patch.object(role_evidence, "pull_request", side_effect=prs.__getitem__), \
                    patch.object(role_evidence, "gh_api", side_effect=compare), \
                    patch.object(sys, "argv", ["role_evidence.py", "notify-merges", "t_a"]):
                revisions = []
                for expected in ([URL], []):
                    with redirect_stdout(StringIO()) as output:
                        self.assertEqual(1, role_evidence.main())
                    result = json.loads(output.getvalue())
                    self.assertEqual("blocked", result["status"])
                    self.assertEqual(expected, result["notified"])
                    self.assertIn(f"The merge commit for {secondary} is absent from develop", result["reason"])
                    revision = workprompts.prompt_commit(project)
                    revisions.append(revision)
                    facts = workprompts.read_memory(project, "architect", revision)["facts"]
                    [notification] = facts.values()
                    self.assertIn(f"example/project#42 at merged revision `{OLD_HEAD}`", notification)
                    self.assertNotIn(secondary, notification)
                self.assertEqual(revisions[0], revisions[1])


if __name__ == "__main__":
    unittest.main()
