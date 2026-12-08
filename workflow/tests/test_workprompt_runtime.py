# Copyright (c) 2026

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

WORKFLOW = Path(__file__).resolve().parents[1]
SCRIPTS = WORKFLOW.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(WORKFLOW))

import role_plugin
import kanban
from evidence_only import REQUEST_FILE, admit_evidence_only, evidence_dispatch
from runtime_packages import deploy, prepare
import workprompts


@unittest.skipUnless(os.environ.get("TEST_HERMES_PROJECT_CLI") == "1", "requires native Hermes")
class KanbanConflictReopenTest(unittest.TestCase):
    def test_repaired_publication_reaches_native_review_from_triage(self):
        from hermes_cli import kanban_db as board, kanban_db_connect

        with tempfile.TemporaryDirectory() as area, patch.dict(os.environ, {"HERMES_HOME": area}):
            path = Path(area) / "kanban.db"
            with kanban_db_connect.connect_closing(db_path=path) as connection:
                card = board.create_task(connection, title="Published draft", assignee="build-local")
                run = board.claim_task(connection, card).current_run_id
                self.assertTrue(board.block_task(connection, card, kind="capability", expected_run_id=run))
                connection.execute("UPDATE tasks SET status = 'triage' WHERE id = ?", (card,))
                pull = {"pr_url": "https://github.com/example/project/pull/42", "head_sha": "a" * 40}
                verification = {"card": card, "run_id": run, "database": str(path), "summary": "Repaired receipts",
                                "profile": "build-local", "reviewer": "review-local",
                                "metadata": {"publication_repair_run": run, "pull_requests": [pull]}}
                self.assertEqual("review", role_plugin.review_repaired_publication(verification)["status"])
                task = board.get_task(connection, card)
                self.assertEqual(("review", "review-local"), (task.status, task.assignee))
                self.assertEqual("review_requested", board.latest_run(connection, card).outcome)

    def test_evidence_dispatch_cli_uses_the_deployment_home(self):
        with tempfile.TemporaryDirectory() as area:
            env = {**os.environ, "HERMES_HOME": area, "HERMES_KANBAN_HOME": area,
                   "HERMES_ENABLE_PROJECT_PLUGINS": "0"}
            result = subprocess.run([sys.executable, "-B", str(WORKFLOW / "evidence_only.py"), "default"],
                                    capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual([], json.loads(result.stdout)["spawned"])

    def test_native_dispatch_waives_only_active_pr_for_the_exact_evidence_request(self):
        from hermes_cli import kanban_db as board, kanban_db_connect
        from hermes_cli import kanban_db_dispatch as dispatcher

        with tempfile.TemporaryDirectory() as area, patch.dict(os.environ, {"HERMES_HOME": area}):
            home = Path(area)
            with kanban_db_connect.connect_closing(db_path=home / "kanban.db") as connection:
                workspace = str(home / "card-worktree")
                card = board.create_task(connection, title="Test a draft", assignee="build-local",
                                         workspace_kind="scratch", workspace_path=workspace)
                run = board.claim_task(connection, card).current_run_id
                self.assertTrue(board.block_task(connection, card, kind="capability", expected_run_id=run))
                board.add_comment(connection, card, "operator", "https://github.com/example/project/pull/42")
                self.assertTrue(board.unblock_task(connection, card))
                workspace = board.get_task(connection, card).workspace_path
                self.assertEqual("active_pr", dispatcher.check_respawn_guard(connection, card))
                receipt = home / "kanban-workflow" / "cards" / "default" / card / REQUEST_FILE
                data = {"card": card, "board": "default", "after_run": run, "workspace": workspace,
                        "url": "https://github.com/example/project/pull/42", "head": "a" * 40,
                        "components": [{"mode": "read_only"}]}
                for change in ({"card": "t_wrong"}, {"workspace": "/wrong-workspace"}, {"after_run": run + 1}):
                    kanban.save(receipt, {**data, **change})
                    self.assertEqual("active_pr", admit_evidence_only(dispatcher.check_respawn_guard, home, "default",
                                                                      connection, card, lane="ready"))
                kanban.save(receipt, data)
                with patch.object(dispatcher, "_profile_exists_fn", return_value=lambda _: True):
                    ordinary = dispatcher.dispatch_once(connection, dry_run=True, max_spawn=1, board="default")
                    self.assertEqual([(card, "active_pr")], ordinary.respawn_guarded)
                    with evidence_dispatch(home, "default"):
                        evidence = dispatcher.dispatch_once(connection, dry_run=True, max_spawn=1, board="default")
                    self.assertEqual([card], [item[0] for item in evidence.spawned])
                self.assertEqual("rate_limit_cooldown", admit_evidence_only(
                    lambda *args, **kwargs: "rate_limit_cooldown", home, "default", connection, card, lane="ready"))

    def test_requeues_session_restart_without_editing_the_original_specification(self):
        from hermes_cli import kanban_db as board, kanban_db_connect

        with tempfile.TemporaryDirectory() as area, patch.dict(os.environ, {"HERMES_HOME": area}):
            path = Path(area) / "kanban.db"
            with kanban_db_connect.connect_closing(db_path=path) as connection:
                for lane in ("blocked", "triage"):
                    with self.subTest(lane=lane):
                        card = board.create_task(connection, title="Preserve title", body="Preserve specification",
                                                 assignee="build-local")
                        run = board.claim_task(connection, card).current_run_id
                        self.assertTrue(board.block_task(connection, card, kind="capability", expected_run_id=run))
                        if lane == "triage":
                            connection.execute("UPDATE tasks SET status = 'triage' WHERE id = ?", (card,))
                            board.add_comment(connection, card, "operator", "https://github.com/example/project/pull/42")
                        args = {"card": card, "run_id": run, "thread_id": "old", "database": str(path),
                                "profile": "build-local", "outcome": "blocked", "first_request": True, "reason": "Saved conversation is unreadable."}
                        result = role_plugin.requeue_session_restart(args)
                        self.assertEqual("restart", result["codex_session"])
                        self.assertIn(result["status"], {"ready", "todo"})
                        self.assertEqual("active_pr" if lane == "triage" else None, result.get("dispatch_hold"))
                        task = board.get_task(connection, card)
                        self.assertEqual(("Preserve title", "Preserve specification", "build-local"),
                                         (task.title, task.body, task.assignee))
                        self.assertEqual("blocked", board.latest_run(connection, card).outcome)

    def test_completed_review_returns_to_implementer_and_invalidates_dependents(self):
        from hermes_cli import kanban_db as board, kanban_db_connect

        with tempfile.TemporaryDirectory() as area:
            environment = patch.dict(os.environ, {"HERMES_HOME": area, "HERMES_ENABLE_PROJECT_PLUGINS": "0"})
            environment.start()
            self.addCleanup(environment.stop)
            path = Path(area) / "kanban.db"
            with kanban_db_connect.connect_closing(db_path=path) as connection:
                parent = board.create_task(connection, title="Generator change", assignee="build-local")
                self.assertTrue(board.request_review(connection, parent, reviewer="review-local", summary="Draft tested"))
                review_run = board.claim_review_task(connection, parent)
                self.assertEqual((True, "build-local"), board.request_changes(
                    connection, parent, reason="Cover the missing case", expected_run_id=review_run.current_run_id,
                ))
                self.assertEqual("build-local", board.get_task(connection, parent).assignee)
                self.assertTrue(board.request_review(connection, parent, reviewer="review-local", summary="Case added"))
                self.assertTrue(board.complete_task(connection, parent, result="Accepted"))
                completion = next(event for event in board.list_events(connection, parent) if event.kind == "completed")
                child = board.create_task(connection, title="Consumer change", parents=[parent])
                self.assertTrue(board.complete_task(connection, child, result="Accepted"))
                receipt = {"card": parent, "review_run_id": completion.run_id, "implementer": "build-local",
                           "database": str(path), "reason": "Resolve conflict in example/project#42"}

            self.assertEqual("ready", role_plugin.reopen_conflicted_card(receipt)["status"])
            with kanban_db_connect.connect_closing(db_path=path) as connection:
                task = board.get_task(connection, parent)
                self.assertEqual(("ready", "build-local", None), (task.status, task.assignee, task.completed_at))
                self.assertEqual("todo", board.get_task(connection, child).status)
                self.assertEqual(receipt["reason"], board.list_comments(connection, parent)[-1].body)
                self.assertIn("review_reopened", [event.kind for event in board.list_events(connection, parent)])
            with self.assertRaisesRegex(ValueError, "changed"):
                role_plugin.reopen_conflicted_card(receipt)


class PluginFixture:
    def __init__(self):
        self.tools = {}
        self.hooks = {}
        self.skills = {}

    def register_tool(self, **tool):
        self.tools[tool["name"]] = tool

    def register_skill(self, name, path, description, frontmatter):
        self.skills[name] = path

    def register_hook(self, name, callback):
        self.hooks[name] = callback


class WorkpromptRuntimeTest(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        root = Path(area.name).resolve()
        self.runtime = root / ".hermes-local"
        self.repo = root / "workprompts"
        self.initial = {role: f"Committed guidance for {role}.\n"
                        for role in (*workprompts.PROFILES, "qa-checker", "default")}
        workprompts.initialize(self.repo, templates=self.initial)
        workprompts.register(self.runtime, self.repo)
        deploy(prepare(WORKFLOW.parent, self.runtime))
        python = self.runtime / "workflow-venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
        python.chmod(0o700)

    def plugin(self, role):
        fixture = PluginFixture()
        home = self.runtime if role == "default" else self.runtime / "profiles" / role
        location = home / "plugins" / "hermes-kanban-role" / "__init__.py"
        with patch.object(role_plugin, "__file__", str(location)):
            role_plugin.register(fixture)
        return fixture

    def test_completed_review_hook_handles_only_the_review_workers_own_run(self):
        complete = self.plugin("reviewer").hooks["kanban_task_completed"]
        with patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_a", "HERMES_KANBAN_RUN_ID": "2"}), \
                patch.object(role_plugin.subprocess, "run", return_value=SimpleNamespace(stdout='{"status":"ready"}')) as run:
            complete(task_id="t_b", run_id=2)
            complete(task_id="t_a", run_id=3)
            run.assert_not_called()
            complete(task_id="t_a", run_id=2)
            self.assertEqual(["--profile", "reviewer", "finish-review", "t_a", "2"], run.call_args.args[0][-5:])

    def test_developer_records_pending_references_before_reviewing_its_card(self):
        before_review = self.plugin("developer").hooks["pre_tool_call"]
        result_path = self.runtime / "kanban-workflow/cards/default/t_a/runs/2/result.json"
        kanban.save(result_path, {"status": "ready", "references_writeback": {"status": "pending"}})
        worker = {"HERMES_KANBAN_TASK": "t_a", "HERMES_KANBAN_RUN_ID": "2", "HERMES_KANBAN_BOARD": "default"}
        with patch.dict(os.environ, worker), patch.object(role_plugin.subprocess, "run") as run:
            before_review(tool_name="terminal")
            before_review(tool_name="kanban_request_review", args={"task_id": "t_b"})
            run.assert_not_called()
            run.return_value.stdout = '{"references_writeback":{"status":"failed","reason":"Card moved"}}'
            blocked = before_review(tool_name="kanban_request_review", args={})
            self.assertEqual("block", blocked["action"])
            self.assertIn("Card moved", blocked["message"])
            run.return_value.stdout = '{"references_writeback":{"status":"verified"}}'
            self.assertIsNone(before_review(tool_name="kanban_request_review", args={}))
            self.assertEqual(["references", "t_a", "2", "--board", "default"], run.call_args.args[0][-5:])

    def test_evidence_handoff_requires_pinned_receipts_and_no_publication_metadata(self):
        before_review = self.plugin("developer").hooks["pre_tool_call"]
        path = self.runtime / "kanban-workflow/cards/default/t_a/runs/2/result.json"
        draft = {"url": "https://github.com/example/project/pull/42", "head": "a" * 40, "base": "main"}
        kanban.save(path, {"status": "ready", "metadata": {"evidence_draft": draft}})
        worker = {"HERMES_KANBAN_TASK": "t_a", "HERMES_KANBAN_RUN_ID": "2", "HERMES_KANBAN_BOARD": "default"}
        with patch.dict(os.environ, worker), patch.object(role_plugin.subprocess, "run") as run:
            data = {"evidence_draft": draft, "artifact_attachment_ids": ["attachment-1"]}
            rejected = before_review(tool_name="kanban_request_review", args={"metadata": {**data, "pr_url": draft["url"]}})
            self.assertEqual("block", rejected["action"])
            self.assertIsNone(before_review(tool_name="kanban_request_review", args={"metadata": data}))
            run.assert_not_called()

    @unittest.skipUnless(os.environ.get("TEST_HERMES_PROJECT_CLI") == "1", "requires native Hermes")
    def test_implementation_hook_writes_references_on_a_native_board(self):
        from hermes_cli import kanban_db as board, kanban_db_connect

        home = self.runtime
        database = home / "kanban.db"
        workspace = home / "fixture-workspace"
        workspace.mkdir()
        env = {"HERMES_HOME": str(home), "HERMES_KANBAN_HOME": str(home), "HERMES_ENABLE_PROJECT_PLUGINS": "0",
               "HERMES_KANBAN_BOARD": "default", "HERMES_KANBAN_DB": str(database)}
        with patch.dict(os.environ, env), kanban_db_connect.connect_closing(db_path=database) as connection:
            card = board.create_task(connection, title="Fixture development card", body="Keep this specification.",
                                     assignee="build-local", workspace_kind="scratch", workspace_path=str(workspace))
            run = board.claim_task(connection, card).current_run_id
            result_path = home / f"kanban-workflow/cards/default/{card}/runs/{run}/result.json"
            url = "https://github.com/example/project/pull/42"
            sha = "a" * 40
            kanban.save(result_path, {"status": "ready", "metadata": {
                "pull_requests": [{"pr_url": url, "head_sha": sha, "published_head_sha": sha}],
            }, "references_writeback": {"status": "pending", "urls": [url]}})
            before_review = self.plugin("build-local").hooks["pre_tool_call"]
            with patch.dict(os.environ, {"HERMES_KANBAN_TASK": card, "HERMES_KANBAN_RUN_ID": str(run)}):
                self.assertIsNone(before_review(tool_name="kanban_request_review", args={"reviewer": "review-local"}))
                self.assertEqual("verified", kanban.load(result_path)["references_writeback"]["status"])
                self.assertIn(f"Keep this specification.\n\n## References\n\n- <{url}>",
                              board.get_task(connection, card).body)
                self.assertTrue(board.request_review(connection, card, reviewer="review-local", summary="Fixture verified",
                                                     expected_run_id=run))
                self.assertEqual("review", board.get_task(connection, card).status)

    def test_all_profiles_get_current_committed_context_under_the_managed_rules(self):
        for role in self.initial:
            with self.subTest(role=role):
                plugin = self.plugin(role)
                self.assertNotIn("hermes_workprompt", plugin.tools)
                self.assertEqual({"project-memory"}, plugin.skills.keys())
                self.assertEqual((WORKFLOW / "code/skills/project-memory/SKILL.md").read_bytes(),
                                 plugin.skills["project-memory"].read_bytes())
                self.assertEqual({role_plugin.MEMORY}, {name for name, tool in plugin.tools.items()
                                                      if tool["toolset"] == role_plugin.MEMORY_TOOLSET})
                self.assertIn(self.initial[role].strip(), plugin.hooks["pre_llm_call"]()["context"])
                self.assertIn("managed workflow instructions and existing permissions",
                              plugin.hooks["pre_llm_call"]()["context"])
                self.assertIn("pre_tool_call", plugin.hooks)
                self.assertIn("kanban_task_completed", plugin.hooks)
                self.assertEqual({"hermes_restart_codex_session", "hermes_merge_reviewed_pr",
                                  "hermes_return_merge_conflict", "hermes_archive_delivered_card"},
                                 {name for name, tool in plugin.tools.items()
                                  if tool["toolset"] == role_plugin.DELIVERY_TOOLSET})
                self.assertNotIn("hermes_kanban_role", plugin.tools)

    def test_operator_prompt_commit_is_loaded_and_profiles_cannot_commit_prompts(self):
        plugin = self.plugin("coordinator")
        baseline = workprompts.prompt_commit(self.repo)
        local = self.repo / "coordinator/prompt.md"
        updated = "Updated project workflow\n"
        local.write_text(updated)
        hook = plugin.hooks["pre_llm_call"]
        self.assertNotIn(updated.strip(), hook()["context"])

        python = self.runtime / "workflow-venv/bin/python"
        result = subprocess.run([str(python), str(self.runtime / "kanban-workflow/roles.py"),
                                 "--role", "coordinator", "workprompt-commit"],
                                capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertEqual(baseline, workprompts.prompt_commit(self.repo))
        workprompts._git(self.repo, "add", "coordinator/prompt.md")
        workprompts._git(self.repo, "commit", "-m", "Update Coordinator instructions")
        self.assertIn(updated.strip(), hook()["context"])
        self.assertNotIn(self.initial["coordinator"].strip(), hook()["context"])

    def test_unconfigured_runtime_injects_only_the_shipped_review_target(self):
        (self.runtime / workprompts.WORKPROMPTS_ROOT_FILE).unlink()
        plugin = self.plugin("developer")
        self.assertEqual({"context": "Default review target for new work: reviewer."},
                         plugin.hooks["pre_llm_call"]())
        tool = plugin.tools[role_plugin.MEMORY]["handler"]
        self.assertEqual("unconfigured", json.loads(tool({"action": "read"}))["status"])

    def test_all_profiles_commit_and_load_only_their_own_memory(self):
        profiles = tuple(self.initial)
        initial = workprompts.prompt_commit(self.repo)
        for role in profiles:
            with self.subTest(role=role):
                plugin = self.plugin(role)
                handler = plugin.tools[role_plugin.MEMORY]["handler"]
                self.assertEqual({}, json.loads(handler({"action": "read"}))["facts"])
                fact = f"A verified fact for the {role}."
                updated = {"action": "commit", "facts": {"verified": fact + "\n"}, "escalations": {},
                           "expected_revision": initial}
                self.assertEqual("blocked", json.loads(handler({**updated, "profile": "operator"}))["status"])
                self.assertEqual("committed", json.loads(handler(updated))["status"])
                commit = workprompts.prompt_commit(self.repo)
                self.assertEqual(f"{role}/memory/verified.md", workprompts._git_text(self.repo, "diff", "--name-only", "HEAD^", commit))
                self.assertEqual("", workprompts._git_text(self.repo, "status", "--porcelain"))
                self.assertEqual("blocked", json.loads(handler({**updated, "facts": {"verified": "Outdated edit"}}))["status"])
                self.assertEqual(commit, workprompts.prompt_commit(self.repo))
                context = self.plugin(role).hooks["pre_llm_call"]()["context"]
                self.assertIn(fact, context)
                self.assertIn(self.initial[role].strip(), context)
                for other in set(profiles) - {role}:
                    self.assertNotIn(f"A verified fact for the {other}.", context)

    def test_profile_logs_distinct_occurrences_and_resolves_escalation_with_memory(self):
        plugin = self.plugin("coordinator")
        handler = plugin.tools[role_plugin.MEMORY]["handler"]

        def commit(revision, facts, escalations):
            return json.loads(handler({"action": "commit", "expected_revision": revision,
                                       "facts": facts, "escalations": escalations}))

        initial = workprompts.prompt_commit(self.repo)
        name = "missing-pr-link"
        self.assertEqual("blocked", commit(initial, {"../outside": "Invalid"}, {})["status"])
        first = commit(initial, {name: "Verify the PR link before review."}, {
            name: {"summary": "PR links are repeatedly missing.", "occurrences": {"t_a:1": "Restored PR link"}},
        })["revision"]
        self.assertEqual(3, len(workprompts._git_text(self.repo, "diff", "--name-only", initial, first).splitlines()))
        second = commit(first, {}, {name: {"occurrences": {"t_b:2": "Restored another link"}}})["revision"]
        self.assertEqual(second, commit(first, {}, {name: {"occurrences": {"t_b:2": "Repeated call"}}})["revision"])
        state = json.loads(handler({"action": "read"}))
        self.assertEqual(2, len(state["escalations"][name]["log"].splitlines()))
        context = plugin.hooks["pre_llm_call"]()["context"]
        self.assertIn("PR links are repeatedly missing.", context)
        self.assertNotIn("Restored another link", context)
        self.assertEqual("blocked", commit(first, {}, {name: None})["status"])
        resolved = commit(second, {name: "The new handoff inserts PR links."}, {name: None})["revision"]
        self.assertEqual({}, json.loads(handler({"action": "read"}))["escalations"])
        self.assertTrue(workprompts._git_text(self.repo, "show", f"{resolved}^:coordinator/escalate/{name}.log"))

    def test_managed_refresh_enables_plugins_without_replacing_profile_tools(self):
        safeguards = {}
        for profile in self.initial:
            home = self.runtime if profile == "default" else self.runtime / "profiles" / profile
            home.mkdir(parents=True, exist_ok=True)
            settings = home / "config.yaml"
            settings.write_text("model:\n  default: operator-selected\nplatform_toolsets:\n  cli: [terminal, file]\n")
            safeguards[profile] = (settings, settings.read_bytes())
        args = SimpleNamespace(refresh=True, provider=None, codex_model=None, profile_model=None)
        with patch.object(kanban, "hermes_home", return_value=self.runtime), \
                patch.object(kanban.shutil, "which", return_value="/test/bin/tool"), \
                patch.object(kanban, "managed_skill_locked", return_value=True), \
                patch.object(kanban, "command") as command, patch("builtins.print"):
            kanban.cmd_install(args)
        commands = [call.args[0] for call in command.call_args_list]
        for profile, (settings, original) in safeguards.items():
            with self.subTest(profile=profile):
                plugin = settings.parent / "plugins" / "hermes-kanban-role"
                self.assertIn("pre_llm_call", (plugin / "plugin.yaml").read_text())
                self.assertIn(["hermes", "-p", profile, "plugins", "enable", "hermes-kanban-role"], commands)
                self.assertEqual(original, settings.read_bytes())
                changes = [args[5:] for args in commands if args[:5] == ["hermes", "-p", profile, "config", "set"]
                           and args[5].startswith("platform_toolsets.")]
                self.assertEqual([["platform_toolsets.cli",
                                   json.dumps(["terminal", "file", "skills", "hermes_kanban_memory"])]], changes)
        self.assertTrue((self.runtime / "scripts" / "hermes-kanban-proxy.sh").is_file())

    def test_dedicated_tools_use_fixed_commands_and_typed_arguments(self):
        plugin = self.plugin("qa-checker")
        url = "https://github.com/example/project/pull/42"
        cases = [
            ("hermes_restart_codex_session", {"reason": "Saved thread is broken"},
             ["restart-session", "--", "t_a", "Saved thread is broken"]),
            ("hermes_merge_reviewed_pr", {"pr_url": url, "method": "squash"},
             ["merge", "--method", "squash", "--", "t_a", url]),
            ("hermes_return_merge_conflict", {"pr_url": url}, ["rework-conflict", "--", "t_a", url]),
            ("hermes_archive_delivered_card", {}, ["archive", "--", "t_a"]),
        ]
        for name, arguments, command in cases:
            with self.subTest(tool=name), patch.object(role_plugin.subprocess, "run",
                                                      return_value=SimpleNamespace(stdout='{"status":"blocked"}')) as run:
                tool = plugin.tools[name]
                args = {"task_id": "t_a", **arguments}
                self.assertEqual(set(args), set(tool["schema"]["parameters"]["required"]))
                self.assertEqual("blocked", json.loads(tool["handler"](args))["status"])
                self.assertEqual(["--profile", "qa-checker", *command], run.call_args.args[0][2:])


if __name__ == "__main__":
    unittest.main()
