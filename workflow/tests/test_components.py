import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import github_app
import codex_runner
import kanban
import repository
import roles
import workprompts
from test_publication import DraftRemote


CARD = "t_a123"
PARENT = "t_b123"
RUN = "1"
BOARD = "test-project"


class ProjectHandoffTest(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.root = Path(area.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.git(self.project, "init", "-b", "main")
        self.home = self.project / ".hermes-local"
        self.workspace = self.home / "kanban" / "boards" / BOARD / "workspaces" / CARD
        self.workspace.mkdir(parents=True)
        self.directory = self.home / "kanban-workflow" / "cards" / BOARD / CARD
        self.run_dir = self.directory / "runs" / RUN
        self.run_id = RUN
        self.run_dir.mkdir(parents=True)
        (self.home / "kanban-workflow" / kanban.CODEX_MODEL_FILE).write_text("test-model\n")
        self.manifest = {
            "version": 1, "slug": BOARD, "board": BOARD, "name": "Fixture project",
            "repositories": [
                {"url": "example/client", "path": "repos/client", "base_branch": "main", "final_branch": "release",
                 "source_url": "upstream/client"},
                {"url": "example/server", "path": "repos/server", "base_branch": "main"},
                {"url": "example/shared", "path": "repos/shared", "base_branch": "main"},
            ],
        }
        prompts = workprompts.initialize(self.root / ".hermes-kanban-project-workflow")
        workprompts.register(self.home, prompts)
        (prompts / "board.yaml").write_text(f"board: {BOARD}\n")
        repository_settings = {
            entry["url"]: {key: value for key, value in entry.items() if key != "url"}
            for entry in self.manifest["repositories"]
        }
        (prompts / "repositories.yaml").write_text(json.dumps({"repositories": repository_settings}))

        self.revisions = {}
        self.remotes = {}
        env = {
            "HERMES_HOME": str(self.home), "HERMES_KANBAN_HOME": str(self.home),
            "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }
        for index, name in enumerate(("client", "server", "shared", "upstream")):
            remote = self.root / name
            remote.mkdir()
            self.git(remote, "init", "-b", "main")
            self.git(remote, "commit", "--allow-empty", "-m", name)
            self.revisions[name] = self.git(remote, "rev-parse", "HEAD")
            self.remotes[name] = remote
            repo = "upstream/client" if name == "upstream" else f"example/{name}"
            env[f"GIT_CONFIG_KEY_{index}"] = f"url.{remote}.insteadOf"
            env[f"GIT_CONFIG_VALUE_{index}"] = f"https://github.com/{repo}"
        env["GIT_CONFIG_COUNT"] = "4"
        with_env = patch.dict(os.environ, env)
        self.addCleanup(with_env.stop)
        with_env.start()
        for key in ("HERMES_KANBAN_TASK", "HERMES_DELEGATED_CHILD_CONTEXT"):
            os.environ.pop(key, None)

        self.database = self.home / "kanban" / "board.db"
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.executescript(f"""
                CREATE TABLE tasks (id TEXT PRIMARY KEY, body TEXT, status TEXT, assignee TEXT, current_run_id INTEGER);
                CREATE TABLE task_events (task_id TEXT, kind TEXT, payload TEXT, created_at INTEGER, run_id INTEGER);
                CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, status TEXT, profile TEXT);
                INSERT INTO tasks VALUES ('{CARD}', 'Task text', 'running', 'developer', {RUN});
                INSERT INTO task_runs VALUES ({RUN}, '{CARD}', 'running', 'developer');
            """)
        sandbox = patch.object(codex_runner, "worker_sandbox_policy", return_value=None)
        sandbox.start()
        self.addCleanup(sandbox.stop)
        self.published = {}
        self.worker_runs = []
        self.predecessors = {}
        self.parent_cards = {}
        self.parents = []
        app = patch.object(kanban, "command", side_effect=self.hermes)
        self.addCleanup(app.stop)
        app.start()
        gh = patch.object(repository, "command", side_effect=self.github)
        self.addCleanup(gh.stop)
        gh.start()
        self.git_command = subprocess.run
        for sig in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))

    def git(self, cwd, *args):
        return subprocess.check_output(["git", "-C", str(cwd), "-c", "user.name=Test",
                                        "-c", "user.email=test@example.invalid", *args], text=True,
                                       stderr=subprocess.DEVNULL).strip()

    def card(self):
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            body, status = db.execute("SELECT body, status FROM tasks WHERE id = ?", (CARD,)).fetchone()
        return dict(id=CARD, title="Two component changes", body=body, status=status,
                    assignee="developer", current_run_id=int(self.run_id), workspace_kind="scratch",
                    workspace_path=str(self.workspace))

    def hermes(self, args, **kwargs):
        self.assertEqual(args[:4], ["hermes", "kanban", "--board", BOARD])
        if args[4] == "boards":
            return json.dumps([{"slug": BOARD, "db_path": str(self.database)}])
        self.assertEqual(args[4:7], ["show", "--json", "--"])
        if args[7] != CARD:
            return json.dumps(self.parent_cards[args[7]])
        task = self.card()
        runs = list(self.worker_runs)
        run_id = int(self.run_id)
        if task["status"] == "running" and all(run["id"] != run_id for run in runs):
            runs.append({"id": run_id, "profile": task["assignee"], "status": "running"})
        return json.dumps({"task": task, "runs": runs, "comments": [], "events": [], "parents": self.parents})

    def github(self, args, **kwargs):
        if args[:3] == ["gh", "pr", "list"]:
            match = self.published.get(args[4])
            return json.dumps([match] if match else [])
        if args[:3] == ["gh", "pr", "view"]:
            if args[3] in self.predecessors:
                return json.dumps(self.predecessors[args[3]])
            return json.dumps(self.published[args[5]])
        result = self.git_command(args, input=None, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, **kwargs)
        if result.returncode:
            raise repository.WorkflowError(result.stderr)
        return result.stdout.strip()

    def invoke(self, subcommand, with_run=True, *, request_args=()):
        output = io.StringIO()
        launcher = codex_runner if subcommand == "run" else kanban
        args = [launcher.__file__, subcommand, CARD, *([self.run_id] if with_run else []), "--board", BOARD, *request_args]
        with patch.object(sys, "argv", args), contextlib.redirect_stdout(output):
            code = launcher.main()
        return code, json.loads(output.getvalue())

    def run_candidate(self, *, write_names=("client", "server"), pins=(), dirty_pin=False,
                      overrides=None, merge_final=False, merge_current_base=False, reported_urls=None,
                      merged_components=(), publish=False, legacy=False, excerpt="Exercise every component",
                      terminal=False, resume_error=None, reuse_plan=False):
        previous = kanban.saved_thread(self.directory)
        if reuse_plan:
            intake = kanban.load(self.directory / "runs" / str(previous["run_id"]) / "intake.json")
            intake = {**intake, "instruction": excerpt}
        else:
            specs = [{"repository": f"example/{name}", "mode": "pr", **(overrides or {}).get(name, {})}
                     for name in write_names]
            specs += [{"repository": f"example/{name}", "mode": "read_only"} for name in pins]
            intake = {"instruction": excerpt, "components": specs}
        kanban.save(self.run_dir / "intake.json", intake)
        client = MagicMock()
        client.completed = {"turn": {"status": "completed"}}
        client.messages = {}
        client.tools = {}
        restarting = kanban.pending_session_restart(self.directory, previous)

        def finish_test(cwd, model, instruction):
            self.assertEqual(cwd, self.workspace)
            if excerpt.strip():
                self.assertTrue(instruction.endswith(excerpt))
            if previous and not restarting:
                self.assertTrue(instruction.startswith("Continue the task from this conversation."))
            if write_names and (not previous or restarting):
                self.assertIn("open or update the draft PRs", instruction)
                self.assertEqual({}, client.tools)
            for name in write_names:
                checkout = self.workspace / "repos" / name
                if name in merged_components:
                    self.assertIn(f"example/{name}: repos/{name}, preserve the merged PR's exact tested head", instruction)
                    continue
                if merge_final:
                    self.git(checkout, "merge", "--no-ff", "refs/remotes/origin/release", "-m", "Integrate final")
                if merge_current_base:
                    self.git(checkout, "merge", "--no-ff", "refs/remotes/origin/main", "-m", "Integrate current base")
                self.git(checkout, "commit", "--allow-empty", "-m", f"Tested {name}")
            if dirty_pin:
                (self.workspace / "repos" / pins[0] / "changed").touch()
            (self.workspace / "tests.log").write_text("test evidence")
            urls = dict(reported_urls or {})
            if publish:
                for name in write_names:
                    checkout = self.workspace / "repos" / name
                    head = self.git(checkout, "rev-parse", "HEAD")
                    urls[name] = self.codex_publish(checkout, f"example/{name}", head)
            client.messages["turn"] = json.dumps(dict(
                status="ready", summary="Changes ready", verification="Tests run",
                pr_url=None, verification_checkout=None, artifacts=["tests.log"],
                pull_requests=[dict(component=f"example/{name}", pr_url=urls.get(name), verification_checkout=None)
                               for name in write_names],
            ))
            return "turn"

        client.start_turn.side_effect = finish_test
        client.open_thread.return_value = "replacement" if restarting else "thread"
        client.resume_thread.return_value = previous["thread_id"] if previous else "thread"
        client.resume_thread.side_effect = resume_error
        worker = {"HERMES_KANBAN_TASK": CARD, "HERMES_KANBAN_RUN_ID": self.run_id,
                  "HERMES_KANBAN_BOARD": BOARD, "HERMES_KANBAN_DB": str(self.database)}
        if terminal:
            worker.pop("HERMES_KANBAN_TASK")
            worker.pop("HERMES_KANBAN_RUN_ID")
            worker["HERMES_DELEGATED_CHILD_CONTEXT"] = str(self.home)
        with patch.dict(os.environ, worker), \
                patch.object(github_app, "load_config", return_value={"slug": "example-app"}), \
                patch.object(github_app, "developer_tokens", side_effect=lambda config, repos: dict.fromkeys(repos, "fixture")), \
                patch.object(codex_runner, "app_server", return_value=contextlib.nullcontext((client, None))), \
                patch.object(codex_runner, "wait_for_handoff", return_value=False):
            code, result = self.invoke("run")
        self.assertEqual(code, 0)
        if client.start_turn.called:
            if previous and not restarting:
                client.open_thread.assert_not_called()
                client.resume_thread.assert_called_once_with(previous["thread_id"], self.workspace, "test-model",
                                                             permissions=None)
            else:
                client.open_thread.assert_called_once()
                client.resume_thread.assert_not_called()
        self.last_instruction = client.start_turn.call_args.args[2] if client.start_turn.called else None
        if legacy:
            self.assertEqual("blocked", result["status"])
            self.assertRegex(result["reason"], "No unique open PR found|different base or head branch")
            result.update(status="awaiting_publication", summary="Saved candidate", verification="Tests run")
            result.pop("reason")
            kanban.save(self.run_dir / "result.json", result)
        return result

    def publish(self, candidate, name, number, *, base="main"):
        repo = f"example/{name}"
        entry = next(item for item in candidate["metadata"]["components"] if item["target"] == repo)
        self.published[repo] = dict(url=f"https://github.com/{repo}/pull/{number}", state="OPEN",
                                    headRefName=f"kanban/{CARD}", baseRefName=base, isDraft=True,
                                    headRefOid=entry["head_sha"], headRepository={"nameWithOwner": repo},
                                    mergeable="MERGEABLE", statusCheckRollup=[])

    def stack(self, repository="client", *, linked=True):
        remote = self.remotes[repository]
        branch = f"kanban/{PARENT}"
        self.git(remote, "switch", "-c", branch)
        self.git(remote, "commit", "--allow-empty", "-m", "Tested predecessor")
        sha = self.git(remote, "rev-parse", "HEAD")
        self.git(remote, "switch", "main")
        repo = f"example/{repository}"
        url = f"https://github.com/{repo}/pull/7"
        self.predecessors[url] = dict(url=url, state="OPEN", headRefName=branch, headRefOid=sha,
                                      headRepository={"nameWithOwner": repo}, baseRefName="release")
        self.parent_cards[PARENT] = {
            "task": {"id": PARENT, "status": "done", "body": f"## References\n\n- <{url}>\n"},
            "events": [{"kind": "completed", "run_id": 12}],
            "runs": [
                {"id": 11, "profile": "developer", "outcome": "review_requested",
                 "metadata": {"pr_url": url, "head_sha": sha}},
                {"id": 12, "profile": "reviewer", "outcome": "completed", "metadata": {"approved_prs": {url: sha}}},
            ],
        }
        self.parents = [PARENT] if linked else []
        return self.predecessors[url]

    def next_run(self):
        self.run_id = str(int(self.run_id) + 1)
        self.run_dir = self.directory / "runs" / self.run_id
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE tasks SET current_run_id = ?", (int(self.run_id),))
            db.execute("UPDATE task_runs SET status = 'blocked' WHERE task_id = ?", (CARD,))
            db.execute("INSERT INTO task_runs VALUES (?, ?, 'running', 'developer')", (int(self.run_id), CARD))

    def run_stack(self, *, legacy=False):
        return self.run_candidate(write_names=("client",), pins=(),
                                  overrides={"client": {"stack_parent": PARENT}}, legacy=legacy)

    def retargeted_intake(self, *, valid_merge):
        predecessor = self.stack()
        candidate = self.run_stack(legacy=True)
        self.assertEqual(candidate["status"], "awaiting_publication")
        self.publish(candidate, "client", 11, base=f"kanban/{PARENT}")
        self.assertEqual(self.invoke("handoff")[1]["status"], "ready")
        remote = self.remotes["client"]
        self.git(remote, "switch", "-c", "release")
        self.git(remote, "merge", "--no-ff", f"kanban/{PARENT}", "-m", "Merged predecessor")
        merge = self.git(remote, "rev-parse", "HEAD")
        predecessor.update(state="MERGED", mergeCommit={"oid": merge if valid_merge else "f" * 40})
        self.parent_cards[PARENT]["task"]["status"] = "archived"
        published = self.published["example/client"]
        published["baseRefName"] = "release"
        checkout = self.workspace / "repos/client"
        self.git(remote, "fetch", str(checkout), f"HEAD:refs/heads/kanban/{CARD}")
        self.next_run()
        return candidate, checkout, {"client": {"pr": published["url"], "branch": None}}

    def test_multiple_candidates_publish_independently_and_all_links_are_written_once(self):
        candidate = self.run_candidate(legacy=True)
        self.assertEqual(candidate["status"], "awaiting_publication")
        self.assertEqual(candidate["metadata"]["title"], "Two component changes")
        by_name = {item["name"]: item for item in candidate["metadata"]["components"]}
        self.assertEqual(by_name["example/client"]["base_sha"], self.revisions["client"])
        self.assertNotEqual(by_name["example/client"]["base_sha"], self.revisions["upstream"])
        self.assertEqual({"example/client", "example/server"}, set(by_name))
        self.assertFalse((self.workspace / "repos/shared").exists())
        self.assertEqual(candidate["artifacts"], [str(self.workspace / "tests.log")])
        self.assertNotIn("References", self.card()["body"])
        self.publish(candidate, "client", 11)
        _, incomplete = self.invoke("handoff")
        self.assertEqual(incomplete["status"], "awaiting_publication")
        self.assertIn("example/server", incomplete["publication_problem"])
        self.assertNotIn("References", self.card()["body"])
        self.publish(candidate, "server", 12)
        _, ready = self.invoke("handoff")
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["references_writeback"]["status"], "verified")
        self.assertEqual(len(ready["metadata"]["pull_requests"]), 2)
        self.assertNotIn("pr_url", ready["metadata"])
        self.assertEqual(ready["artifacts"], candidate["artifacts"])
        body = self.card()["body"]
        self.assertIn("<https://github.com/example/client/pull/11>", body)
        self.assertIn("<https://github.com/example/server/pull/12>", body)
        _, retried = self.invoke("handoff")
        self.assertEqual(retried, ready)
        self.assertEqual(self.card()["body"], body)
        _, inspected = self.invoke("inspect", with_run=False)
        self.assertEqual(inspected["pull_requests"], ready["metadata"]["pull_requests"])

    def test_reported_links_publish_without_a_prepared_component_plan(self):
        task_file = self.run_dir / "task.md"
        task_file.write_text("Make and publish the client and server changes.", encoding="utf-8")
        urls = []
        for number, name in enumerate(("client", "server"), 1):
            repo = f"example/{name}"
            url = f"https://github.com/{repo}/pull/{number}"
            urls.append(url)
            self.published[repo] = {
                "url": url, "state": "OPEN", "headRefName": f"kanban/{CARD}", "baseRefName": "main",
                "headRefOid": self.revisions[name], "headRepository": {"nameWithOwner": repo},
                "mergeable": "MERGEABLE", "statusCheckRollup": [],
            }
        client = MagicMock()
        client.completed = {"turn": {"status": "completed"}}
        client.open_thread.return_value = "thread"
        client.start_turn.return_value = "turn"
        client.messages = {"turn": json.dumps({"status": "ready", "summary": "Ready",
                                                "verification": "Tests passed", "pull_requests": urls,
                                                "artifacts": []})}
        config = {"slug": "fixture-app", "repositories": ["example/client", "example/server"]}
        with patch.object(github_app, "read_project_config", return_value=config), \
                patch.object(github_app, "load_config", return_value=config), \
                patch.object(github_app, "developer_tokens",
                             return_value={"example/client": "fixture", "example/server": "fixture"}) as tokens, \
                patch.object(codex_runner, "app_server", return_value=contextlib.nullcontext((client, None))), \
                patch.object(codex_runner, "wait_for_handoff", return_value=False):
            code, result = self.invoke("run", request_args=["--instruction-file", str(task_file)])
        self.assertEqual((0, "ready"), (code, result["status"]))
        tokens.assert_called_once_with(config, ["example/client", "example/server"])
        links = [{"pr_url": url} for url in urls]
        self.assertEqual(links, result["metadata"]["pull_requests"])
        self.assertFalse((self.workspace / "repos").exists())

        self.published["example/server"]["headRefOid"] = "b" * 40
        self.published["example/server"]["baseRefName"] = "release"
        self.assertEqual(links, self.invoke("inspect", with_run=False)[1]["pull_requests"])

    def test_reported_stack_verifies_predecessor_and_merged_base(self):
        repo = "example/client"
        url = f"https://github.com/{repo}/pull/42"
        sha = self.revisions["client"]
        pr = {"url": url, "state": "OPEN", "headRefName": f"kanban/{CARD}", "baseRefName": f"kanban/{PARENT}",
              "headRefOid": sha, "headRepository": {"nameWithOwner": repo}, "mergeable": "MERGEABLE"}
        predecessor = {"card": PARENT, "pr_url": f"https://github.com/{repo}/pull/41",
                       "head_sha": "a" * 40, "branch": f"kanban/{PARENT}"}
        work = {"reported_prs": [], "project_pr_bases": {repo: ["main", "release"]}}
        args = SimpleNamespace(card=CARD, board=BOARD)
        with patch.object(kanban, "read_pr", return_value=pr), \
                patch.object(kanban, "verified_stack_base", return_value=predecessor) as stack, \
                patch.object(kanban, "command", return_value="ahead") as compare:
            (staged,) = kanban.reported_pr_links(args, work, [url])
            self.assertEqual(predecessor, staged["stack_base"])
            self.assertIn(f"{predecessor['head_sha']}...{sha}", compare.call_args.args[0][2])
            stack.assert_called_once_with(args, PARENT, repo)

            pr["baseRefName"] = "release"
            merged = {**predecessor, "merge_sha": "b" * 40}
            stack.return_value = merged
            work["reported_prs"] = [staged]
            (retargeted,) = kanban.reported_pr_links(args, work, [url])
            self.assertTrue(retargeted["stack_retargeted"])
            self.assertEqual(merged, retargeted["stack_base"])
            stack.assert_called_with(args, PARENT, repo, merged=True)
            self.assertIn(f"{merged['merge_sha']}...{sha}", compare.call_args.args[0][2])

            compare.return_value = "diverged"
            with self.assertRaisesRegex(kanban.WorkflowError, "does not include the verified predecessor"):
                kanban.reported_pr_links(args, work, [url])

    def test_single_candidate_in_an_unrelated_workspace_keeps_legacy_metadata(self):
        candidate = self.run_candidate(write_names=("client",), pins=(), legacy=True)
        self.assertEqual(candidate["status"], "awaiting_publication")
        self.publish(candidate, "client", 11)
        _, ready = self.invoke("handoff")
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["metadata"]["pr_url"], "https://github.com/example/client/pull/11")
        self.assertEqual(ready["metadata"]["verification_checkout"], str(self.workspace / "repos/client"))

    def test_candidate_accepts_only_the_authoritative_saved_pr(self):
        self.run_candidate(write_names=("client",), pins=())
        work = kanban.load(self.directory / "work.json")
        (component,) = work["components"]
        draft = "https://github.com/example/client/pull/7"
        older = "https://github.com/example/client/pull/8"
        unrelated = "https://github.com/example/other/pull/7"
        for description, initial, verified, reported, allowed in [
            ("first publication", None, None, None, True),
            ("invented PR", None, None, draft, False),
            ("empty PR string", None, None, "", False),
            ("rework with verified draft", None, draft, draft, True),
            ("rework with null", None, draft, None, True),
            ("unrelated PR", None, draft, unrelated, False),
            ("superseded intake PR", older, draft, older, False),
            ("adopted existing PR", draft, None, draft, True),
        ]:
            with self.subTest(description=description):
                saved = {**work, "components": [{**component, "initial_pr": initial, "verified_pr": verified}]}
                declaration = {"example/client": {"pr_url": reported, "verification_checkout": None}}
                if allowed:
                    (evidence,) = kanban.check_components(saved, declaration)
                    self.assertEqual(verified or initial, evidence["pr_url"])
                    self.assertNotIn("published_head_sha", evidence)
                else:
                    with self.assertRaisesRegex(kanban.WorkflowError, "unexpected PR"):
                        kanban.check_components(saved, declaration)

    def test_codex_creates_and_updates_the_same_draft_during_its_run(self):
        remote = DraftRemote(self.revisions["client"], "example/client", branch=f"kanban/{CARD}")

        def github_request(path, token, body=None, *, method=None):
            value = remote.request(path, token, body, method=method)
            if remote.pr:
                self.published["example/client"] = dict(
                    url=remote.pr["html_url"], state="OPEN", headRefName=remote.branch, baseRefName="main",
                    isDraft=True, headRefOid=remote.head, headRepository={"nameWithOwner": "example/client"},
                    mergeable="MERGEABLE", statusCheckRollup=[],
                )
            return value

        def codex_publish(checkout, repo, head):
            remote.push(checkout, repo, head, remote.branch, "fixture")
            if not remote.pr:
                github_request(f"/repos/{repo}/pulls", "fixture", {"body": "Codex description", "draft": True})
            else:
                github_request(f"/repos/{repo}/pulls/7", "fixture")
            return remote.pr["html_url"]

        self.codex_publish = codex_publish
        with patch.object(github_app, "load_config", return_value={"slug": "example-app"}), \
                patch.object(github_app, "installation_token", return_value="token"), \
                patch.object(github_app, "api", side_effect=github_request), \
                patch.object(github_app, "push_candidate") as host_push:
            first = self.run_candidate(write_names=("client",), pins=(), publish=True, terminal=True)
            self.assertEqual("ready", first["status"])
            self.assertEqual("pending", first["references_writeback"]["status"])
            (initial,) = first["metadata"]["pull_requests"]
            self.assertNotIn(initial["pr_url"], self.card()["body"])
            worker = {"HERMES_KANBAN_TASK": CARD, "HERMES_KANBAN_RUN_ID": self.run_id,
                      "HERMES_KANBAN_BOARD": BOARD, "HERMES_KANBAN_DB": str(self.database)}
            with patch.dict(os.environ, worker):
                code, linked = self.invoke("references")
            self.assertEqual((0, "verified"), (code, linked["references_writeback"]["status"]))
            self.assertIn(initial["pr_url"], self.card()["body"])
            self.assertIn("Codex description", remote.pr["body"])
            self.assertIn("Tests run", remote.pr["body"])
            saved = kanban.load(self.directory / "work.json")
            self.assertIsNone(saved["components"][0]["initial_pr"])
            first_intake = self.run_dir / "intake.json"

            self.next_run()
            feedback = "Reviewer feedback\n\n  Cover the reported boundary case.\n"
            revised = self.run_candidate(write_names=("client",), pins=(), publish=True, terminal=True,
                                         reuse_plan=True, excerpt=feedback)
            self.assertEqual("ready", revised["status"])
            self.assertEqual({**kanban.load(first_intake), "instruction": feedback},
                             kanban.load(self.run_dir / "intake.json"))
            self.assertNotIn("Exercise every component", self.last_instruction)
            (updated,) = revised["metadata"]["pull_requests"]
            self.assertEqual(initial["pr_url"], updated["pr_url"])
            self.assertNotEqual(initial["head_sha"], updated["head_sha"])
            self.assertEqual(updated["head_sha"], updated["published_head_sha"])
            self.assertEqual(saved["component_plans"], kanban.load(self.directory / "work.json")["component_plans"])

            old_thread = "12345678-1234-1234-1234-123456789abc"
            thread = kanban.load(self.directory / "thread.json")
            thread["thread_id"] = old_thread
            kanban.save(self.directory / "thread.json", thread)
            rollout = self.home / "codex" / f"sessions/2026/12/05/rollout-fixture-{old_thread}.jsonl"
            kanban.save(rollout, {"type": "session_meta", "payload": {"id": old_thread}})
            self.next_run()
            recovered = self.run_candidate(write_names=("client",), pins=(), publish=True, terminal=True)
            self.assertEqual("ready", recovered["status"])
            self.assertEqual(old_thread, recovered["metadata"]["codex_thread_id"])
            (published,) = recovered["metadata"]["pull_requests"]
            self.assertEqual(initial["pr_url"], published["pr_url"])
            self.assertEqual(published["head_sha"], published["published_head_sha"])
            self.assertEqual(saved["component_plans"], kanban.load(self.directory / "work.json")["component_plans"])
            worker["HERMES_KANBAN_RUN_ID"] = self.run_id
            with patch.dict(os.environ, worker):
                _, linked = self.invoke("references")
            self.assertEqual("verified", linked["references_writeback"]["status"])

            self.next_run()
            remote.ignore_evidence_update = True
            failed = self.run_candidate(write_names=("client",), pins=(), publish=True, terminal=True)
            self.assertEqual("blocked", failed["status"])
            self.assertIn("did not confirm the requested test evidence", failed["reason"])
            scope = {"task": {**self.card(), "status": "triage", "current_run_id": None}, "runs": [
                {"id": int(self.run_id), "profile": "developer", "outcome": "blocked", "ended_at": 1},
            ]}
            args = roles.parser().parse_args(["--role", "coordinator", "repair-publication", CARD, self.run_id])
            remote.ignore_evidence_update = False
            with patch.object(roles, "policy", return_value=self.manifest), patch.object(roles, "show", return_value=scope), \
                    patch.object(roles, "preserve_artifacts", return_value=[]) as preserve:
                repaired = roles.perform(args)
            self.assertEqual([str(self.workspace / "tests.log")], preserve.call_args.args[4])
            self.assertEqual("repair_review_pending", repaired["status"])
            self.assertEqual(remote.head, repaired["metadata"]["pull_requests"][0]["head_sha"])
            self.assertEqual(initial["pr_url"], repaired["metadata"]["pull_requests"][0]["pr_url"])
            self.assertEqual("ready", kanban.load(self.run_dir / "result.json")["status"])

        host_push.assert_not_called()
        self.assertEqual(["push", "draft", "evidence", "push", "evidence", "push", "evidence", "push", "evidence", "evidence"],
                         [action for action, _ in remote.writes])
        self.assertEqual(("push", initial["head_sha"]), remote.writes[0])
        self.assertEqual(("push", updated["head_sha"]), remote.writes[3])
        self.assertEqual(("push", published["head_sha"]), remote.writes[5])
        self.assertEqual("running", self.card()["status"])

    def test_coordinator_recovers_an_unreadable_session_without_a_publication_requirement(self):
        first = self.run_candidate(write_names=())
        self.assertEqual("ready", first["status"])
        self.next_run()
        error = codex_runner.RpcError("thread/resume", {"message": "Could not open the saved conversation history"})
        failed = self.run_candidate(write_names=(), resume_error=error, excerpt="")
        self.assertIsNone(self.last_instruction)
        self.assertEqual("resume_failed", failed["session_recovery"]["kind"])

        run = {"id": int(self.run_id), "profile": "developer", "outcome": "blocked", "ended_at": 1}
        task = {**self.card(), "status": "blocked", "current_run_id": None}
        action = ["--role", "coordinator"]
        args = roles.parser().parse_args([*action, "restart-session", CARD,
                                          "Run 2 could not read the transcript. A fresh session can use the saved checkout."])
        with patch.object(roles, "policy", return_value=self.manifest), \
                patch.object(roles, "show", return_value={"task": task, "runs": [run]}):
            diagnosis = roles.perform(roles.parser().parse_args([*action, "show", CARD]))
            self.assertEqual("resume_failed", diagnosis["launcher_failure"]["session_recovery"]["kind"])
            self.assertTrue(roles.perform(args)["first_request"])
            self.assertFalse(roles.perform(args)["first_request"])

        self.next_run()
        local = self.run_candidate(write_names=(), reuse_plan=True)
        self.assertEqual("ready", local["status"])
        self.assertEqual("replacement", local["metadata"]["codex_thread_id"])
        self.assertEqual([], local["metadata"]["pull_requests"])

    def test_evidence_run_uses_the_linked_exact_head_without_publication(self):
        url = "https://github.com/example/client/pull/42"
        head = self.revisions["client"]
        draft = dict(url=url, state="OPEN", headRefName="draft", baseRefName="main", isDraft=True,
                     headRefOid=head, headRepository={"nameWithOwner": "example/client"})
        self.published["example/client"] = draft
        self.worker_runs = [{"id": 1, "profile": "developer", "outcome": "blocked", "ended_at": 1}]
        kanban.save(self.run_dir / "intake.json", {"instruction": "Find the failing test", "deliverable": "other", "components": [
            {"repository": f"example/{name}", "mode": "read_only"} for name in ("client", "shared")
        ]})
        saved_work = {"components": [
            {"name": f"example/{name}", "repository": f"example/{name}", "verified_head_sha": self.revisions[name]}
            for name in ("client", "shared")
        ]}
        kanban.save(self.directory / "work.json", saved_work)
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE tasks SET body = ?", (f"Test the existing draft {url}",))
        settled = {**self.card(), "status": "triage", "current_run_id": None}
        show = {"task": settled, "runs": self.worker_runs, "comments": []}
        parser = roles.parser()
        with patch.object(roles, "policy", return_value=self.manifest), patch.object(roles, "show", return_value=show):
            for bad_url, bad_head in ((url.replace("42", "43"), head), (url, "a" * 40)):
                args = parser.parse_args(["--role", "coordinator", "evidence-only", CARD, bad_url, bad_head])
                with self.assertRaises(kanban.WorkflowError):
                    roles.perform(args)
            args = parser.parse_args(["--role", "coordinator", "evidence-only", CARD, url, head])
            self.assertEqual("evidence_pending", roles.perform(args)["status"])

        self.next_run()
        task_file = self.run_dir / "task.md"
        task_file.parent.mkdir(parents=True, exist_ok=True)
        task_file.write_text("Run the test and save a receipt", encoding="utf-8")
        client = MagicMock()
        client.tools, client.completed, client.messages = {}, {"turn": {"status": "completed"}}, {}
        client.open_thread.return_value = "diagnostic-thread"
        client.request.return_value = {"data": [], "nextCursor": None}

        def app(cwd, env, path, **options):
            overrides = options["config_overrides"]
            self.assertIn("features.network_proxy=false", overrides)
            self.assertIn("features.apps=false", overrides)
            self.assertIn("features.plugins=false", overrides)
            self.assertTrue(any(f'"{cwd}/repos/client" = "read"' in rule for rule in overrides))
            client.permission_profile = json.loads(overrides[0].partition("=")[2])
            return contextlib.nullcontext((client, None))

        def test_turn(cwd, model, instruction):
            self.assertEqual(head, self.git(cwd / "repos/client", "rev-parse", "HEAD"))
            self.assertEqual(self.revisions["shared"], self.git(cwd / "repos/shared", "rev-parse", "HEAD"))
            self.assertEqual({}, client.tools)
            (cwd / "receipt.log").write_text(f"Tests passed at {head}")
            client.messages["turn"] = json.dumps({"status": "ready", "summary": "Tested", "verification": head,
                                                  "pr_url": None, "verification_checkout": None,
                                                  "pull_requests": [], "artifacts": ["receipt.log"]})
            return "turn"

        client.start_turn.side_effect = test_turn
        with patch.object(codex_runner, "app_server", side_effect=app), patch.object(codex_runner, "wait_for_handoff", return_value=False):
            client.request.return_value = {"data": [{"tools": {"external_write": {}}}]}
            _, denied = self.invoke("run", request_args=["--instruction-file", str(task_file)])
            self.assertIn("exposed external MCP tools", denied["reason"])
            client.start_turn.assert_not_called()
            (self.run_dir / "result.json").unlink()
            client.request.return_value = {"data": [], "nextCursor": None}
            _, result = self.invoke("run", request_args=["--instruction-file", str(task_file)])
        self.assertEqual("ready", result["status"])
        self.assertEqual(head, result["metadata"]["evidence_draft"]["head"])
        self.assertEqual([], result["metadata"]["pull_requests"])
        self.assertEqual(saved_work, kanban.load(self.directory / "work.json"))
        self.worker_runs.append({"id": 2, "profile": "developer", "outcome": "review_requested", "ended_at": 2})
        self.assertEqual(head, self.invoke("inspect", with_run=False)[1]["evidence_draft"]["head"])
        draft["headRefOid"] = "b" * 40
        self.assertIn("no longer matches", self.invoke("inspect", with_run=False)[1]["pr_problem"])

    def test_merge_conflict_rework_restores_cleaned_checkout_and_fetches_current_base(self):
        first = self.run_candidate(pins=(), legacy=True)
        self.publish(first, "client", 7)
        self.publish(first, "server", 8)
        self.assertEqual("ready", self.invoke("handoff")[1]["status"])
        checkout = self.workspace / "repos/client"
        merged_checkout = self.workspace / "repos/server"
        remote = self.remotes["client"]
        self.git(remote, "fetch", str(checkout), f"HEAD:refs/heads/kanban/{CARD}")
        old_head = self.git(checkout, "rev-parse", "HEAD")
        merged_head = self.git(merged_checkout, "rev-parse", "HEAD")
        self.git(self.remotes["server"], "fetch", str(merged_checkout), "HEAD:refs/pull/8/head")
        self.published["example/server"]["state"] = "MERGED"
        self.git(remote, "commit", "--allow-empty", "-m", "Advance the target base")
        base = self.git(remote, "rev-parse", "HEAD")
        shutil.rmtree(checkout)
        shutil.rmtree(merged_checkout)
        self.next_run()

        updated = self.run_candidate(pins=(), merge_current_base=True, merged_components=("server",))

        self.assertEqual("blocked", updated["status"])
        self.assertIn("Published PR head", updated["reason"])
        candidate, merged = updated["metadata"]["components"]
        self.assertEqual(base, candidate["base_sha"])
        self.assertEqual(self.published["example/client"]["url"], candidate["pr_url"])
        self.assertEqual(old_head, kanban.load(self.directory / "work.json")["components"][0]["verified_head_sha"])
        self.assertEqual(old_head, self.git(checkout, "merge-base", "HEAD", old_head))
        self.assertTrue(merged["already_merged"])
        self.assertEqual(merged_head, merged["head_sha"])

    def test_read_only_dependency_uses_and_restores_its_default_checkout(self):
        ready = self.run_candidate(write_names=(), pins=("shared",))
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["metadata"]["pull_requests"], [])
        component, = ready["metadata"]["components"]
        self.assertEqual("example/shared", component["name"])
        self.assertEqual(self.revisions["shared"], component["head_sha"])
        checkout = Path(component["checkout"])
        self.git(self.remotes["shared"], "commit", "--allow-empty", "-m", "Advance the default branch")
        reviewer_head = self.git(self.remotes["shared"], "rev-parse", "HEAD")
        self.git(checkout, "fetch", "origin", "main")
        self.git(checkout, "switch", "--detach", reviewer_head)
        review = self.invoke("inspect", with_run=False)[1]
        self.assertEqual(reviewer_head, review["components"][0]["head_sha"])
        shutil.rmtree(checkout)
        self.next_run()
        blocked = self.run_candidate(write_names=(), pins=("shared",), dirty_pin=True, reuse_plan=True, excerpt="")
        self.assertEqual(blocked["status"], "blocked")
        self.assertIn("Read-only component example/shared", blocked["reason"])
        self.assertEqual(self.revisions["shared"], self.git(checkout, "rev-parse", "HEAD"))
        self.assertNotIn("References", self.card()["body"])

    def test_resume_with_no_new_information_does_not_repeat_the_task_or_checkout(self):
        first = self.run_candidate(write_names=(), pins=("shared",))
        self.assertEqual("ready", first["status"])
        self.next_run()

        updated = self.run_candidate(write_names=(), reuse_plan=True, excerpt="")

        self.assertEqual("ready", updated["status"])
        self.assertNotIn("Exercise every component", self.last_instruction)
        self.assertNotIn("repos/shared", self.last_instruction)

    def test_stack_uses_same_repo_exact_direct_parent_approval(self):
        predecessor = self.stack()
        result = self.run_stack(legacy=True)
        self.assertEqual(result["status"], "awaiting_publication")
        component = result["metadata"]["components"][0]
        self.assertEqual(component["base_sha"], predecessor["headRefOid"])
        self.assertEqual(component["stack_parent"], PARENT)
        self.assertEqual(component["stack_base"]["head_sha"], predecessor["headRefOid"])
        self.publish(result, "client", 11, base=f"kanban/{PARENT}")
        predecessor["headRefOid"] = "d" * 40
        handoff = self.invoke("handoff")[1]
        self.assertEqual(handoff["status"], "awaiting_publication")
        self.assertIn("approved head", handoff["publication_problem"])

    def test_stack_refuses_a_non_parent(self):
        self.stack(linked=False)
        result = self.run_stack()
        self.assertEqual(result["status"], "blocked")
        self.assertIn("not a direct parent", result["reason"])
        self.assertFalse((self.workspace / "repos/client").exists())

    def test_stack_refuses_foreign_repo_approval_and_pr_head(self):
        self.stack("server")
        result = self.run_stack()
        self.assertEqual(result["status"], "blocked")
        self.assertIn("no unique internally approved PR for example/client", result["reason"])
        (self.run_dir / "result.json").unlink()
        predecessor = self.stack()
        predecessor["headRepository"]["nameWithOwner"] = "other/client"
        result = self.run_stack()
        self.assertEqual(result["status"], "blocked")
        self.assertIn("approved head", result["reason"])

    def test_retarget_retains_thread_and_checkout_and_uses_actual_final_tip(self):
        first, checkout, overrides = self.retargeted_intake(valid_merge=True)
        self.published["example/client"]["baseRefName"] = f"kanban/{PARENT}"
        original_thread = kanban.load(self.directory / "thread.json")
        retargeted = self.run_candidate(write_names=("client",), pins=(), overrides=overrides, merge_final=True, legacy=True)
        self.assertEqual(retargeted["status"], "awaiting_publication")
        evidence = retargeted["metadata"]["components"][0]
        self.assertEqual(evidence["checkout"], str(checkout))
        self.assertTrue(evidence["stack_retargeted"])
        self.assertEqual(evidence["base_branch"], "release")
        self.assertEqual(f"kanban/{PARENT}", self.published["example/client"]["baseRefName"])
        self.assertEqual(evidence["base_sha"], self.git(self.remotes["client"], "rev-parse", "release"))
        self.assertNotEqual(evidence["head_sha"], first["metadata"]["components"][0]["head_sha"])
        self.assertEqual(original_thread["thread_id"], kanban.load(self.directory / "thread.json")["thread_id"])
        self.publish(retargeted, "client", 11, base="release")
        self.assertEqual(self.invoke("handoff")[1]["status"], "ready")

    def test_retarget_rejects_a_merged_predecessor_absent_from_final(self):
        first, checkout, overrides = self.retargeted_intake(valid_merge=False)
        result = self.run_candidate(write_names=("client",), pins=(), overrides=overrides, merge_final=True)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("absent from release", result["reason"])
        self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), first["metadata"]["components"][0]["head_sha"])


if __name__ == "__main__":
    unittest.main()
