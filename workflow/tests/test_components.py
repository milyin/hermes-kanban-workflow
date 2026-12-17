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
import role_evidence
import workprompts


CARD = "t_a123"
PARENT = "t_b123"
RUN = "1"
BOARD = "test-project"


@patch("codex_runner.admit_startup", lambda: contextlib.nullcontext(lambda: None))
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
        with contextlib.redirect_stdout(output):
            if subcommand == "run":
                instruction_file = Path(request_args[1]) if request_args else None
                codex_runner.cmd_run(SimpleNamespace(card=CARD, board=BOARD, run_id=int(self.run_id),
                                                     instruction_file=instruction_file))
                code = 0
            else:
                args = [kanban.__file__, subcommand, CARD, *([self.run_id] if with_run else []), "--board", BOARD]
                with patch.object(sys, "argv", args):
                    code = kanban.main()
        return code, json.loads(output.getvalue())

    def run_candidate(self, *, write_names=("client", "server"), pins=(), dirty_pin=False,
                      overrides=None, merge_final=False, merge_current_base=False, reported_urls=None,
                      merged_components=(), publish=True, failure=None, excerpt="Exercise every component",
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

        def finish_test(cwd, model, instruction, *, signing_profile):
            self.assertEqual(cwd, self.workspace)
            self.assertTrue(signing_profile)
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
            if publish and not failure:
                for name in write_names:
                    if name in merged_components:
                        continue
                    checkout = self.workspace / "repos" / name
                    head = self.git(checkout, "rev-parse", "HEAD")
                    urls[name] = self.codex_publish(checkout, f"example/{name}", head)
            client.messages["turn"] = json.dumps(dict(
                status="blocked" if failure else "ready", summary=failure or "Changes ready", verification="Tests run",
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
                patch.object(github_app, "deployment_tokens", return_value=("fixture", {})), \
                patch.object(codex_runner, "app_server", return_value=contextlib.nullcontext((client, None))), \
                patch.object(codex_runner, "wait_for_handoff", return_value=False):
            code, result = self.invoke("run")
        self.assertEqual(code, 0)
        if client.start_turn.called:
            if previous and not restarting:
                client.open_thread.assert_not_called()
                client.resume_thread.assert_called_once()
                self.assertEqual((previous["thread_id"], self.workspace, "test-model"),
                                 client.resume_thread.call_args.args)
                options = client.resume_thread.call_args.kwargs
                self.assertIsNone(options["permissions"])
                self.assertIn("Sign every GitHub issue", options["developer_instructions"])
            else:
                client.open_thread.assert_called_once()
                client.resume_thread.assert_not_called()
        self.last_instruction = client.start_turn.call_args.args[2] if client.start_turn.called else None
        return result

    def codex_publish(self, checkout, repo, head):
        name = repo.split("/")[1]
        work = kanban.load(self.directory / "work.json")
        component = next(item for item in work["components"] if item["target"] == repo)
        branch = component["push_branch"]
        self.git(self.remotes[name], "fetch", str(checkout), f"{head}:refs/heads/{branch}")
        number = {"client": 11, "server": 12}[name]
        previous = self.published.get(repo, {})
        url = previous.get("url", f"https://github.com/{repo}/pull/{number}")
        self.published[repo] = dict(url=url, state="OPEN", headRefName=branch, baseRefName=component["base_branch"],
                                    isDraft=True, headRefOid=head, headRepository={"nameWithOwner": repo},
                                    mergeable="MERGEABLE", statusCheckRollup=[], body="## Verification\nTests run")
        return url

    def stack(self, repository="client", *, linked=True):
        remote = self.remotes[repository]
        branch = f"kanban/{PARENT}"
        self.git(remote, "switch", "-c", branch)
        (remote / "parent.txt").write_text("predecessor work\n")
        self.git(remote, "add", "parent.txt")
        self.git(remote, "commit", "-m", "Tested predecessor")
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

    def run_stack(self):
        return self.run_candidate(write_names=("client",), pins=(),
                                  overrides={"client": {"stack_parent": PARENT}})

    def retargeted_intake(self, *, valid_merge):
        predecessor = self.stack()
        candidate = self.run_stack()
        self.assertEqual(candidate["status"], "ready")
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

    def test_codex_publishes_all_components_and_records_verified_links_once(self):
        ready = self.run_candidate()
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["metadata"]["title"], "Two component changes")
        by_name = {item["name"]: item for item in ready["metadata"]["components"]}
        self.assertEqual(by_name["example/client"]["base_sha"], self.revisions["client"])
        self.assertNotEqual(by_name["example/client"]["base_sha"], self.revisions["upstream"])
        self.assertEqual({"example/client", "example/server"}, set(by_name))
        self.assertFalse((self.workspace / "repos/shared").exists())
        self.assertEqual(ready["artifacts"], [str(self.workspace / "tests.log")])
        self.assertEqual(ready["references_writeback"]["status"], "verified")
        self.assertEqual(len(ready["metadata"]["pull_requests"]), 2)
        self.assertNotIn("pr_url", ready["metadata"])
        body = self.card()["body"]
        self.assertIn("<https://github.com/example/client/pull/11>", body)
        self.assertIn("<https://github.com/example/server/pull/12>", body)
        _, linked = self.invoke("references")
        self.assertEqual(ready, linked)
        self.assertEqual(self.card()["body"], body)
        _, inspected = self.invoke("inspect", with_run=False)
        self.assertEqual(inspected["pull_requests"], ready["metadata"]["pull_requests"])

    def test_missing_pr_url_blocks_review_even_when_a_draft_exists(self):
        first = self.run_candidate(write_names=("client",))
        self.assertEqual("ready", first["status"])
        self.next_run()
        result = self.run_candidate(write_names=("client",), publish=False)
        self.assertEqual("blocked", result["status"])
        self.assertIn("did not report a published PR URL for example/client", result["reason"])
        self.assertNotIn("references_writeback", result)

    def test_git_push_failure_is_reported_without_host_publication(self):
        failure = "git push origin HEAD: remote rejected the push"
        with patch.object(github_app, "api") as host_api:
            result = self.run_candidate(write_names=("client",), failure=failure)
        self.assertEqual(("blocked", failure), (result["status"], result["reason"]))
        self.assertEqual({}, self.published)
        self.assertNotIn("references_writeback", result)
        host_api.assert_not_called()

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
                "isDraft": True, "body": "## Verification\nTests passed",
            }
        client = MagicMock()
        client.completed = {"turn": {"status": "completed"}}
        client.open_thread.return_value = "thread"
        client.start_turn.return_value = "turn"
        client.messages = {"turn": json.dumps({"status": "ready", "summary": "Ready",
                                                "verification": "Tests passed", "pull_requests": urls,
                                                "artifacts": []})}
        config = {"slug": "fixture-app"}
        with patch.object(github_app, "read_project_config", return_value=config), \
                patch.object(github_app, "load_config", return_value=config), \
                patch.object(github_app, "deployment_tokens", return_value=("fixture", {})) as tokens, \
                patch.object(codex_runner, "app_server", return_value=contextlib.nullcontext((client, None))), \
                patch.object(codex_runner, "wait_for_handoff", return_value=False):
            code, result = self.invoke("run", request_args=["--instruction-file", str(task_file)])
        self.assertEqual((0, "ready"), (code, result["status"]))
        tokens.assert_called_once_with(config)
        links = [{"pr_url": url, "head_sha": self.revisions[name], "base_branch": "main"}
                 for url, name in zip(urls, ("client", "server"))]
        self.assertEqual(links, result["metadata"]["pull_requests"])
        self.assertFalse((self.workspace / "repos").exists())

        self.published["example/server"]["headRefOid"] = "b" * 40
        self.published["example/server"]["baseRefName"] = "release"
        self.assertEqual(links, self.invoke("inspect", with_run=False)[1]["pull_requests"])

    def test_reported_stack_retarget_preserves_child_after_squash(self):
        repo = "example/client"
        url = f"https://github.com/{repo}/pull/42"
        remote = self.remotes["client"]
        predecessor = self.stack()
        parent = predecessor["headRefOid"]
        branch = f"kanban/{CARD}"
        self.git(remote, "branch", "release", "main")
        self.git(remote, "switch", "-c", branch, parent)
        (remote / "child.txt").write_text("child work\n")
        self.git(remote, "add", "child.txt")
        self.git(remote, "commit", "-m", "Tested child")
        child = self.git(remote, "rev-parse", "HEAD")
        pr = self.published[repo] = {
            "url": url, "state": "OPEN", "headRefName": branch, "baseRefName": f"kanban/{PARENT}",
            "headRefOid": child, "headRepository": {"nameWithOwner": repo}, "mergeable": "MERGEABLE",
            "baseRefOid": parent, "isDraft": True, "body": f"## Verification\n{child}\nTests passed",
        }
        work = {"reported_prs": [], "project_pr_bases": {repo: ["main", "release"]}}
        args = SimpleNamespace(card=CARD, board=BOARD)

        def compare(command, **kwargs):
            if command[:2] != ["gh", "api"]:
                return self.hermes(command, **kwargs)
            self.assertTrue(command[2].startswith(f"repos/{repo}/compare/"))
            before, head = command[2].rsplit("/", 1)[1].split("...")
            return "ahead" if self.git(remote, "merge-base", before, head) == before else "diverged"

        checkout = self.workspace / "child"
        self.git(self.workspace, "clone", "--branch", branch, f"https://github.com/{repo}", str(checkout))

        def verify(pr, saved):
            return repository.verify_worker_checkout(self.workspace, pr, saved)

        def report(urls=(url,), verification=None):
            return kanban.reported_pr_links(args, work, urls, verification, verify_checkout=verify)

        self.enterContext(patch.object(kanban, "command", side_effect=compare))
        self.enterContext(patch.object(
            kanban, "branch_tip", side_effect=lambda _, name, **kw: self.git(remote, "rev-parse", f"refs/heads/{name}"),
        ))
        (staged,) = report()
        self.assertEqual(parent, staged["stack_base"]["head_sha"])
        work["reported_prs"] = [staged]

        pr["baseRefName"] = "release"
        with self.assertRaisesRegex(kanban.WorkflowError, "is not merged at its approved head"):
            report()

        self.git(remote, "switch", "release")
        (remote / "release.txt").write_text("independent destination change\n")
        self.git(remote, "add", "release.txt")
        self.git(remote, "commit", "-m", "Advance release independently")
        before_squash = self.git(remote, "rev-parse", "HEAD")
        self.git(remote, "merge", "--squash", f"kanban/{PARENT}")
        self.git(remote, "commit", "-m", "Squash predecessor")
        landing = self.git(remote, "rev-parse", "HEAD")
        predecessor.update(state="MERGED", mergeCommit={"oid": landing})
        self.parent_cards[PARENT]["task"]["status"] = "archived"
        self.git(remote, "commit", "--allow-empty", "-m", "Advance release again")
        final = self.git(remote, "rev-parse", "HEAD")
        self.assertNotEqual(parent, self.git(remote, "merge-base", parent, final))
        self.git(checkout, "fetch", "origin", "release")
        self.git(checkout, "merge", "origin/release", "-m", "Integrate release")
        merged = self.git(checkout, "rev-parse", "HEAD")
        self.assertEqual("A\tchild.txt", self.git(checkout, "diff", "--name-status", f"{final}...HEAD"))
        self.assertEqual("child work", (checkout / "child.txt").read_text().strip())
        self.assertEqual("", self.git(checkout, "status", "--porcelain"))
        self.git(checkout, "push", "origin", branch)
        # A stale PR base snapshot must not override the live release tip.
        pr.update(headRefOid=merged, baseRefOid=before_squash, body=f"## Verification\n{merged}\nTests passed")
        (retargeted,) = report()
        self.assertEqual((url, merged, "release", True),
                         tuple(retargeted[key] for key in ("pr_url", "head_sha", "base_branch", "stack_retargeted")))
        self.assertEqual({**staged["stack_base"], "merge_sha": landing}, retargeted["stack_base"])
        self.assertEqual(staged["checkout_source"], retargeted["checkout_source"])

        for field, value, error in (
            ("headRefName", "other-child", "must use the stacked card branch"),
            ("baseRefName", "main", "must retarget to the approved final branch"),
            ("headRefOid", child, "head differs from the live branch"),
            ("isDraft", False, "must be an open draft"),
        ):
            with self.subTest(field=field), patch.dict(pr, {field: value}), self.assertRaisesRegex(kanban.WorkflowError, error):
                report()
        with self.assertRaisesRegex(kanban.WorkflowError, "missing Codex’s reported test evidence"):
            report(verification="Unpublished test results")
        with self.assertRaisesRegex(kanban.WorkflowError, "existing child pull request"):
            report([f"https://github.com/{repo}/pull/43"])

        self.git(remote, "switch", "--detach")
        self.git(remote, "branch", "-f", "release", before_squash)
        with self.assertRaisesRegex(kanban.WorkflowError, "does not include the verified predecessor commit on release"):
            report()
        self.git(remote, "branch", "-f", "release", final)
        self.git(remote, "switch", "release")
        self.git(remote, "commit", "--allow-empty", "-m", "Advance after testing")
        with self.assertRaisesRegex(kanban.WorkflowError, "does not include the approved base"):
            report()
        self.git(remote, "switch", "--detach")
        self.git(remote, "branch", "-f", "release", final)

        self.git(remote, "branch", "-f", branch, final)
        with patch.dict(pr, headRefOid=final), self.assertRaisesRegex(kanban.WorkflowError, "previously verified head"):
            report()
        self.git(checkout, "switch", "-c", "rewritten", child)
        self.git(checkout, "rebase", "--onto", "origin/release", parent)
        rewritten = self.git(checkout, "rev-parse", "HEAD")
        self.assertEqual(self.git(checkout, "rev-parse", f"{merged}^{{tree}}"),
                         self.git(checkout, "rev-parse", "HEAD^{tree}"))
        self.git(remote, "fetch", str(checkout), f"+{rewritten}:refs/heads/{branch}")
        with patch.dict(pr, headRefOid=rewritten, body=f"## Verification\n{rewritten}\nTests passed"), \
                self.assertRaisesRegex(kanban.WorkflowError, "previously verified head"):
            report()

        self.git(remote, "branch", "-f", branch, merged)
        with self.assertRaisesRegex(kanban.WorkflowError, "requires a clean checkout"):
            report()
        self.git(checkout, "switch", branch)
        (checkout / "untested.txt").touch()
        with self.assertRaisesRegex(kanban.WorkflowError, "requires a clean checkout"):
            report()

    def test_single_published_component_keeps_pr_and_checkout_metadata(self):
        ready = self.run_candidate(write_names=("client",))
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["metadata"]["pr_url"], "https://github.com/example/client/pull/11")
        self.assertEqual(ready["metadata"]["verification_checkout"], str(self.workspace / "repos/client"))

    def test_component_requires_the_saved_pr_url_on_rework(self):
        ready = self.run_candidate(write_names=("client",))
        self.assertEqual(ready["status"], "ready")
        self.next_run()
        result = self.run_candidate(write_names=("client",), publish=False,
                                    reported_urls={"client": "https://github.com/example/client/pull/8"})
        self.assertEqual("blocked", result["status"])
        self.assertIn("different PR from its saved draft", result["reason"])

    def test_codex_creates_and_updates_the_same_draft_during_its_run(self):
        with patch.object(github_app, "api") as host_api:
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

        host_api.assert_not_called()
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
        parser = role_evidence.parser()
        with patch.object(role_evidence, "policy", return_value=self.manifest), patch.object(role_evidence, "show", return_value=show):
            for bad_url, bad_head in ((url.replace("42", "43"), head), (url, "a" * 40)):
                args = parser.parse_args(["evidence-only", CARD, bad_url, bad_head])
                with self.assertRaises(kanban.WorkflowError):
                    args.handler(args)
            args = parser.parse_args(["evidence-only", CARD, url, head])
            self.assertEqual("evidence_pending", args.handler(args)["status"])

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

        def test_turn(cwd, model, instruction, *, signing_profile):
            self.assertTrue(signing_profile)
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
        first = self.run_candidate(pins=())
        self.assertEqual("ready", first["status"])
        checkout = self.workspace / "repos/client"
        merged_checkout = self.workspace / "repos/server"
        remote = self.remotes["client"]
        self.git(remote, "fetch", str(checkout), f"HEAD:refs/heads/kanban/{CARD}")
        old_head = self.git(checkout, "rev-parse", "HEAD")
        merged_head = self.git(merged_checkout, "rev-parse", "HEAD")
        self.git(self.remotes["server"], "fetch", str(merged_checkout), "HEAD:refs/pull/12/head")
        self.published["example/server"]["state"] = "MERGED"
        self.git(remote, "commit", "--allow-empty", "-m", "Advance the target base")
        base = self.git(remote, "rev-parse", "HEAD")
        shutil.rmtree(checkout)
        shutil.rmtree(merged_checkout)
        self.next_run()

        updated = self.run_candidate(pins=(), merge_current_base=True, merged_components=("server",))

        self.assertEqual("ready", updated["status"])
        candidate, merged = updated["metadata"]["components"]
        self.assertEqual(base, candidate["base_sha"])
        self.assertEqual(self.published["example/client"]["url"], candidate["pr_url"])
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
        with patch.object(github_app, "configured", return_value=True), \
                patch.object(github_app, "deployment_tokens", side_effect=ValueError("App unavailable")) as tokens:
            first = self.run_candidate(write_names=(), pins=("shared",))
            self.assertEqual("ready", first["status"])
            self.next_run()
            updated = self.run_candidate(write_names=(), reuse_plan=True, excerpt="")
            tokens.assert_not_called()

        self.assertEqual("ready", updated["status"])
        self.assertNotIn("Exercise every component", self.last_instruction)
        self.assertNotIn("repos/shared", self.last_instruction)

    def test_stack_uses_same_repo_exact_direct_parent_approval(self):
        predecessor = self.stack()
        result = self.run_stack()
        self.assertEqual(result["status"], "ready")
        component = result["metadata"]["components"][0]
        self.assertEqual(component["base_sha"], predecessor["headRefOid"])
        self.assertEqual(component["stack_parent"], PARENT)
        self.assertEqual(component["stack_base"]["head_sha"], predecessor["headRefOid"])
        predecessor["headRefOid"] = "d" * 40
        inspected = self.invoke("inspect", with_run=False)[1]
        self.assertIn("approved head", inspected["pr_problem"])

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
        retargeted = self.run_candidate(write_names=("client",), pins=(), overrides=overrides, merge_final=True)
        self.assertEqual(retargeted["status"], "ready")
        evidence = retargeted["metadata"]["components"][0]
        self.assertEqual(evidence["checkout"], str(checkout))
        self.assertTrue(evidence["stack_retargeted"])
        self.assertEqual(evidence["base_branch"], "release")
        self.assertEqual("release", self.published["example/client"]["baseRefName"])
        self.assertEqual(evidence["base_sha"], self.git(self.remotes["client"], "rev-parse", "release"))
        self.assertNotEqual(evidence["head_sha"], first["metadata"]["components"][0]["head_sha"])
        self.assertEqual(original_thread["thread_id"], kanban.load(self.directory / "thread.json")["thread_id"])

    def test_retarget_rejects_a_merged_predecessor_absent_from_final(self):
        first, checkout, overrides = self.retargeted_intake(valid_merge=False)
        result = self.run_candidate(write_names=("client",), pins=(), overrides=overrides, merge_final=True)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("absent from release", result["reason"])
        self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), first["metadata"]["components"][0]["head_sha"])


if __name__ == "__main__":
    unittest.main()
