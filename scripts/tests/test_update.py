# Copyright (c) 2026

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

    def git(self, directory, *args):
        return subprocess.check_output(
            ["git", "-C", str(directory), "-c", "user.name=Update Test",
             "-c", "user.email=update@example.invalid", "-c", "commit.gpgsign=false",
             "-c", "core.hooksPath=/dev/null", *args],
            stderr=subprocess.DEVNULL, text=True,
        ).strip()

    def commit(self, title):
        self.git(self.source, "add", "-A")
        self.git(self.source, "commit", "-m", title)
        return self.git(self.source, "rev-parse", "HEAD")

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

    def run_update(self, *, downstream=True, publish=False, install_status=None, partial_copy=False, keep_local=(), approve_command=None):
        env = dict(os.environ, UPDATE_TEST_RECEIPT=str(self.receipt))
        if install_status is not None:
            env["UPDATE_TEST_INSTALL_STATUS"] = str(install_status)
        if partial_copy:
            env["UPDATE_TEST_PARTIAL_COPY"] = "1"
        return subprocess.run(
            [sys.executable, "-B", "-c",
             "import json, sys; sys.path[:0] = [*sys.argv[1:3], sys.argv[8]]; from template_update import update; "
             "describe = (lambda *args: ('Describe change', 'Observed runtime edit')) if sys.argv[6] == '1' else None; "
             "raise SystemExit(update(*sys.argv[3:5], downstream=sys.argv[5] == '1', describe=describe, "
             "keep_local=json.loads(sys.argv[7]), approve_command=json.loads(sys.argv[9]), on_conflict=lambda result: print(result.paths)))",
             str(self.fixture_modules), str(ROOT / "scripts"), str(self.template), str(self.root),
             str(int(downstream)), str(int(publish)), json.dumps(keep_local), str(ROOT / "workflow"),
             json.dumps(approve_command)],
            cwd=self.area, env=env, capture_output=True, text=True,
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
            self.assertEqual(upstream, self.git(self.template, "rev-parse", "HEAD^2"))
            self.assertFalse(self.receipt.exists())
            again = self.run_update(downstream=False, publish=True)
            self.assertEqual(0, again.returncode, again.stderr)
        self.assertEqual(["create"], self.requests.read_text().splitlines())
        applied = self.run_update()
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

        installed = self.run_update(keep_local=("managed-source",))
        self.assertEqual(0, installed.returncode, installed.stderr)
        self.assertTrue(self.receipt.exists())
        self.assertEqual("upstream baseline\n", (self.template / "managed-source").read_text())

    def test_upstream_pr_omits_files_reserved_for_the_installation(self):
        runtime = self.runtime(self.root)
        (runtime / "managed-source").write_text("only for this installation\n")
        (runtime / "managed-extra").write_text("shared workflow change\n")
        (self.source / "managed-source").write_text("new upstream source\n")
        upstream = self.commit("Update installation-specific source")
        with patch.dict(os.environ, self.fake_github()):
            result = self.run_update(publish=True, keep_local=("managed-source",))
            self.assertEqual(0, result.returncode, result.stderr)
            repeated = self.run_update(publish=True, keep_local=("managed-source",))
            self.assertEqual(0, repeated.returncode, repeated.stderr)
            self.assertEqual(["create"], self.requests.read_text().splitlines())
        branch = self.git(self.template, "branch", "--show-current")
        self.assertEqual("only for this installation", self.git(self.template, "show", "HEAD:managed-source"))
        self.assertEqual("managed-extra", self.git(self.source, "diff", "--name-only", upstream, branch))
        self.assertEqual(upstream, self.git(self.source, "rev-parse", branch + "^"))

    def fake_github(self):
        commands = self.area / "fake github bin"
        commands.mkdir()
        git = commands / "git"
        git.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "${4-}" == remote && "${5-}" == get-url ]]; then\n'
            "    printf '%s\\n' 'https://github.com/milyin/hermes-kanban-workflow.git'\n"
            "    exit 0\nfi\n"
            f'exec {shlex.quote(shutil.which("git"))} "$@"\n'
        )
        self.requests = self.area / "requests"
        gh = commands / "gh"
        gh.write_text("""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import subprocess
import sys

log = Path(os.environ["UPDATE_TEST_GITHUB_REQUESTS"])
body = log.with_name("body")
args = sys.argv[2:]
url = "https://github.com/milyin/hermes-kanban-workflow/pull/42"
if args[0] == "list":
    if not body.exists():
        print("[]")
    else:
        print(json.dumps([{"url": url, "headRefName": args[args.index("--head") + 1],
                           "baseRefName": args[args.index("--base") + 1], "isCrossRepository": False,
                           "headRefOid": subprocess.check_output(
                               ["git", "rev-parse", "refs/remotes/origin/" + args[args.index("--head") + 1]],
                               text=True).strip(),
                           "body": body.read_text()}]))
else:
    with log.open("a") as out:
        print(args[0], file=out)
    body.write_text(sys.stdin.read())
    print(url)
""")
        git.chmod(0o700)
        gh.chmod(0o700)
        return {"PATH": f"{commands}{os.pathsep}{os.environ['PATH']}",
                "UPDATE_TEST_GITHUB_REQUESTS": str(self.requests)}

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

    def test_merges_divergent_local_commits_and_preserves_original_upstream_after_push(self):
        self.runtime(self.root)
        (self.template / "local-addition").write_text("keep this local commit\n")
        self.git(self.template, "add", "local-addition")
        self.git(self.template, "commit", "-m", "Local development")
        local = self.git(self.template, "rev-parse", "HEAD")
        upstream = self.next_release()
        result = self.run_update()
        self.assertEqual(0, result.returncode, result.stderr)
        branch = self.git(self.template, "branch", "--show-current")
        self.assertRegex(branch, r"^hermes-local/template-checkout-[a-f0-9]+$")
        self.assertEqual([local, upstream], self.git(self.template, "show", "-s", "--format=%P", "HEAD").split())
        self.assertEqual("keep this local commit\n", (self.template / "local-addition").read_text())
        self.git(self.template, "push", "-u", "origin", branch)
        self.assertEqual(f"origin/{branch}", self.git(self.template, "rev-parse", "--abbrev-ref", "@{upstream}"))
        self.install_version("third installer")
        upstream = self.commit("Third upstream release")
        rerun = self.run_update()
        self.assertEqual(0, rerun.returncode, rerun.stderr)
        self.assertEqual(upstream, self.git(self.template, "rev-parse", "HEAD^2"))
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
        self.assertIn("could not merge the template while preserving local files", result.stderr)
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
        retried = self.run_update()
        self.assertEqual(0, retried.returncode, retried.stderr)
        installed = self.git(self.template, "rev-parse", "HEAD")
        self.assertEqual(head, self.git(self.template, "rev-parse", "HEAD^1"))
        self.assertEqual("managed-extra", self.git(self.template, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD^2"))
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
        result = self.run_update()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("operator runtime adaptation\n", (self.template / "managed-source").read_text())
        self.assertEqual(upstream, self.git(self.template, "rev-parse", "HEAD^2"))
        self.assertEqual(self.old, self.git(self.template, "rev-parse", "HEAD^1^"))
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
        captured = self.git(self.template, "rev-parse", "refs/hermes/runtime-source")
        for _ in range(2):
            self.assertNotEqual(0, self.run_update().returncode)
            self.assertEqual(captured, self.git(self.template, "rev-parse", "HEAD"))
        resolved = self.run_update(keep_local=("managed-source",))
        self.assertEqual(0, resolved.returncode, resolved.stderr)
        self.assertEqual(upstream, self.git(self.template, "rev-parse", "HEAD^2"))
        self.assertEqual("operator runtime adaptation\n", (self.template / "managed-source").read_text())
        self.assertEqual("new related setting\n", (self.template / "managed-extra").read_text())

    def test_merges_independent_edits_in_a_single_line(self):
        runtime = self.runtime(self.root)
        (runtime / "managed-source").write_text("operator baseline\n")
        (self.source / "managed-source").write_text("upstream revision\n")
        upstream = self.commit("Change the same line")
        result = self.run_update()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(upstream, self.git(self.template, "rev-parse", "HEAD^2"))
        self.assertEqual("operator revision\n", (self.template / "managed-source").read_text())
        self.assertTrue(self.receipt.exists())


if __name__ == "__main__":
    unittest.main()
