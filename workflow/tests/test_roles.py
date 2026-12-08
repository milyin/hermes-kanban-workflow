"""Regression tests for the coordinator and Architect boundaries."""
# Copyright (c) 2026

from contextlib import nullcontext, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import github_app
import deployment
import roles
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
        self.assertEqual({URL: (URL, HEAD)}, roles.all_reviewed_prs(card))
        self.assertEqual("review-local", roles.review_target(card, "build-local"))
        card["runs"][0]["profile"] = "build-local"
        with self.assertRaisesRegex(WorkflowError, "independent reviewer"):
            roles.all_reviewed_prs(card)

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

    def test_dispatch_uses_native_dispatch_without_a_quota_precheck(self):
        args = roles.parser().parse_args(["dispatch"])
        with patch.object(roles, "lock", return_value=nullcontext()), \
                patch.object(roles, "command", return_value="false"), \
                patch.object(roles, "kanban", return_value='{"spawned": []}') as native:
            self.assertEqual(roles.perform(args), {"status": "dispatched", "dispatch": {"spawned": []}})
        native.assert_called_once_with("dispatch", "--json")

    def test_human_approval_must_be_current_and_exact(self):
        self.assertTrue(roles.exact_approval([review()], "operator", HEAD))
        self.assertTrue(roles.exact_approval([review(), review("COMMENTED", review_id=2)], "operator", HEAD))
        self.assertFalse(roles.exact_approval([review(sha=OLD_HEAD)], "operator", HEAD))
        self.assertFalse(roles.exact_approval([review(actor_type="Bot")], "operator", HEAD))
        signed = {**review(), "body": "Outcomes confirmed.\n\n— Codex (GPT-5)"}
        self.assertFalse(roles.exact_approval([signed], "operator", HEAD))
        self.assertFalse(roles.exact_approval([review(), review("DISMISSED", review_id=2)], "operator", HEAD))

    def test_last_completion_and_all_developer_handoff_prs_are_required(self):
        card = reviewed_card()
        self.assertEqual(roles.all_reviewed_prs(card), {URL: (URL, HEAD)})
        card["runs"][1]["metadata"]["pull_requests"].append({"pr_url": URL.replace("42", "43")})
        with self.assertRaisesRegex(WorkflowError, "every pull request"):
            roles.all_reviewed_prs(card)
        card["events"].append({"kind": "completed", "run_id": 3})
        with self.assertRaisesRegex(WorkflowError, "independent reviewer"):
            roles.latest_review(card)

    def test_conflict_handoff_requires_reviewed_head_and_approved_live_base(self):
        card = reviewed_card()
        card["runs"][1]["metadata"]["pull_requests"][0].update(head_sha=OLD_HEAD, base_branch="main")
        args = SimpleNamespace(card="t_a", url=URL)
        candidate = {"headRefOid": HEAD, "baseRefName": "develop", "state": "OPEN", "mergeable": "CONFLICTING"}
        with patch.object(roles, "policy", return_value=MANIFEST), patch.object(roles, "show", return_value=card), \
                patch.object(roles, "references_db", return_value=Path("/fixture/kanban.db")), \
                patch.object(roles, "pull_request") as pull:
            for changes in ({"headRefOid": OLD_HEAD}, {"mergeable": "UNKNOWN"}, {"state": "MERGED"},
                            {"baseRefName": "main"}):
                with self.subTest(changes=changes):
                    pull.return_value = ("example/project", "42", {**candidate, **changes})
                    with self.assertRaises(WorkflowError):
                        roles.conflict_handoff(args)
            pull.return_value = ("example/project", "42", candidate)
            result = roles.conflict_handoff(args)
            self.assertEqual(("merge_conflict", 2, "developer"),
                             (result["status"], result["review_run_id"], result["implementer"]))
            self.assertIn(f"example/project#42 at {HEAD}", result["reason"])
            card["task"]["workspace_kind"] = "worktree"
            pull.reset_mock()
            with self.assertRaisesRegex(WorkflowError, "new scratch card"):
                roles.conflict_handoff(args)
            pull.assert_not_called()

    def test_reviewer_completion_readies_only_the_current_accepted_handoff(self):
        args = roles.parser().parse_args(["--role", "reviewer", "finish-review", "t_a", "2"])
        with patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_a", "HERMES_KANBAN_RUN_ID": "2"}), \
                patch.object(roles, "policy", return_value=MANIFEST), \
                patch.object(roles, "show", return_value=reviewed_card()) as show, \
                patch.object(roles, "release", return_value={"status": "ready", "url": URL}) as release:
            self.assertEqual("ready", roles.perform(args)["status"])
            release.assert_called_once_with(SimpleNamespace(action="ready", card="t_a", url=URL))
            show.return_value["events"].append({"kind": "completed", "run_id": 3})
            with self.assertRaisesRegex(WorkflowError, "completion changed"):
                roles.perform(args)
            self.assertEqual(1, release.call_count)

    def test_reviewer_completion_readies_a_draft_from_a_url_handoff(self):
        card = reviewed_card()
        card["runs"][1]["metadata"]["pull_requests"] = [
            {"url": URL, "head_sha": OLD_HEAD, "base_branch": "main"},
        ]
        pull = {"isDraft": True, "headRefOid": HEAD, "baseRefName": "main", "state": "OPEN"}
        args = roles.parser().parse_args(["--role", "reviewer", "finish-review", "t_a", "2"])

        def mark_ready(*_):
            pull["isDraft"] = False

        with patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_a", "HERMES_KANBAN_RUN_ID": "2"}), \
                patch.object(roles, "policy", return_value=MANIFEST), patch.object(roles, "show", return_value=card), \
                patch.object(roles, "lock", return_value=nullcontext()), \
                patch.object(roles, "pull_request", return_value=("example/project", "42", pull)), \
                patch.object(roles, "release_gh", side_effect=mark_ready) as app:
            with self.assertRaisesRegex(WorkflowError, "unapproved project base"):
                roles.perform(args)
            pull.update(baseRefName="develop", headRefOid=OLD_HEAD)
            with self.assertRaisesRegex(WorkflowError, "no longer matches"):
                roles.perform(args)
            app.assert_not_called()
            pull["headRefOid"] = HEAD
            ready = roles.perform(args)["pull_requests"][0]
            self.assertEqual({"status": "ready", "url": URL, "head": HEAD, "changed": True}, ready)
            self.assertFalse(roles.perform(args)["pull_requests"][0]["changed"])
            app.assert_called_once_with("example/project", "ready", "42")

    def test_stacked_candidate_needs_fresh_final_base_evidence(self):
        card = reviewed_card()
        component = card["runs"][1]["metadata"]["pull_requests"][0]
        component["stack_parent"] = "t_b"
        with self.assertRaisesRegex(WorkflowError, "final branch"):
            roles.all_reviewed_prs(card)
        self.assertEqual(roles.all_reviewed_prs(card, allow_stacked=True), {URL: (URL, HEAD)})
        component["stack_retargeted"] = True
        self.assertEqual(roles.all_reviewed_prs(card), {URL: (URL, HEAD)})

    def test_required_statuses_must_exist_on_the_exact_head(self):
        pr = {"headRefOid": HEAD, "url": URL,
              "statusCheckRollup": [{"name": "unrelated", "conclusion": "SUCCESS"}]}
        entry = {"required_checks": ["build", "tests"]}
        runs = [{"name": "build", "head_sha": HEAD, "conclusion": "success"},
                {"name": "tests", "head_sha": OLD_HEAD, "conclusion": "success"}]
        with patch.object(roles, "gh_api", side_effect=[runs, {"statuses": []}]):
            with self.assertRaisesRegex(WorkflowError, "exact PR head: tests"):
                roles.require_head_checks("example/project", pr, entry)
        runs[1]["head_sha"] = HEAD
        with patch.object(roles, "gh_api", side_effect=[runs, {"statuses": []}]):
            roles.require_head_checks("example/project", pr, entry)

    def test_coordinator_merge_needs_explicit_repository_authority(self):
        pr = {"url": URL, "baseRefName": "develop", "headRefOid": HEAD}
        with patch.object(roles, "pull_request", return_value=("example/project", "42", pr)), \
                patch.object(roles, "gh_api") as api:
            for entry in ({"base_branch": "develop", "approvers": ["operator"]},
                          {"base_branch": "develop", "final_branch": "develop"}):
                with self.subTest(entry=entry):
                    policy = {**MANIFEST, "repositories": [{"url": "example/project", **entry}]}
                    with self.assertRaisesRegex(WorkflowError, "No final-branch merge authority"):
                        roles.inspect_release(policy, URL, HEAD, merged=False)
        api.assert_not_called()

    def test_coordinator_merge_passes_the_exact_reviewed_head_to_gh(self):
        args = roles.parser().parse_args(["merge", "t_a", URL, "--method", "squash"])
        card = reviewed_card()
        landed = {"mergeCommit": {"oid": OLD_HEAD}}
        with patch.object(roles, "policy", return_value=MANIFEST), patch.object(roles, "show", return_value=card), \
                patch.object(roles, "lock", return_value=nullcontext()), \
                patch.object(roles, "inspect_release", side_effect=[
                    ("example/project", "42", {}), ("example/project", "42", landed),
                ]) as inspect, patch.object(roles, "release_gh") as gh:
            self.assertEqual({"status": "merged", "url": URL, "merge_sha": OLD_HEAD}, roles.release(args))
        gh.assert_called_once_with("example/project", "merge", "42", "--squash", "--match-head-commit", HEAD)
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

            with patch.dict(os.environ, personal), patch.object(roles, "hermes_home", return_value=home), \
                    patch.object(github_app, "installation_token", return_value="app-token") as token, \
                    patch.object(github_app, "run") as run:
                roles.release_gh("example/shared", "ready", "8")
                config, repository = token.call_args.args
                self.assertEqual("workflow-app", config["slug"])
                self.assertEqual(str(key), config["private_key"])
                self.assertEqual("example/shared", repository)
                self.assertEqual(["gh", "pr", "ready", "8", "--repo", repository], run.call_args.args[0])
                env = run.call_args.kwargs["env"]
                self.assertEqual("app-token", env["GH_TOKEN"])
                self.assertNotEqual("/personal", env["GH_CONFIG_DIR"])
                self.assertNotIn("GH_DEBUG", env)
                self.assertNotIn(str(home / "kanban-workflow/code/github-bin"), env["PATH"].split(os.pathsep))
                project_app_settings(path, "example/other", slug="renamed-app")
                roles.release_gh("example/other", "ready", "8")
                self.assertEqual("renamed-app", token.call_args.args[0]["slug"])
                self.assertEqual(["example/other"], token.call_args.args[0]["repositories"])
                path.unlink()
                with self.assertRaisesRegex(ValueError, "has no github-app.yaml"):
                    roles.release_gh("example/other", "ready", "8")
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

    def test_retarget_changes_only_app_draft_base_after_verified_merge(self):
        parent = {"card": "t_b", "pr_url": URL.replace("42", "41"), "head_sha": OLD_HEAD, "branch": "kanban/t_b"}
        component = {"pr_url": URL, "stack_parent": "t_b", "stack_base": parent}
        card = {"task": {"status": "blocked"},
                "runs": [{"id": 4, "profile": "developer", "outcome": "review_requested",
                          "metadata": {"pull_requests": [component]}}]}
        calls = []
        remote_base = parent["branch"]
        comparison = "diverged"

        def api(endpoint, token, payload=None, *, method=None):
            nonlocal remote_base
            if endpoint.endswith("/git/ref/heads/develop"):
                return {"ref": "refs/heads/develop", "object": {"type": "commit", "sha": HEAD}}
            if "/compare/" in endpoint:
                return {"status": comparison}
            if method == "PATCH":
                calls.append(payload)
                remote_base = payload["base"]
                return {}
            return {"state": "open", "draft": True, "html_url": URL,
                    "head": {"sha": HEAD, "ref": "kanban/t_a", "repo": {"full_name": "example/project"}},
                    "base": {"ref": remote_base, "repo": {"full_name": "example/project"}},
                    "user": {"login": "example-app[bot]", "type": "Bot"}}

        app = SimpleNamespace(load_config=lambda: {"slug": "example-app"},
                              installation_token=lambda *a, **k: "test", api=api)
        args = roles.parser().parse_args(["retarget", "t_a", URL])
        with patch.dict(sys.modules, {"github_app": app}), \
                patch("kanban.verified_stack_base", return_value={**parent, "merge_sha": OLD_HEAD}), \
                patch.object(roles, "policy", return_value=MANIFEST), \
                patch.object(roles, "show", return_value=card), \
                patch.object(roles, "lock", return_value=nullcontext()):
            with self.assertRaisesRegex(WorkflowError, "merge is absent"):
                roles.perform(args)
            self.assertEqual(calls, [])
            comparison = "ahead"
            self.assertTrue(roles.perform(args)["changed"])
            self.assertFalse(roles.perform(args)["changed"])
            remote_base = parent["branch"]
            card["task"].update(status="running", assignee="developer", current_run_id=5)
            card["runs"].append({"id": 5, "profile": "developer"})
            with self.assertRaisesRegex(WorkflowError, "current implementation run"):
                roles.retarget_draft(args, developer_run=4)
            self.assertTrue(roles.retarget_draft(args, developer_run=5)["changed"])
        self.assertEqual(calls, [{"base": "develop"}, {"base": "develop"}])

    def test_archive_rechecks_every_accepted_pull_request(self):
        args = roles.parser().parse_args(["archive", "t_a"])
        card = reviewed_card()
        secondary = URL.replace("42", "43")
        card["task"]["body"] += f"- <{secondary}>\n"
        card["runs"][0]["metadata"]["approved_prs"][secondary] = OLD_HEAD
        card["runs"][1]["metadata"]["pull_requests"].append({"pr_url": secondary})
        with patch.object(roles, "policy", return_value=MANIFEST), \
                patch.object(roles, "lock", return_value=nullcontext()), \
                patch.object(roles, "show", return_value=card), \
                patch.object(roles, "inspect_release", side_effect=[("example/project", "42", {}), WorkflowError("not merged")]) as gate, \
                patch.object(roles, "kanban") as native:
            with self.assertRaisesRegex(WorkflowError, "not merged"):
                roles.release(args)
        self.assertEqual(gate.call_count, 2)
        native.assert_not_called()


if __name__ == "__main__":
    unittest.main()
