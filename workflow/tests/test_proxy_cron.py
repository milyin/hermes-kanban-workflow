# Copyright (c) 2026

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, call, patch

WORKFLOW = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(WORKFLOW / "code"), str(WORKFLOW), str(WORKFLOW.parent / "scripts")]

import proxy_cron
import roles


class ProxyCronTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.project = root / "project"
        self.project.mkdir()
        self.system = WORKFLOW / "code"
        self.state = root / "state.json"

    def test_recovery_tick_runs_while_a_previous_proxy_invocation_is_busy(self):
        home = self.project.parent / "home"
        with patch.object(sys, "argv", ["proxy_cron.py"]), \
                patch.object(proxy_cron, "hermes_home", return_value=home), \
                patch.object(proxy_cron, "installation_root", return_value=home.parent), \
                patch.object(proxy_cron, "workprompt_repository", return_value=self.project), \
                patch.object(proxy_cron, "lock", return_value=nullcontext(None)), \
                patch.object(proxy_cron, "recovery_tick") as tick, \
                patch.object(proxy_cron, "run_due") as run:
            self.assertEqual(0, proxy_cron.main())
        tick.assert_called_once_with(home)
        run.assert_not_called()

    def test_shipped_jobs_grant_board_tools_only_to_the_intended_memory_passes(self):
        jobs = proxy_cron.effective_jobs(self.system, None)
        board_memory = f"kanban,terminal,skills,{roles.MEMORY_TOOLSET}"
        memory = f"skills,{roles.MEMORY_TOOLSET}"
        self.assertEqual({
            "plan": f"kanban,terminal,file,skills,{roles.MEMORY_TOOLSET}",
            "architect-memory": memory,
            "coordinator-memory": memory,
            "developer-memory": board_memory,
            "reviewer-memory": board_memory,
            "cards": f"kanban,terminal,file,skills,{roles.MEMORY_TOOLSET}",
            "keep-flowing": f"kanban,terminal,file,skills,hermes_kanban_delivery,{roles.MEMORY_TOOLSET}",
        }, {name: element["toolsets"] for job in jobs.values() for name, element in job["elements"].items()})

    def test_all_applicable_windows_admit(self):
        result = {"rateLimitsByLimitId": {"codex": {
            "primary": {"usedPercent": 40, "windowDurationMins": 60, "resetsAt": 2800},
            "secondary": {"usedPercent": 60, "windowDurationMins": 120, "resetsAt": 4600},
        }}}
        quota = proxy_cron.quota_windows(result, "codex", 1000)
        self.assertFalse(quota["admitted"])
        self.assertEqual([640, 1720], [window["catches_up_at"] for window in quota["windows"]])
        self.assertEqual(1720, quota["catches_up_at"])
        self.assertEqual("1970-01-01T00:28:40Z", quota["catches_up_at_utc"])
        exhaustion = proxy_cron.quota_windows(result, "codex", 1000, "exhaustion")
        self.assertTrue(exhaustion["admitted"])
        self.assertEqual(quota["catches_up_at"], exhaustion["catches_up_at"])
        self.assertTrue(proxy_cron.quota_windows(result, "codex", quota["catches_up_at"])["admitted"])
        with self.assertRaisesRegex(proxy_cron.WorkflowError, "stale"):
            proxy_cron.quota_windows(result, "codex", 3000)
        with self.assertRaisesRegex(proxy_cron.WorkflowError, "unavailable"):
            proxy_cron.quota_windows(result, "other-account", 1000)

    def test_quota_catch_up_uses_precise_usage_and_includes_exhausted_windows(self):
        window = {"usedPercent": 33.25, "windowDurationMins": 1, "resetsAt": 2060}
        result = {"rateLimits": {"primary": window}}
        quota = proxy_cron.quota_windows(result, "codex", 2010)
        self.assertEqual(2020, quota["catches_up_at"])
        self.assertFalse(proxy_cron.quota_windows(result, "codex", 2019.949)["admitted"])
        self.assertTrue(proxy_cron.quota_windows(result, "codex", 2019.95)["admitted"])
        window["usedPercent"] = 100
        window["resetsAt"] = 2060.75
        quota = proxy_cron.quota_windows(result, "codex", 2010, "exhaustion")
        self.assertEqual(2061, quota["catches_up_at"])
        self.assertEqual(2061, quota["windows"][0]["resets_at"])
        self.assertFalse(quota["admitted"])

    def test_quota_output_pairs_integer_unix_seconds_with_readable_utc_times(self):
        result = {"rateLimits": {"primary": {"usedPercent": 8, "windowDurationMins": 10080, "resetsAt": 1796888773}}}
        quota = proxy_cron.quota_windows(result, "codex", 1796322500)
        window = quota["windows"][0]
        for data in (quota, window):
            self.assertIs(int, type(data["catches_up_at"]))
            self.assertEqual(1796332357, data["catches_up_at"])
            self.assertEqual("2026-12-03T21:12:37Z", data["catches_up_at_utc"])
        self.assertIs(int, type(window["resets_at"]))
        self.assertEqual(1796888773, window["resets_at"])
        self.assertEqual("2026-12-10T07:46:13Z", window["resets_at_utc"])

    def test_quota_diagnostic_only_requests_account_rate_limits(self):
        client = Mock(spec=["request"])
        client.request.return_value = {"rateLimits": {"primary": {
            "usedPercent": 50, "windowDurationMins": 60, "resetsAt": 4000,
        }}}
        with patch.object(proxy_cron, "installation_root", return_value=Path("/test/workspace")), \
                patch.object(proxy_cron, "codex_env", return_value={}), \
                patch.object(proxy_cron, "app_server", return_value=nullcontext((client, None))), \
                patch.object(proxy_cron, "quota_settings", return_value=("codex", "paced")), \
                patch.object(proxy_cron.time, "time", return_value=1500), \
                patch.object(sys, "argv", ["proxy_cron.py", "--quota"]), redirect_stdout(StringIO()) as output:
            self.assertEqual(0, proxy_cron.main())
        quota = json.loads(output.getvalue())
        client.request.assert_called_once_with("account/rateLimits/read", {}, timeout=20)
        self.assertEqual(2200, quota["catches_up_at"])
        self.assertFalse(quota["admitted"])

    def test_quota_text_reports_usage_and_timestamps_without_running_jobs(self):
        result = {"rateLimits": {
            "primary": {"usedPercent": 40, "windowDurationMins": 60, "resetsAt": 2800},
            "secondary": {"usedPercent": 60, "windowDurationMins": 120, "resetsAt": 4600},
        }}
        quota = proxy_cron.quota_windows(result, "codex", 1000)
        with patch.object(proxy_cron, "read_quota", return_value=quota) as probe, \
                patch.object(proxy_cron, "run_due") as run_due, \
                patch.object(sys, "argv", ["proxy_cron.py", "--quota-text"]), redirect_stdout(StringIO()) as output:
            self.assertEqual(0, proxy_cron.main())
        probe.assert_called_once_with()
        run_due.assert_not_called()
        report = output.getvalue()
        self.assertIn("Codex quota policy would pause a run", report)
        self.assertIn("Latest catch-up time  1970-01-01 00:28:40 UTC", report)
        self.assertIn("Primary window\n  40% used, 60% remaining, 50% elapsed", report)
        self.assertIn("Secondary window\n  60% used, 40% remaining, 50% elapsed", report)
        self.assertIn("Resets at      1970-01-01 01:16:40 UTC", report)
        self.assertIn("Catches up at  1970-01-01 00:10:40 UTC", report)

    def test_partial_overrides_append_replace_remove_and_add_arbitrary_jobs(self):
        (self.project / "extra.md").write_text("Project-specific instruction.\n")
        (self.project / "cron.yaml").write_text('''modes:
  card-authoring: [hermes_kanban_role]
  review-notes: [hermes_project_memory, toolset:session_search]
  coordinate: [toolset:terminal]
  plan: null
jobs:
  strategic: null
  tactical:
    elements:
      cards:
        mode: card-authoring
        append_prompts: [extra.md]
  operational:
    schedule: "*/20 * * * *"
    elements:
      keep-flowing:
        prompts: [extra.md]
  housekeeping:
    schedule: "0 4 * * *"
    elements:
      review:
        profile: reviewer
        mode: review-notes
        prompts: [extra.md]
''')
        jobs = proxy_cron.effective_jobs(self.system, self.project)
        self.assertEqual({"tactical", "operational", "housekeeping"}, set(jobs))
        cards = jobs["tactical"]["elements"]["cards"]
        self.assertEqual("coordinator", cards["profile"])
        self.assertEqual("kanban", cards["toolsets"])
        base_prompt = (self.system / "cron-prompts/cards.md").read_text(encoding="utf-8").strip()
        source = (self.system / "cron-prompts/issue-sources/github.md").read_text(encoding="utf-8").strip()
        self.assertEqual(f"{base_prompt}\n\n{source}\n\nProject-specific instruction.", cards["prompt"])
        flow = jobs["operational"]["elements"]["keep-flowing"]
        self.assertEqual("Project-specific instruction.", flow["prompt"])
        self.assertEqual("terminal", flow["toolsets"])
        self.assertFalse(flow["check_quota"])
        self.assertEqual("*/20 * * * *", jobs["operational"]["schedule"])
        self.assertEqual("hermes_kanban_memory,session_search", jobs["housekeeping"]["elements"]["review"]["toolsets"])

    def test_issue_source_override_keeps_the_core_intake_context(self):
        def cards():
            return proxy_cron.effective_jobs(self.system, self.project)["tactical"]["elements"]["cards"]

        core = self.system / "cron-prompts/cards.md"
        github = self.system / "cron-prompts/issue-sources/github.md"
        core_text = core.read_text(encoding="utf-8").strip()
        self.assertEqual([core, github], cards()["prompts"])
        self.assertTrue(cards()["prompt"].startswith(core_text + "\n\n"))
        self.assertIn("repositories with `gh`", cards()["prompt"])
        self.assertIn("HTTPS Git", cards()["prompt"])
        self.assertIn("GitHub App identity", cards()["prompt"])
        self.assertIn("Verify discussion updates with `gh` readback", cards()["prompt"])

        config = self.project / "cron.yaml"
        source = self.project / "fixture-source.md"
        source_text = "Read the synthetic issue records from issues.json."
        source.write_text(source_text + "\n", encoding="utf-8")
        element = "jobs:\n  tactical:\n    elements:\n      cards:\n"
        config.write_text(element + "        integration_prompts: [fixture-source.md]\n", encoding="utf-8")
        self.assertEqual([core, source], cards()["prompts"])
        self.assertEqual(f"{core_text}\n\n{source_text}", cards()["prompt"])
        self.assertNotRegex(cards()["prompt"], r"(?i)\b(?:github|gh)\b")

        config.write_text(element + "        prompts: [fixture-source.md]\n", encoding="utf-8")
        self.assertEqual([source], cards()["prompts"])
        self.assertEqual(source_text, cards()["prompt"])

    def test_error_log_intake_leaves_diagnosis_and_pr_decision_to_the_worker(self):
        # #201 arrived as an installer error log. The routing note added a clean-input/resume gate.
        intake = proxy_cron.effective_jobs(self.system, None)["tactical"]["elements"]["cards"]["prompt"]
        self.assertIn("Route an actionable error log as filed.", intake)
        self.assertIn("Link to the original report and any explicit decisions by the task author or operator.", intake)
        self.assertIn("Carry forward only their recorded requirements, acceptance criteria, stopping conditions, "
                      "and deliverables.", intake)
        self.assertIn("Leave diagnosis, test scope, and whether the findings call for a PR to the assigned worker", intake)

    def test_reassigned_planner_receives_merge_acknowledgement_instructions(self):
        (self.project / "cron.yaml").write_text("""jobs:
  strategic:
    elements:
      plan:
        profile: project-planner
""")
        plan = proxy_cron.effective_jobs(self.system, self.project)["strategic"]["elements"]["plan"]
        self.assertEqual("project-planner", plan["profile"])
        self.assertIn("In one memory update, mark it integrated", plan["prompt"])
        self.assertIn("Keep the receipt’s stable name and PR and revision references",
                      plan["prompt"])

    def test_tick_deduplicates_and_runs_later_elements_after_failure(self):
        jobs = proxy_cron.effective_jobs(self.system, self.project)
        for job, element in (("strategic", "plan"), ("tactical", "cards")):
            self.assertTrue({"kanban", "terminal", "file"}.issubset(
                jobs[job]["elements"][element]["toolsets"].split(",")))
        for name, element in jobs["strategic"]["elements"].items():
            if name.endswith("-memory"):
                self.assertIn("hermes-kanban-role:project-memory", element["prompt"])
        self.assertIn("Keep pending merge receipts for planning",
                      jobs["strategic"]["elements"]["architect-memory"]["prompt"])
        self.assertIn("read the PR and recorded merge revision",
                      jobs["strategic"]["elements"]["plan"]["prompt"])
        first = datetime(2026, 12, 4, 3, 5, tzinfo=timezone.utc).timestamp()
        launches = []

        def run(element):
            launches.append((element["profile"], element["mode"]))
            if element["profile"] == "coordinator" and element["mode"] == "memory":
                raise proxy_cron.WorkflowError("model unavailable")
            return "done"

        with redirect_stdout(StringIO()) as output:
            self.assertEqual(1, proxy_cron.run_due(jobs, self.state, first, timezone.utc, run))
            self.assertEqual(0, proxy_cron.run_due(jobs, self.state, first + 1, timezone.utc, run))
            self.assertEqual(0, proxy_cron.run_due(jobs, self.state, first + 600, timezone.utc, run))
            tactical = datetime(2026, 12, 4, 6, 5, tzinfo=timezone.utc).timestamp()
            self.assertEqual(0, proxy_cron.run_due(jobs, self.state, tactical, timezone.utc, run))
            self.assertEqual(0, proxy_cron.run_due(jobs, self.state, tactical + 1, timezone.utc, run))
        self.assertEqual([("architect", "plan"), ("architect", "memory"), ("coordinator", "memory"),
                          ("developer", "review-memory"), ("reviewer", "review-memory"), ("coordinator", "coordinate"),
                          ("coordinator", "cards"), ("coordinator", "coordinate")], launches)
        self.assertIn("model unavailable", output.getvalue())

    def test_new_profile_and_existing_profile_use_same_board_mode(self):
        (self.project / "plan.md").write_text("Review the project plan.")
        (self.project / "cron.yaml").write_text("""jobs:
  strategic:
    elements:
      plan:
        prompts: [plan.md]
      extra-plan:
        profile: 5_ops-audit
        mode: plan
        prompts: [plan.md]
""")
        jobs = proxy_cron.effective_jobs(self.system, self.project)
        elements = jobs["strategic"]["elements"]
        plan, extra = elements["plan"], elements["extra-plan"]
        with patch.object(proxy_cron, "scheduled_run", return_value={"summary": "Planned work"}) as run:
            self.assertEqual("Planned work", proxy_cron.run_element(plan, None, {}))
            self.assertEqual("Planned work", proxy_cron.run_element(extra, None, {}))
        self.assertEqual([
            call("architect", "Review the project plan.", toolsets=plan["toolsets"], scheduled=True),
            call("5_ops-audit", "Review the project plan.", toolsets=plan["toolsets"], scheduled=True),
        ], run.call_args_list)

    def test_overlapping_coordinator_pass_skips_and_preserves_active_directory(self):
        jobs = {"operational": proxy_cron.effective_jobs(self.system, self.project)["operational"]}
        first = datetime(2026, 12, 4, 15, 20, tzinfo=timezone.utc).timestamp()
        home = self.project.parent / "home"
        started, finish = Event(), Event()
        work = []

        def launch(argv, *, cwd, env, timeout):
            marker = cwd / "active"
            marker.write_text("Coordinator work")
            work.append(marker)
            started.set()
            self.assertTrue(finish.wait(5), "the overlapping pass did not finish")
            self.assertEqual("Coordinator work", marker.read_text())
            return '{"type":"result","exit_code":0,"text":"Reconciled the board"}'

        def run_pass(now):
            return proxy_cron.run_due(jobs, self.state, now, timezone.utc,
                                      lambda element: proxy_cron.run_element(element, home, {}))

        with patch.object(roles, "hermes_home", return_value=home), \
                patch.object(roles, "policy", return_value={"board": "test", "repositories": []}), \
                patch.object(roles, "workprompt_repository", return_value=self.project), \
                patch.object(roles, "command", side_effect=launch) as chat, \
                redirect_stdout(StringIO()) as output, ThreadPoolExecutor(max_workers=1) as pool:
            active = pool.submit(run_pass, first)
            try:
                self.assertTrue(started.wait(5), "the first pass did not start")
                self.assertEqual(0, run_pass(first + 600))
                self.assertIn("operational/keep-flowing (coordinator)\n"
                              "Skipped because a coordinator run is already active.", output.getvalue())
                chat.assert_called_once()
                self.assertTrue(work[0].is_file())
            finally:
                finish.set()
            self.assertEqual(0, active.result(timeout=5))

        self.assertIn("Reconciled the board", output.getvalue())
        self.assertNotIn("failed:", output.getvalue())
        self.assertFalse(work[0].parent.exists())
        self.assertEqual({"operational": first + 600}, proxy_cron.load(self.state))

    def test_coordinator_error_still_fails_proxy_and_cleans_up_directory(self):
        jobs = {"operational": proxy_cron.effective_jobs(self.system, self.project)["operational"]}
        now = datetime(2026, 12, 4, 15, 20, tzinfo=timezone.utc).timestamp()
        home = self.project.parent / "home"
        with patch.object(roles, "hermes_home", return_value=home), \
                patch.object(roles, "policy", return_value={"board": "test", "repositories": []}), \
                patch.object(roles, "workprompt_repository", return_value=self.project), \
                patch.object(roles, "command", side_effect=proxy_cron.WorkflowError("Model unavailable")) as chat, \
                redirect_stdout(StringIO()) as output:
            result = proxy_cron.run_due(jobs, self.state, now, timezone.utc,
                                       lambda element: proxy_cron.run_element(element, home, {}))

        self.assertEqual(1, result)
        self.assertIn("operational/keep-flowing (coordinator) failed: Model unavailable", output.getvalue())
        chat.assert_called_once()
        self.assertFalse(chat.call_args.kwargs["cwd"].exists())

    def test_missing_profile_does_not_prevent_later_profile_from_running(self):
        (self.project / "notes.md").write_text("Review project notes.")
        (self.project / "cron.yaml").write_text("""jobs:
  strategic: {}
  tactical: {}
  operational: {}
  housekeeping:
    schedule: "*/5 * * * *"
    elements:
      unavailable:
        profile: missing-profile
        mode: memory
        prompts: [notes.md]
      available:
        profile: 5_ops-audit
        mode: memory
        prompts: [notes.md]
""")
        jobs = proxy_cron.effective_jobs(self.system, self.project)
        first = datetime(2026, 12, 4, 3, 5, tzinfo=timezone.utc).timestamp()
        completed = json.dumps({"type": "result", "exit_code": 0, "text": "Reviewed notes"})
        home = self.project.parent / "home"
        with patch("roles.command", side_effect=[
                proxy_cron.WorkflowError("hermes: Error: No profile named 'missing-profile'"), completed,
        ]) as chat, redirect_stdout(StringIO()) as output:
            result = proxy_cron.run_due(jobs, self.state, first, timezone.utc,
                                       lambda element: proxy_cron.run_element(element, home, {}))
        self.assertEqual(1, result)
        self.assertEqual([
            ["hermes", "-p", "missing-profile", "chat"], ["hermes", "-p", "5_ops-audit", "chat"],
        ], [invocation.args[0][:4] for invocation in chat.call_args_list])
        self.assertIn("housekeeping/unavailable (missing-profile) failed:", output.getvalue())
        self.assertIn("housekeeping/available (5_ops-audit)\nReviewed notes", output.getvalue())

    def test_cron_rejects_malformed_profile_names(self):
        config = self.project / "cron.yaml"
        for name in (None, 42, [], {}, "../reviewer", "-profile", "Uppercase", "x" * 65, "name\n"):
            with self.subTest(name=name):
                config.write_text(json.dumps({"jobs": {"strategic": {"elements": {"plan": {"profile": name}}}}}))
                with self.assertRaisesRegex(ValueError, r"strategic\.plan\.profile:"):
                    proxy_cron.effective_jobs(self.system, self.project)

    def test_explicit_empty_mappings_clear_inherited_entries(self):
        config = self.project / "cron.yaml"
        config.write_text('''jobs:
  strategic:
    elements: {}
  tactical: {}
  operational:
    elements:
      keep-flowing: {}
''')
        jobs = proxy_cron.effective_jobs(self.system, self.project)
        self.assertEqual({"strategic", "operational"}, set(jobs))
        self.assertTrue(all(not job["elements"] for job in jobs.values()))
        with patch.object(proxy_cron, "run_element") as run:
            self.assertEqual(0, proxy_cron.run_due(jobs, self.state, 1796353500, timezone.utc, run))
        run.assert_not_called()
        self.assertFalse(self.state.exists())
        config.write_text("jobs: {}\n")
        self.assertEqual({}, proxy_cron.effective_jobs(self.system, self.project))

    def test_cron_checks_quota_before_launching_board_and_memory_profiles(self):
        config = self.project / "cron.yaml"
        config.write_text('''modes:
  roadmap: [hermes_kanban_plan]
  plan: [hermes_project_memory]
jobs:
  strategic:
    elements:
      plan:
        mode: roadmap
      coordinator-memory:
        mode: plan
        check_quota: true
  operational:
    elements:
      keep-flowing:
        check_quota: true
''')
        jobs = proxy_cron.effective_jobs(self.system, self.project)
        elements = jobs["strategic"]["elements"]
        plan = elements["plan"]
        notes = elements["coordinator-memory"]
        flow = jobs["operational"]["elements"]["keep-flowing"]
        with patch.object(proxy_cron, "scheduled_run",
                          return_value={"status": "reconciled", "summary": "Planned work"}) as run, \
                patch.object(proxy_cron, "private_role_directory", return_value=TemporaryDirectory()), \
                patch.object(proxy_cron, "fresh_role_chat", return_value="Reviewed notes") as chat, \
                patch.object(proxy_cron, "read_quota", side_effect=[
                    {"admitted": False}, {"admitted": True}, {"admitted": False}, {"admitted": True},
                    proxy_cron.WorkflowError("Quota unavailable"),
                ]) as quota:
            self.assertEqual("Planned work", proxy_cron.run_element(plan, None, {}))
            quota.assert_not_called()
            self.assertIn("paused", proxy_cron.run_element(notes, self.project.parent / "home", {}))
            chat.assert_not_called()
            self.assertEqual("Reviewed notes", proxy_cron.run_element(notes, self.project.parent / "home", {}))
            self.assertIn("paused", proxy_cron.run_element(flow, None, {}))
            self.assertEqual("Planned work", proxy_cron.run_element(flow, None, {}))
            with self.assertRaisesRegex(proxy_cron.WorkflowError, "Quota unavailable"):
                proxy_cron.run_element(flow, None, {})
        self.assertEqual([
            call("architect", plan["prompt"], toolsets="kanban", scheduled=True),
            call("coordinator", flow["prompt"], toolsets=flow["toolsets"], scheduled=True),
        ], run.call_args_list)
        self.assertEqual(5, quota.call_count)
        chat.assert_called_once()
        self.assertEqual("coordinator", chat.call_args.args[0])
        self.assertEqual("hermes_kanban_memory", chat.call_args.kwargs["toolsets"])

    def test_quota_defaults_and_explicit_element_overrides(self):
        config = self.project / "cron.yaml"
        jobs = proxy_cron.effective_jobs(self.system, self.project)
        self.assertTrue(all(not item["check_quota"] for job in jobs.values() for item in job["elements"].values()))

        config.write_text("""check_quota: true
jobs:
  strategic:
    elements:
      architect-memory:
        check_quota: false
""")
        jobs = proxy_cron.effective_jobs(self.system, self.project)
        self.assertTrue(jobs["operational"]["elements"]["keep-flowing"]["check_quota"])
        self.assertTrue(jobs["strategic"]["elements"]["plan"]["check_quota"])
        self.assertFalse(jobs["strategic"]["elements"]["architect-memory"]["check_quota"])

        config.write_text('check_quota: "true"\n')
        with self.assertRaisesRegex(ValueError, r"cron\.yaml\.check_quota must be true or false"):
            proxy_cron.effective_jobs(self.system, self.project)

    def test_clear_modes_and_choose_empty_tools_or_profile_defaults(self):
        config = self.project / "cron.yaml"
        config.write_text("modes: {}\n")
        with self.assertRaisesRegex(ValueError, "undefined mode: plan"):
            proxy_cron.effective_jobs(self.system, self.project)
        config.write_text('''modes: {}
jobs:
  strategic: {}
  tactical:
    enabled: false
  operational:
    elements:
      keep-flowing:
        mode: null
''')
        flow = proxy_cron.effective_jobs(self.system, self.project)["operational"]["elements"]["keep-flowing"]
        self.assertIsNone(flow["toolsets"])
        config.write_text("modes: {coordinate: []}\n")
        flow = proxy_cron.effective_jobs(self.system, self.project)["operational"]["elements"]["keep-flowing"]
        self.assertEqual("", flow["toolsets"])
        config.write_text("modes: {coordinate: [hermes_kanban_role, 'toolset:file,terminal']}\n")
        with self.assertRaisesRegex(ValueError, "unknown tool"):
            proxy_cron.effective_jobs(self.system, self.project)
