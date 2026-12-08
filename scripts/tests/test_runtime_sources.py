# Copyright (c) 2026

import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from runtime_packages import CODE_ROOT, RETIRED_BUILTINS, SKILL_ROOTS, managed_source, save_state
from runtime_sources import capture_runtime
from template_update import PENDING_REF, SOURCE_REF, verify_runtime_capture


def git(root, *args):
    result = subprocess.run(["git", "-C", str(root), "-c", "user.name=Tester", "-c", "user.email=test@example.test",
                             "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, text=True)
    return result.stdout.strip()


def write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class RuntimeSourcesTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.template = self.root / "template"
        self.template.mkdir()
        self.home = self.root / "deployment with spaces" / ".hermes-local"
        self.launcher = shlex.join([str(self.home / "workflow-venv/bin/python"), str(self.home / "kanban-workflow/kanban.py")])
        self.runtime_roles = "kanban-workflow/roles.py"
        self.staged_soul = "kanban-workflow/profiles/developer/SOUL.md"
        self.live_soul = "profiles/developer/SOUL.md"
        git(self.template, "init", "--template=", "--initial-branch=main")
        sources = {
            "workflow/roles.py": "old roles\n", "scripts/project.py": "project\n",
            "scripts/project_policy.py": "policy\n", "scripts/workprompts.py": "workprompts\n",
            "workflow/developer.md": "Run `@LAUNCHER@ prepare`.\n", "workflow/role_plugin.py": "plugin\n",
            "workflow/skills/developer/SKILL.md": "operator guidance\n", "README.md": "original README\n",
        }
        for name, content in sources.items():
            write(self.template, name, content)
        git(self.template, "add", ".")
        git(self.template, "commit", "-m", "Baseline")
        self.baseline = git(self.template, "rev-parse", "HEAD")
        for name in ("roles.py", "project.py", "project_policy.py", "workprompts.py"):
            source = "workflow" if name == "roles.py" else "scripts"
            write(self.home, f"kanban-workflow/{name}", sources[f"{source}/{name}"])
        for name in (self.staged_soul, self.live_soul):
            write(self.home, name, sources["workflow/developer.md"].replace("@LAUNCHER@", self.launcher))
        write(self.home, "kanban-workflow/profiles/developer/distribution.yaml", "name: developer\nversion: 1.0.0\n"
              "description: Runs Codex for Kanban development tasks.\ndistribution_owned:\n  - SOUL.md\n")
        write(self.home, "profiles/developer/skills/hermes-kanban-developer/SKILL.md",
              sources["workflow/skills/developer/SKILL.md"])
        for profile in ("coordinator", "architect"):
            write(self.home, f"profiles/{profile}/plugins/hermes-kanban-role/__init__.py", "plugin\n")

    def capture(self):
        return capture_runtime(self.template, self.home, self.baseline)

    def commit_baseline(self, files):
        for name, content in files.items():
            write(self.template, name, content)
        git(self.template, "add", ".")
        git(self.template, "commit", "-m", "Add managed sources")
        self.baseline = git(self.template, "rev-parse", "HEAD")

    def managed_layout(self, extra=()):
        files = {}
        for name in ("roles.py", "project.py", "project_policy.py", "workprompts.py"):
            flat = self.home / "kanban-workflow" / name
            canonical = CODE_ROOT / name
            (self.home / CODE_ROOT).mkdir(exist_ok=True)
            flat.rename(self.home / canonical)
            flat.symlink_to(Path("code") / name)
            files[canonical.as_posix()] = managed_source(canonical.as_posix())
        for relative in (SKILL_ROOTS["developer"] / "SKILL.md", *extra):
            files[relative.as_posix()] = managed_source(relative.as_posix())
        save_state(self.home, files, ())
        return files

    def test_unchanged_sources_and_host_state_return_baseline(self):
        for name in ("kanban-workflow/credentials/github-app.pem", "profiles/developer/memory.md",
                     "kanban/kanban.db", "kanban-workflow/default-codex-model", "obsolete.py"):
            write(self.home, name, "host state")
        self.assertEqual(self.baseline, self.capture())

    def test_newly_managed_launchers_do_not_require_previous_runtime_copies(self):
        self.commit_baseline({"env.sh": "operator shell\n", "scripts/hermes_dashboard.py": "dashboard\n"})
        files = self.managed_layout()
        self.assertEqual(self.baseline, self.capture())

        files[(CODE_ROOT / "env.sh").as_posix()] = "env.sh"
        save_state(self.home, files, ())
        with self.assertRaisesRegex(ValueError, "env.sh is missing"):
            self.capture()

    def test_retired_builtin_captures_local_edits_and_allows_refresh_retry(self):
        name, source = next(iter(RETIRED_BUILTINS.items()))
        self.commit_baseline({source: "old module\n"})
        canonical = CODE_ROOT / name
        files = self.managed_layout(extra=(canonical,))
        target = write(self.home, canonical, "old module\n")
        alias = self.home / CODE_ROOT.parent / name
        alias.symlink_to(Path("code") / name)
        self.assertEqual(self.baseline, self.capture())

        target.write_text("local module edit\n")
        captured = self.capture()
        self.assertEqual("local module edit", git(self.template, "show", f"{captured}:{source}"))
        with self.assertRaisesRegex(ValueError, "missing"):
            target.unlink()
            self.capture()

        alias.unlink()
        del files[canonical.as_posix()]
        save_state(self.home, files, ())
        git(self.template, "rm", "--", source)
        git(self.template, "commit", "-m", "Retire managed module")
        pending = git(self.template, "rev-parse", "HEAD")
        self.assertEqual(self.baseline, capture_runtime(self.template, self.home, self.baseline, also_installed=pending))

    def test_capture_is_allowlisted_and_does_not_change_refs_worktree_or_index(self):
        write(self.home, self.runtime_roles, "local scheduled role edit\n")
        write(self.home, "kanban-workflow/project_policy.py", "local policy helper edit\n")
        write(self.home, "kanban-workflow/credentials/github-app.pem", "private\n")
        write(self.template, "README.md", "user staged\n")
        git(self.template, "add", "README.md")
        write(self.template, "README.md", "user unstaged\n")
        write(self.template, "workflow/roles.py", "template worktree edit\n")
        index = (self.template / ".git/index").read_bytes()
        refs = git(self.template, "for-each-ref")
        revision = self.capture()
        self.assertEqual(self.baseline, git(self.template, "rev-parse", f"{revision}^"))
        self.assertEqual(self.baseline, git(self.template, "rev-parse", "HEAD"))
        self.assertEqual(index, (self.template / ".git/index").read_bytes())
        self.assertEqual(refs, git(self.template, "for-each-ref"))
        self.assertEqual("user unstaged\n", (self.template / "README.md").read_text())
        self.assertEqual("template worktree edit\n", (self.template / "workflow/roles.py").read_text())
        names = git(self.template, "diff-tree", "--no-commit-id", "--name-only", "-r", revision).splitlines()
        self.assertEqual(["scripts/project_policy.py", "workflow/roles.py"], names)
        self.assertEqual("local scheduled role edit", git(self.template, "show", f"{revision}:workflow/roles.py"))

    def test_soul_skill_and_plugin_backmap_and_remove_host_launcher(self):
        write(self.home, self.live_soul, f"Edit. Run `{self.launcher} connect`.\n")
        write(self.home, "profiles/developer/skills/hermes-kanban-developer/SKILL.md", "new guidance\n")
        write(self.home, "profiles/custom-planning/plugins/hermes-kanban-role/__init__.py", "new plugin\n")
        revision = self.capture()
        self.assertEqual("Edit. Run `@LAUNCHER@ connect`.", git(self.template, "show", f"{revision}:workflow/developer.md"))
        self.assertEqual("new guidance", git(self.template, "show", f"{revision}:workflow/skills/developer/SKILL.md"))
        self.assertEqual("new plugin", git(self.template, "show", f"{revision}:workflow/role_plugin.py"))
        write(self.home, "profiles/coordinator/plugins/hermes-kanban-role/__init__.py", "another plugin edit\n")
        with self.assertRaisesRegex(ValueError, "copies of workflow/role_plugin.py differ"):
            self.capture()

    def test_plain_prompt_is_backported_verbatim(self):
        name = "workflow/developer.md"
        self.commit_baseline({name: 'Run `"$HERMES_KANBAN_HOME/bin/launcher" prepare`.\n'})
        prompt = (self.template / name).read_bytes()
        (self.home / self.live_soul).write_bytes(prompt)
        self.assertEqual(self.baseline, self.capture())

        edited = prompt + f"An example: `{self.launcher} prepare`.\r\n".encode()
        (self.home / self.live_soul).write_bytes(edited)
        captured = self.capture()
        result = subprocess.check_output(["git", "-C", str(self.template), "show", f"{captured}:{name}"])
        self.assertEqual(edited, result)

    def test_pre_refresh_check_does_not_recapture_staged_soul_after_a_live_edit(self):
        write(self.home, self.live_soul, f"Local guidance. Run `{self.launcher} prepare`.\n")
        captured = self.capture()
        self.assertNotEqual(self.baseline, captured)
        self.assertEqual("Local guidance. Run `@LAUNCHER@ prepare`.",
                         git(self.template, "show", f"{captured}:workflow/developer.md"))
        git(self.template, "update-ref", SOURCE_REF, captured)
        git(self.template, "update-ref", PENDING_REF, captured)

        verify_runtime_capture(self.template, self.home)
        self.assertEqual(f"Run `{self.launcher} prepare`.\n", (self.home / self.staged_soul).read_text())

        write(self.home, self.live_soul, "Another live edit during the update.\n")
        with self.assertRaisesRegex(ValueError, "uncaptured changes"):
            verify_runtime_capture(self.template, self.home)

    def test_missing_and_linked_managed_files_require_reconciliation(self):
        path = self.home / self.runtime_roles
        path.unlink()
        with self.assertRaisesRegex(ValueError, "roles.py is missing"):
            self.capture()
        target = write(self.root, "elsewhere", "unrelated private data\n")
        path.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "Compatibility alias .*roles.py must point to code/roles.py"):
            self.capture()
        path.unlink()
        os.link(target, path)
        with self.assertRaisesRegex(ValueError, "regular managed runtime file"):
            self.capture()

    def test_partial_refresh_recognizes_both_template_revisions_and_retains_operator_edits(self):
        write(self.template, "workflow/roles.py", "updated roles\n")
        prompt = 'Updated `"$HERMES_KANBAN_HOME/bin/launcher" prepare`.\n'
        write(self.template, "workflow/developer.md", prompt)
        git(self.template, "add", "workflow")
        git(self.template, "commit", "-m", "Attempted refresh")
        attempted = git(self.template, "rev-parse", "HEAD")
        write(self.home, self.runtime_roles, "updated roles\n")
        self.assertEqual(self.baseline, capture_runtime(self.template, self.home, self.baseline, also_installed=attempted))
        write(self.home, self.live_soul, prompt)
        self.assertEqual(self.baseline, capture_runtime(self.template, self.home, self.baseline, also_installed=attempted))
        write(self.home, self.live_soul, f"Local `{self.launcher} prepare`.\n")
        revision = capture_runtime(self.template, self.home, self.baseline, also_installed=attempted)
        self.assertEqual(self.baseline, git(self.template, "rev-parse", f"{revision}^"))
        self.assertEqual("workflow/developer.md", git(self.template, "diff-tree", "--no-commit-id", "--name-only", "-r", revision))

    def test_legacy_migration_captures_skill_additions_without_deleting_uninstalled_auxiliaries(self):
        self.commit_baseline({"workflow/skills/developer/bin/upstream.sh": "upstream helper\n"})
        write(self.home, self.runtime_roles, "legacy edit\n")
        write(self.home, "kanban-workflow/local.py", "unmanaged source\n")
        path = write(self.home, SKILL_ROOTS["developer"] / "nested/run.sh", "new helper\n")
        path.chmod(0o700)
        revision = self.capture()
        names = git(self.template, "diff-tree", "--name-status", "--no-commit-id", "-r", revision).splitlines()
        self.assertEqual(["M\tworkflow/roles.py", "A\tworkflow/skills/developer/nested/run.sh"], names)
        self.assertIn("100755 blob", git(self.template, "ls-tree", revision, "workflow/skills/developer/nested/run.sh"))

    def test_complete_managed_trees_capture_edits_additions_modes_and_owned_deletions(self):
        self.commit_baseline({"workflow/code/obsolete.py": "old\n", "workflow/code/mode.sh": "helper\n",
                              "workflow/skills/developer/old.txt": "old skill reference\n"})
        obsolete = CODE_ROOT / "obsolete.py"
        reference = SKILL_ROOTS["developer"] / "old.txt"
        mode = CODE_ROOT / "mode.sh"
        for relative, content in ((obsolete, "old\n"), (reference, "old skill reference\n"), (mode, "helper\n")):
            write(self.home, relative, content)
        self.managed_layout((obsolete, reference, mode))
        (self.home / obsolete).unlink()
        (self.home / reference).unlink()
        (self.home / mode).chmod(0o700)
        binary = write(self.home, CODE_ROOT / "nested/data", "")
        binary.write_bytes(b"old\r\n\x00\xff")
        write(self.home, CODE_ROOT / "roles.py", "shared built-in edit\n").chmod(0o700)
        write(self.home, CODE_ROOT / "__pycache__/data.py", "generated\n")
        write(self.home, SKILL_ROOTS["developer"] / "generated.pyc", "generated\n")
        revision = self.capture()
        names = git(self.template, "diff-tree", "--name-status", "--no-commit-id", "-r", revision).splitlines()
        self.assertEqual(["M\tworkflow/code/mode.sh", "A\tworkflow/code/nested/data", "D\tworkflow/code/obsolete.py",
                          "M\tworkflow/roles.py", "D\tworkflow/skills/developer/old.txt"], names)
        self.assertIn("100755 blob", git(self.template, "ls-tree", revision, "workflow/code/mode.sh"))
        self.assertIn("100755 blob", git(self.template, "ls-tree", revision, "workflow/roles.py"))
        self.assertEqual(binary.read_bytes(), subprocess.check_output(
            ["git", "-C", str(self.template), "show", f"{revision}:workflow/code/nested/data"],
        ))

    def test_compatibility_alias_and_required_skill_cannot_be_replaced_silently(self):
        self.managed_layout()
        alias = self.home / self.runtime_roles
        alias.unlink()
        alias.symlink_to("elsewhere")
        with self.assertRaisesRegex(ValueError, "Compatibility alias .* must point to code/roles.py"):
            self.capture()
        alias.unlink()
        alias.write_text("unknown flat edit")
        with self.assertRaisesRegex(ValueError, "Compatibility alias .* was replaced by a file"):
            self.capture()
        alias.unlink()
        alias.symlink_to("code/roles.py")
        (self.home / SKILL_ROOTS["developer"] / "SKILL.md").unlink()
        with self.assertRaisesRegex(ValueError, "SKILL.md is missing"):
            self.capture()

    def test_retired_architect_skill_still_captures_edits_and_allows_refresh_retry(self):
        source = "workflow/skills/architect/SKILL.md"
        reference = "workflow/skills/architect/reference.md"
        self.commit_baseline({source: "old skill\n", reference: "old reference\n"})
        root = SKILL_ROOTS["architect"]
        installed = write(self.home, root / "SKILL.md", "old skill\n")
        installed_ref = write(self.home, root / "reference.md", "old reference\n")
        self.managed_layout((root / "SKILL.md", root / "reference.md"))
        self.assertEqual(self.baseline, self.capture())

        installed.write_text("local edit\n")
        captured = self.capture()
        self.assertEqual("local edit", git(self.template, "show", f"{captured}:{source}"))
        git(self.template, "rm", "--", source)
        git(self.template, "commit", "-m", "Retire the Architect skill")
        retired = git(self.template, "rev-parse", "HEAD")
        installed.unlink()
        installed_ref.unlink()
        self.assertEqual(self.baseline, capture_runtime(self.template, self.home, self.baseline, also_installed=retired))
        write(self.home, root / "operator.txt", "keep local\n")
        self.assertEqual(retired, capture_runtime(self.template, self.home, retired))

    def test_partial_tree_refresh_ignores_attempted_additions_and_deletions(self):
        self.commit_baseline({"workflow/code/old.py": "previous\n", "workflow/code/other.py": "other\n"})
        old, other = (CODE_ROOT / name for name in ("old.py", "other.py"))
        write(self.home, old, "previous\n")
        write(self.home, other, "other\n")
        files = self.managed_layout((old, other))
        (self.template / "workflow/code/old.py").unlink()
        write(self.template, "workflow/code/new.py", "from upstream\n")
        git(self.template, "add", "-A")
        git(self.template, "commit", "-m", "Attempted refresh")
        attempted = git(self.template, "rev-parse", "HEAD")
        added = CODE_ROOT / "new.py"
        save_state(self.home, files, (), pending_files={**files, added.as_posix(): managed_source(added.as_posix())})
        self.assertEqual(self.baseline, capture_runtime(self.template, self.home, self.baseline, also_installed=attempted))
        (self.home / old).unlink()
        write(self.home, added, "from upstream\n")
        self.assertEqual(self.baseline, capture_runtime(self.template, self.home, self.baseline, also_installed=attempted))
        (self.home / other).unlink()
        revision = capture_runtime(self.template, self.home, self.baseline, also_installed=attempted)
        self.assertEqual("D\tworkflow/code/other.py", git(self.template, "diff-tree", "--name-status", "--no-commit-id", "-r", revision))

    def test_managed_nesting_rejects_directory_symlinks(self):
        self.managed_layout()
        outside = self.root / "unrelated"
        outside.mkdir()
        (self.home / CODE_ROOT / "nested").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Could not safely read the managed runtime path nested"):
            self.capture()

    def test_unowned_directories_are_not_captured(self):
        write(self.home, CODE_ROOT / "unowned.py", "unrelated\n")
        with self.assertRaisesRegex(ValueError, "managed code directory .* occupied without installer ownership"):
            self.capture()
        (self.home / CODE_ROOT / "unowned.py").unlink()
        (self.home / CODE_ROOT).rmdir()
        (self.home / self.staged_soul).unlink()
        with self.assertRaisesRegex(ValueError, "managed skill directory .* occupied without installer ownership"):
            self.capture()

    def test_generated_drift_does_not_become_a_source_edit(self):
        write(self.template, "workflow/kanban.py", "installer\n")
        git(self.template, "add", "workflow/kanban.py")
        git(self.template, "commit", "-m", "Baseline includes installer")
        self.baseline = git(self.template, "rev-parse", "HEAD")
        write(self.home, "kanban-workflow/profiles/developer/distribution.yaml", "operator edits\n")
        with self.assertRaisesRegex(ValueError, "Generated runtime file .*distribution.yaml has changed"):
            self.capture()
