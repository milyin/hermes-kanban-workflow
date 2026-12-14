# Copyright (c) 2026

import base64
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]


sys.path.insert(0, str(ROOT / "scripts"))
from runtime_packages import deploy, prepare
from template_guard import protect_if_deployed


CAPTURE_FIXTURE = """import os
import subprocess
import tempfile
from pathlib import Path


def capture_runtime(template, home, baseline, *, also_installed=None):
    changes = {}
    for name in ('managed-source', 'managed-extra'):
        runtime_file = home / name
        if not runtime_file.exists():
            continue
        content = runtime_file.read_bytes()
        revisions = [baseline] if also_installed is None else [baseline, also_installed]
        if all(subprocess.check_output(['git', '-C', template, 'show', revision + ':' + name]) != content
               for revision in revisions):
            changes[name] = content
    if not changes:
        return baseline
    with tempfile.TemporaryDirectory() as temporary:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(temporary) / 'index'))
        def git(*args, data=None):
            return subprocess.check_output(['git', '-C', template, '-c', 'user.name=Update Test',
                                            '-c', 'user.email=update@example.invalid', *args], input=data, env=env)
        git('read-tree', baseline)
        for name, content in changes.items():
            blob = git('hash-object', '-w', '--stdin', data=content).decode().strip()
            git('update-index', '--add', '--cacheinfo', '100644,' + blob + ',' + name)
        tree = git('write-tree').decode().strip()
        return git('commit-tree', tree, '-p', baseline, '-m', 'Capture fixture runtime source').decode().strip()
"""


class TemplateUpdateTest(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.area = Path(area.name).resolve()
        self.source = self.area / "upstream"
        self.source.mkdir()
        self.root = self.area / "template checkout"
        self.root.mkdir()
        self.project = self.root / "project-workflow"
        self.project_origin = self.area / "project-origin.git"
        self.template = self.root / ".hermes-local/kanban-workflow/source"
        self.template.parent.mkdir(parents=True)
        self.addCleanup(self.make_writable)
        self.fixture_modules = self.area / "fixture modules"
        self.fixture_modules.mkdir()
        (self.fixture_modules / "runtime_sources.py").write_text(CAPTURE_FIXTURE)
        self.receipt = self.area / "installer-receipt"
        self.git(self.source, "init", "-b", "release")
        (self.source / "scripts").mkdir()
        for module in ("project.py", "deployment.py"):
            shutil.copyfile(ROOT / "scripts" / module, self.source / "scripts" / module)
        shutil.copy2(ROOT / "scripts/profile_names.py", self.source / "scripts/profile_names.py")
        shutil.copy2(ROOT / "scripts/template_guard.py", self.source / "scripts/template_guard.py")
        shutil.copy2(ROOT / "scripts/template_update.py", self.source / "scripts/template_update.py")
        shutil.copy2(ROOT / "scripts/workprompts.py", self.source / "scripts/workprompts.py")
        (self.source / "scripts/runtime_sources.py").write_text(CAPTURE_FIXTURE)
        (self.source / "managed-source").write_text("upstream baseline\n")
        (self.source / "managed-extra").write_text("extra baseline\n")
        shutil.copy2(ROOT / "update.sh", self.source / "update.sh")
        (self.source / ".gitignore").write_text("/.hermes-local/\n/ignored-settings\n")
        self.install_version("original installer")
        self.commit("First release")
        self.git(self.area, "clone", "--", str(self.source), str(self.template))
        self.old = self.git(self.template, "rev-parse", "HEAD")

    def make_writable(self):
        for directory, _, _ in os.walk(self.template):
            Path(directory).chmod(0o700)

    def git(self, directory, *args, bare=False):
        location = ("--git-dir", str(directory)) if bare else ("-C", str(directory))
        return subprocess.check_output(
            ["git", *location, "-c", "user.name=Update Test",
             "-c", "user.email=update@example.invalid", "-c", "commit.gpgsign=false",
             "-c", "core.hooksPath=/dev/null", *args],
            stderr=subprocess.PIPE, text=True, timeout=15,
        ).strip()

    def commit(self, title):
        self.git(self.source, "add", "-A")
        self.git(self.source, "commit", "-m", title)
        return self.git(self.source, "rev-parse", "HEAD")

    def test_confirmed_publication_ref_rejects_even_a_concurrent_noop_and_never_rewinds(self):
        from template_update import PublicationRefChanged, push_publication_ref

        remote = self.area / "publication.git"
        self.git(self.area, "clone", "--bare", self.source, remote)
        branch = "hermes-local/receipt"
        ref = f"refs/heads/{branch}"
        self.git(remote, "update-ref", ref, self.old, bare=True)

        def send(*arguments):
            return self.git(self.template, *arguments)

        with self.assertRaises(PublicationRefChanged):
            push_publication_ref(self.template, send, str(remote), branch, self.old, None)
        self.assertEqual(self.old, self.git(remote, "rev-parse", ref, bare=True))
        tree = self.git(self.template, "rev-parse", "HEAD^{tree}")
        child = self.git(self.template, "commit-tree", tree, "-p", self.old, "-m", "New draft")
        push_publication_ref(self.template, send, str(remote), branch, child, self.old)
        self.assertEqual(child, self.git(remote, "rev-parse", ref, bare=True))
        with self.assertRaises(PublicationRefChanged):
            push_publication_ref(self.template, send, str(remote), branch, self.old, child)
        self.assertEqual(child, self.git(remote, "rev-parse", ref, bare=True))

    def install_version(self, version):
        (self.source / "install.sh").write_text(
            "#!/usr/bin/env bash\nset -eu\n"
            f"printf '%s\\n' '{version}' \"$@\" > \"$UPDATE_TEST_RECEIPT\"\n"
            "printf '%s\\n' \"${HERMES_TEMPLATE_UPDATE_COMMIT:-}\" > \"$UPDATE_TEST_RECEIPT.commit\"\n"
            "if [[ ${UPDATE_TEST_PARTIAL_COPY:-} ]]; then \n"
            "    printf 'partially refreshed runtime\\n' > \".hermes-local/managed-source\"\n"
            "fi\n"
            "exit ${UPDATE_TEST_INSTALL_STATUS:-0}\n"
        )

    def next_release(self):
        self.install_version("updated installer")
        return self.commit("Refresh the installer")

    def runtime(self, root):
        path = root / ".hermes-local"
        path.mkdir(exist_ok=True)
        (path / "memory").write_bytes(b"preserve local memory")
        return path

    def behavior_verifier(self, expected):
        verifier = self.area / "verify-behavior"
        checks = [f"grep -qxF -- {shlex.quote(value)} {shlex.quote(path)}" for path, value in expected.items()]
        verifier.write_text("#!/bin/sh\nset -eu\n" + "\n".join(checks) + "\n")
        verifier.chmod(0o700)
        return verifier

    def run_update(self, *, downstream=True, publish=False, install_status=None, partial_copy=False, keep_local=(),
                   approve_command=None, proposed=None, verifier=None):
        env = dict(os.environ, UPDATE_TEST_RECEIPT=str(self.receipt))
        if install_status is not None:
            env["UPDATE_TEST_INSTALL_STATUS"] = str(install_status)
        if partial_copy:
            env["UPDATE_TEST_PARTIAL_COPY"] = "1"
        return subprocess.run(
            [sys.executable, "-B", "-c",
             "import json, runpy, sys; from pathlib import Path; "
             "sys.path[:0] = [*sys.argv[1:3], sys.argv[8]]; from template_update import revision, update; "
             "github = Path(sys.argv[1]) / 'github_fixture.py'; "
             "github.exists() and runpy.run_path(str(github)); "
             "describe = (lambda *args: ('Describe change', 'Observed runtime edit')) if sys.argv[6] == '1' else None; "
             "proposal = (Path(sys.argv[10]), revision(sys.argv[10])) if sys.argv[10] else None; "
             "raise SystemExit(update(*sys.argv[3:5], downstream=sys.argv[5] == '1', describe=describe, "
             "keep_local=json.loads(sys.argv[7]), approve_command=json.loads(sys.argv[9]), "
             "proposed=proposal, verifier=Path(sys.argv[11]) if sys.argv[11] else None, "
             "on_conflict=lambda result: print(result.paths)))",
             str(self.fixture_modules), str(ROOT / "scripts"), str(self.template), str(self.root),
             str(int(downstream)), str(int(publish)), json.dumps(keep_local), str(ROOT / "workflow"),
             json.dumps(approve_command), str(proposed or ""), str(verifier or "")],
            cwd=self.area, env=env, capture_output=True, text=True, timeout=30,
        )

    def test_upstream_only_defers_installation_until_downstream_is_enabled(self):
        runtime = self.runtime(self.root)
        (runtime / "managed-source").write_text("local revision\n")
        upstream = self.next_release()
        with patch.dict(os.environ, self.fake_github()):
            upstream_only = self.run_update(downstream=False, publish=True)
            self.assertEqual(0, upstream_only.returncode, upstream_only.stderr)
            self.assertIn("Workflow pull request:", upstream_only.stdout)
            self.assertEqual("local revision\n", (runtime / "managed-source").read_text())
            self.assertEqual(self.old, self.git(self.template, "rev-parse", "refs/hermes/runtime-installed"))
            self.assertEqual(upstream, self.git(self.template, "rev-parse", "HEAD^"))
            self.assertFalse(self.receipt.exists())
            again = self.run_update(downstream=False, publish=True)
            self.assertEqual(0, again.returncode, again.stderr)
        self.assertEqual(["create"], self.requests.read_text().splitlines())
        applied = self.run_update(verifier=self.behavior_verifier({"managed-source": "local revision"}))
        self.assertEqual(0, applied.returncode, applied.stderr)
        self.assertEqual("updated installer", self.receipt.read_text().splitlines()[0])
        self.assertEqual(self.git(self.template, "rev-parse", "HEAD"),
                         self.git(self.template, "rev-parse", "refs/hermes/runtime-installed"))

    def test_new_rules_keep_installed_files_after_an_upstream_only_pass(self):
        self.runtime(self.root)
        (self.source / "managed-source").write_text("new upstream setting\n")
        self.next_release()
        staged = self.run_update(downstream=False, publish=True)
        self.assertEqual(0, staged.returncode, staged.stderr)
        self.assertFalse(self.receipt.exists())
        self.assertEqual("new upstream setting\n", (self.template / "managed-source").read_text())

        verifier = self.behavior_verifier({"managed-source": "upstream baseline"})
        installed = self.run_update(keep_local=("managed-source",), verifier=verifier)
        self.assertEqual(0, installed.returncode, installed.stderr)
        self.assertTrue(self.receipt.exists())
        self.assertEqual("upstream baseline\n", (self.template / "managed-source").read_text())

    def test_upstream_pr_omits_files_reserved_for_the_installation(self):
        runtime = self.runtime(self.root)
        (runtime / "managed-source").write_text("only for this installation\n")
        (runtime / "managed-extra").write_text("shared workflow change\n")
        (self.source / "managed-source").write_text("new upstream source\n")
        upstream = self.commit("Update installation-specific source")
        verifier = self.behavior_verifier({"managed-source": "only for this installation",
                                             "managed-extra": "shared workflow change"})
        with patch.dict(os.environ, self.fake_github()):
            result = self.run_update(publish=True, keep_local=("managed-source",), verifier=verifier)
            self.assertEqual(0, result.returncode, result.stderr)
            repeated = self.run_update(publish=True, keep_local=("managed-source",), verifier=verifier)
            self.assertEqual(0, repeated.returncode, repeated.stderr)
            self.assertEqual(["create"], self.requests.read_text().splitlines())
        branch = self.git(self.template, "branch", "--show-current")
        self.assertEqual("only for this installation", self.git(self.template, "show", "HEAD:managed-source"))
        self.assertEqual("managed-extra", self.git(self.source, "diff", "--name-only", upstream, branch))
        self.assertEqual(upstream, self.git(self.source, "rev-parse", branch + "^"))

    def test_upstream_app_updates_an_existing_draft(self):
        runtime = self.runtime(self.root)
        (runtime / "managed-source").write_text("first shared edit\n")
        with patch.dict(os.environ, self.fake_github()):
            created = self.run_update(downstream=False, publish=True)
            self.assertEqual(0, created.returncode, created.stderr)
            branch = self.git(self.template, "branch", "--show-current")
            first = self.git(self.source, "rev-parse", branch)
            (runtime / "managed-source").write_text("second shared edit\n")
            updated = self.run_update(downstream=False, publish=True)
            self.assertEqual(0, updated.returncode, updated.stderr)
            self.assertEqual(created.stdout.splitlines()[-1], updated.stdout.splitlines()[-1])
        second = self.git(self.source, "rev-parse", branch)
        self.assertNotEqual(first, second)
        self.assertEqual(["create", "edit"], self.requests.read_text().splitlines())
        self.assertEqual([first, second], self.pushes.read_text().splitlines())

    def test_verified_adaptation_publishes_only_shared_source_on_upstream(self):
        runtime = self.runtime(self.root)
        (runtime / "managed-source").write_text("local inline feature enabled\n")
        (runtime / "managed-extra").write_text("installation-only setting\n")
        (self.source / "managed-source").write_text("load features from config\nupstream improvement\n")
        (self.source / "feature-config").write_text("default_feature=true\n")
        upstream = self.commit("Move feature configuration upstream")
        proposed = self.area / "proposed"
        self.git(self.area, "clone", str(self.source), str(proposed))
        (proposed / "feature-config").write_text("default_feature=true\nlocal_feature=true\n")
        self.git(proposed, "commit", "-am", "Adapt the local feature to upstream configuration")
        verifier = self.area / "verify-reconciliation"
        verifier.write_text("#!/bin/sh\nset -eu\n"
                            "grep -qx 'load features from config' managed-source\n"
                            "grep -qx 'upstream improvement' managed-source\n"
                            "grep -qx 'local_feature=true' feature-config\n"
                            "grep -qx 'installation-only setting' managed-extra\n")
        verifier.chmod(0o700)

        with patch.dict(os.environ, self.fake_github()):
            result = self.run_update(publish=True, keep_local=("managed-extra",), proposed=proposed, verifier=verifier)
        self.assertEqual(0, result.returncode, result.stderr)
        draft = json.loads(self.requests.with_name("draft.json").read_text())
        self.assertTrue(draft["draft"])
        self.assertEqual(["create"], self.requests.read_text().splitlines())
        self.assertEqual("feature-config", self.git(self.source, "diff", "--name-only", upstream, draft["head"]))
        self.assertEqual(upstream, self.git(self.source, "rev-parse", draft["head"] + "^"))
        self.assertEqual("installation-only setting", self.git(self.template, "show", "HEAD:managed-extra"))

    def test_upstream_app_fails_closed_with_personal_credentials_available(self):
        runtime = self.runtime(self.root)
        (runtime / "managed-source").write_text("unpublished shared edit\n")
        env = self.fake_github()
        for failure, detail in (("unavailable", "No configured App"),
                                ("unauthorized", "requires write permission for pull_requests")):
            with self.subTest(failure=failure), patch.dict(os.environ, env | {"UPDATE_TEST_APP_FAILURE": failure}):
                result = self.run_update(downstream=False, publish=True)
                self.assertEqual(1, result.returncode, result.stdout)
                self.assertIn("Check its configuration, installation access, and write permissions", result.stderr)
                self.assertIn(detail, result.stderr)
                for credential in (env["GH_TOKEN"], env["GITHUB_TOKEN"], "synthetic-app-token"):
                    self.assertNotIn(credential, result.stdout + result.stderr)
                self.assertFalse(self.pushes.exists())
                self.assertFalse(self.requests.exists())
                self.assertEqual("", self.git(self.source, "for-each-ref", "refs/heads/hermes-local"))

    def test_field_service_checks_both_repositories_before_pushing_either_branch(self):
        home = self.runtime(self.root)
        (home / "kanban-workflow/field-service.yaml").write_text("upstream: true\n")
        profile = home / "profiles/field_service/config.yaml"
        profile.parent.mkdir(parents=True)
        profile.write_text("{}\n")
        (home / "managed-source").write_text("pending shared workflow change\n")
        deploy(prepare(ROOT, home))

        branch = "hermes-project/review-probe"
        self.git(self.area, "init", "--bare", str(self.project_origin))
        self.git(self.area, "init", "-b", branch, str(self.project))
        self.git(self.project, "commit", "--allow-empty", "-m", "Published project baseline")
        self.git(self.project, "config", "hermes.projectBranch", branch)
        self.git(self.project, "remote", "add", "origin", str(self.project_origin))
        self.git(self.project, "push", "--set-upstream", "origin", branch)
        project_base = self.git(self.project_origin, "rev-parse", branch, bare=True)
        (self.project / "GOALS.md").write_text("Pending project override\n")
        (home / "kanban-workflow/workprompts-root").write_text(f"{self.project}\n")
        template_refs = self.git(self.source, "show-ref", "--heads")

        fixture = self.fixture_modules / "field_service_entry.py"
        fixture.write_text(f"""
import runpy
import sys
from pathlib import Path

service = Path(sys.argv.pop(1))
sys.path[:0] = [{str(self.fixture_modules)!r}, str(service.parent)]
runpy.run_path({str(self.fixture_modules / "github_fixture.py")!r})
import field_service
field_service.describe_changes = lambda *args: ("Shared title", "Shared body")
raise SystemExit(field_service.main())
""")
        launcher = home / "workflow-venv/bin/python"
        launcher.parent.mkdir(parents=True)
        launcher.write_text(f'#!/usr/bin/env bash\nshift\nexec {shlex.quote(sys.executable)} -B {shlex.quote(str(fixture))} "$@"\n')
        launcher.chmod(0o700)

        env = dict(os.environ, **self.fake_github())

        def update(failure):
            return subprocess.run([str(ROOT / "update.sh"), "--deployment-root", str(self.root)],
                                  cwd=self.root, env=env | {"UPDATE_TEST_APP_FAILURE": failure},
                                  capture_output=True, text=True, timeout=30)

        for failure, detail in (("unavailable", "No configured App"),
                                ("project-unauthorized", "requires write permission for contents"),
                                ("unauthorized", "requires write permission for pull_requests")):
            with self.subTest(failure=failure):
                result = update(failure)
                self.assertEqual(1, result.returncode, result.stdout)
                self.assertIn(detail, result.stderr)
                self.assertEqual(project_base, self.git(self.project_origin, "rev-parse", branch, bare=True))
                self.assertEqual(template_refs, self.git(self.source, "show-ref", "--heads"))
                self.assertFalse(self.pushes.exists())
                self.assertFalse(self.requests.exists())
        project_head = self.git(self.project, "rev-parse", "HEAD")
        self.assertNotEqual(project_base, project_head)
        self.assertEqual("Pending project override", self.git(self.project, "show", "HEAD:GOALS.md"))
        published = update("")
        self.assertEqual(0, published.returncode, published.stderr)
        self.assertEqual(project_head, self.git(self.project_origin, "rev-parse", branch, bare=True))
        self.assertEqual(["create"], self.requests.read_text().splitlines())
        template_branch = self.git(self.template, "branch", "--show-current")
        self.assertEqual([self.git(self.source, "rev-parse", template_branch), project_head],
                         self.pushes.read_text().splitlines())

    def fake_github(self):
        commands = self.area / "fake github bin"
        commands.mkdir()
        git = commands / "git"
        real_git = shlex.quote(shutil.which("git"))
        self.pushes = self.area / "pushes"
        template_header = base64.b64encode(b"x-access-token:synthetic-app-token").decode()
        project_header = base64.b64encode(b"x-access-token:synthetic-project-app-token").decode()
        git.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            'if [[ "${4-}" == remote && "${5-}" == get-url ]]; then\n'
            f'    if [[ "$3" == {shlex.quote(str(self.project))} ]]; then\n'
            '        echo https://github.com/milyin/project-workflow.git\n'
            '    else\n'
            '        echo https://github.com/milyin/hermes-kanban-workflow.git\n'
            '    fi\n'
            "    exit 0\nfi\n"
            'if [[ "${3-}" == push ]]; then\n'
            '    [[ "$GIT_ALLOW_PROTOCOL" == https ]]\n'
            '    case "$6" in\n'
            '        https://github.com/milyin/hermes-kanban-workflow.git)\n'
            f'            remote={shlex.quote(str(self.source))}\n'
            f'            [[ "$GH_TOKEN" == synthetic-app-token && "$GIT_CONFIG_PARAMETERS" == *{template_header}* ]] ;;\n'
            '        https://github.com/milyin/project-workflow.git)\n'
            f'            remote={shlex.quote(str(self.project_origin))}\n'
            f'            [[ "$GH_TOKEN" == synthetic-project-app-token && "$GIT_CONFIG_PARAMETERS" == *{project_header}* ]] ;;\n'
            '        *) exit 1 ;;\n'
            '    esac\n'
            '    [[ -z "${GITHUB_TOKEN-}" ]]\n'
            f'    GIT_ALLOW_PROTOCOL=file {real_git} "${{@:1:5}}" "$remote" "$7" >&2\n'
            f'    printf "%s\\n" "${{7%%:*}}" >> {shlex.quote(str(self.pushes))}\n'
            "    exit 0\nfi\n"
            f'exec {real_git} "$@"\n'
        )
        self.requests = self.area / "requests"
        (self.fixture_modules / "github_fixture.py").write_text(f"""
import json
import os
from pathlib import Path
import subprocess
from urllib.parse import parse_qs, urlsplit

import github_app

repository = "milyin/hermes-kanban-workflow"
project = "milyin/project-workflow"
log = Path({str(self.requests)!r})
record = log.with_name("draft.json")
failure = os.environ.get("UPDATE_TEST_APP_FAILURE")

def load_config(path):
    if failure == "unavailable":
        raise ValueError("No configured App")
    return {{"slug": "fixture-app", "repositories": [repository, project]}}

def api(path, bearer, payload=None, *, method=None):
    if path == "/app":
        assert bearer == "synthetic-jwt"
        return {{"slug": "fixture-app"}}
    if path == f"/repos/{{repository}}/installation":
        return {{"app_slug": "fixture-app", "id": 123}}
    if path == f"/repos/{{project}}/installation":
        return {{"app_slug": "fixture-app", "id": 456}}
    if path in {{"/app/installations/123/access_tokens", "/app/installations/456/access_tokens"}}:
        project_token = "/456/" in path
        assert payload["repositories"] == ["project-workflow" if project_token else "hermes-kanban-workflow"]
        expected = {{"contents": "write"}}
        if not project_token:
            expected["pull_requests"] = "write"
        assert payload["permissions"] == expected
        if project_token and failure == "project-unauthorized":
            expected["contents"] = "read"
        if not project_token and failure == "unauthorized":
            expected["pull_requests"] = "read"
        token = "synthetic-project-app-token" if project_token else "synthetic-app-token"
        return {{"token": token, "permissions": expected}}

    assert bearer == "synthetic-app-token"
    url = f"https://github.com/{{repository}}/pull/42"
    if payload is None:
        query = parse_qs(urlsplit(path).query)
        assert query["state"] == ["open"]
        if not record.exists():
            return []
        draft = json.loads(record.read_text())
        assert query["head"] == ["milyin:" + draft["head"]]
        assert query["base"] == [draft["base"]]
        sha = subprocess.check_output(
            ["git", "-C", {str(self.source)!r}, "rev-parse", draft["head"]], text=True,
        ).strip()
        return [{{"number": 42, "html_url": url, "body": draft["body"], "draft": draft["draft"],
                  "head": {{"ref": draft["head"], "sha": sha, "repo": {{"full_name": repository}}}},
                  "base": {{"ref": draft["base"]}}}}]
    if method == "PATCH":
        assert path == f"/repos/{{repository}}/pulls/42"
        draft = json.loads(record.read_text()) | payload
        action = "edit"
    else:
        assert path == f"/repos/{{repository}}/pulls" and payload["draft"] and not record.exists()
        draft = payload
        action = "create"
    record.write_text(json.dumps(draft))
    with log.open("a") as out:
        print(action, file=out)
    return {{"html_url": url}}

github_app.load_config = load_config
github_app.sign = lambda config: "synthetic-jwt"
github_app.api = api
""")
        git.chmod(0o700)
        gh_config = self.area / "operator-cli"
        gh_config.mkdir()
        (gh_config / "hosts.yml").write_text("github.com:\n  oauth_token: synthetic-saved-operator-token\n")
        return {"PATH": f"{commands}{os.pathsep}{os.environ['PATH']}",
                "GH_CONFIG_DIR": str(gh_config), "GH_TOKEN": "synthetic-operator-token",
                "GITHUB_TOKEN": "synthetic-inherited-token"}

    def test_update_help_and_removed_option(self):
        home = self.runtime(self.root)
        python = home / "workflow-venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        deploy(prepare(ROOT, home))
        for arguments, status, message in ((["--help"], 0, "usage:"),
                                           (["--create-pr"], 2, "unrecognized arguments"),
                                           (["--deployment-root"], 1, "requires a directory")):
            result = subprocess.run([str(ROOT / "update.sh"), *arguments], cwd=self.root,
                                    capture_output=True, text=True)
            self.assertEqual(status, result.returncode, result.stderr)
            self.assertIn(message, result.stdout + result.stderr)

    def test_forwards_explicit_command_opt_in_to_the_refresh_installer(self):
        self.runtime(self.root)
        self.next_release()
        command = "rsync -a ./reports/ reports.example.test:/srv/reports/"
        result = self.run_update(approve_command=command)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(["updated installer", "update", f"--approve-command={command}"], self.receipt.read_text().splitlines())

    def test_refuses_a_dirty_template(self):
        self.runtime(self.root)
        self.next_release()
        (self.template / "local-work").write_text("preserved")
        result = self.run_update()
        self.assertNotEqual(0, result.returncode)
        self.assertIn("has local changes", result.stderr)
        self.assertEqual(self.old, self.git(self.template, "rev-parse", "refs/remotes/origin/release"))
        self.assertEqual("preserved", (self.template / "local-work").read_text())
        self.assertFalse(self.receipt.exists())

    def test_replays_divergent_local_commits_and_preserves_original_upstream_after_push(self):
        self.runtime(self.root)
        (self.template / "local-addition").write_text("keep this local commit\n")
        self.git(self.template, "add", "local-addition")
        self.git(self.template, "commit", "-m", "Local development")
        local = self.git(self.template, "rev-parse", "HEAD")
        upstream = self.next_release()
        verifier = self.behavior_verifier({"local-addition": "keep this local commit"})
        result = self.run_update(verifier=verifier)
        self.assertEqual(0, result.returncode, result.stderr)
        branch = self.git(self.template, "branch", "--show-current")
        self.assertRegex(branch, r"^hermes-local/template-checkout-[a-f0-9]+$")
        self.assertEqual([upstream], self.git(self.template, "show", "-s", "--format=%P", "HEAD").split())
        self.assertIn(local, self.git(self.template, "for-each-ref", "--format=%(objectname)",
                                      "refs/hermes/field-service-snapshots").split())
        self.assertEqual("keep this local commit\n", (self.template / "local-addition").read_text())
        self.git(self.template, "push", "-u", "origin", branch)
        self.assertEqual(f"origin/{branch}", self.git(self.template, "rev-parse", "--abbrev-ref", "@{upstream}"))
        self.install_version("third installer")
        upstream = self.commit("Third upstream release")
        rerun = self.run_update(verifier=verifier)
        self.assertEqual(0, rerun.returncode, rerun.stderr)
        self.assertEqual(upstream, self.git(self.template, "rev-parse", "HEAD^"))
        saved = json.loads(self.git(self.template, "config", "--local", "--get", "hermes.templateUpstream"))
        self.assertEqual("refs/heads/release", saved["source"])
        self.assertEqual("third installer", self.receipt.read_text().splitlines()[0])

    def test_fast_forward_does_not_overwrite_an_ignored_file(self):
        self.runtime(self.root)
        (self.template / "ignored-settings").write_text("local settings")
        (self.source / "ignored-settings").write_text("published settings")
        self.git(self.source, "add", "-f", "ignored-settings")
        self.commit("Track the file formerly ignored")
        result = self.run_update()
        self.assertNotEqual(0, result.returncode)
        self.assertIn("could not switch to the staged workflow while preserving local files", result.stderr)
        self.assertEqual("local settings", (self.template / "ignored-settings").read_text())
        self.assertEqual(self.old, self.git(self.template, "rev-parse", "HEAD"))
        self.assertFalse(self.receipt.exists())

    def test_failed_refresh_does_not_capture_partial_copies_but_keeps_new_edits(self):
        runtime = self.runtime(self.root)
        (self.source / "managed-source").write_text("partially refreshed runtime\n")
        head = self.next_release()
        failed = self.run_update(install_status=23, partial_copy=True)
        self.assertEqual(23, failed.returncode, failed.stderr)
        self.assertEqual(head, self.git(self.template, "rev-parse", "HEAD"))
        self.assertEqual("updated installer", self.receipt.read_text().splitlines()[0])
        self.assertEqual(head, self.git(self.template, "rev-parse", "refs/hermes/runtime-update-pending"))
        self.assertEqual(self.old, self.git(self.template, "rev-parse", "refs/hermes/runtime-source"))
        self.assertEqual("partially refreshed runtime\n", (runtime / "managed-source").read_text())
        (runtime / "managed-extra").write_text("new operator edit while refresh was pending\n")
        verifier = self.behavior_verifier({"managed-extra": "new operator edit while refresh was pending"})
        retried = self.run_update(verifier=verifier)
        self.assertEqual(0, retried.returncode, retried.stderr)
        installed = self.git(self.template, "rev-parse", "HEAD")
        self.assertEqual(head, self.git(self.template, "rev-parse", "HEAD^1"))
        self.assertEqual("managed-extra", self.git(self.template, "diff", "--name-only", "HEAD^", "HEAD"))
        self.assertEqual("new operator edit while refresh was pending\n", (self.template / "managed-extra").read_text())
        self.assertEqual(["updated installer", "update"], self.receipt.read_text().splitlines())
        self.assertEqual(b"preserve local memory", (runtime / "memory").read_bytes())
        self.assertEqual(installed, self.git(self.template, "rev-parse", "refs/hermes/runtime-source"))
        self.assertEqual("", self.git(self.template, "for-each-ref", "refs/hermes/runtime-update-pending"))
        self.assertEqual(installed, self.receipt.with_suffix(".commit").read_text().strip())

    def test_runtime_edits_are_captured_before_upstream_then_merged_and_installed(self):
        runtime = self.runtime(self.root)
        (runtime / "managed-source").write_text("operator runtime adaptation\n")
        upstream = self.next_release()
        verifier = self.behavior_verifier({"managed-source": "operator runtime adaptation"})
        result = self.run_update(verifier=verifier)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("operator runtime adaptation\n", (self.template / "managed-source").read_text())
        self.assertEqual(upstream, self.git(self.template, "rev-parse", "HEAD^"))
        installed = self.git(self.template, "rev-parse", "HEAD")
        self.assertEqual(installed, self.receipt.with_suffix(".commit").read_text().strip())
        self.assertEqual(installed, self.git(self.template, "rev-parse", "refs/hermes/runtime-source"))
        self.assertEqual("", self.git(self.template, "for-each-ref", "refs/hermes/runtime-update-pending"))

    def test_installer_preflight_refuses_to_refresh_uncaptured_runtime_changes(self):
        runtime = self.runtime(self.root)
        (runtime / "managed-source").write_text("extra local edit\n")
        target = self.next_release()
        self.git(self.template, "fetch", "origin")
        self.git(self.template, "update-ref", "refs/hermes/runtime-source", self.old)
        self.git(self.template, "update-ref", "refs/hermes/runtime-update-pending", target)

        result = subprocess.run(
            [sys.executable, "-B", "-c",
             "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
             "from template_update import verify_runtime_capture; verify_runtime_capture(*map(Path, sys.argv[2:]))",
             str(self.template / "scripts"), str(self.template), str(runtime)],
            capture_output=True, text=True,
        )
        self.assertNotEqual(0, result.returncode)
        self.assertIn("uncaptured changes", result.stderr)
        self.assertFalse(self.receipt.exists())
        self.assertEqual("extra local edit\n", (runtime / "managed-source").read_text())

    def test_conflict_retry_with_project_rule_preserves_selected_installation_file(self):
        runtime = self.runtime(self.root)
        (runtime / "managed-source").write_text("operator runtime adaptation\n")
        (self.source / "managed-source").write_text("changed upstream\n")
        (self.source / "managed-extra").write_text("new related setting\n")
        upstream = self.commit("Change two managed sources upstream")
        result = self.run_update()
        self.assertNotEqual(0, result.returncode)
        self.assertIn("could not merge without dropping changes", result.stderr)
        self.assertIn("managed-source", result.stdout)
        self.assertFalse(self.receipt.exists())
        self.assertEqual("", self.git(self.template, "status", "--porcelain"))
        self.assertEqual("operator runtime adaptation\n", (runtime / "managed-source").read_text())
        snapshot = self.git(self.template, "for-each-ref", "--format=%(refname)",
                            "refs/hermes/field-service-snapshots").split()
        captured = next(ref for ref in snapshot if ref.endswith("/captured"))
        self.assertEqual("operator runtime adaptation", self.git(self.template, "show", captured + ":managed-source"))
        for _ in range(2):
            self.assertNotEqual(0, self.run_update().returncode)
            self.assertEqual(self.old, self.git(self.template, "rev-parse", "HEAD"))
            self.assertEqual("", self.git(self.template, "for-each-ref", "refs/hermes/runtime-source"))
        verifier = self.behavior_verifier({"managed-source": "operator runtime adaptation",
                                             "managed-extra": "new related setting"})
        resolved = self.run_update(keep_local=("managed-source",), verifier=verifier)
        self.assertEqual(0, resolved.returncode, resolved.stderr)
        self.assertEqual(upstream, self.git(self.template, "rev-parse", "HEAD^"))
        self.assertEqual("operator runtime adaptation\n", (self.template / "managed-source").read_text())
        self.assertEqual("new related setting\n", (self.template / "managed-extra").read_text())

    def test_merges_independent_edits_in_a_single_line(self):
        runtime = self.runtime(self.root)
        (runtime / "managed-source").write_text("operator baseline\n")
        (self.source / "managed-source").write_text("upstream revision\n")
        upstream = self.commit("Change the same line")
        result = self.run_update(verifier=self.behavior_verifier({"managed-source": "operator revision"}))
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(upstream, self.git(self.template, "rev-parse", "HEAD^"))
        self.assertEqual("operator revision\n", (self.template / "managed-source").read_text())
        self.assertTrue(self.receipt.exists())


if __name__ == "__main__":
    unittest.main()
