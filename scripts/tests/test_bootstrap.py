# Copyright (c) 2026

import errno
import json
import os
from pathlib import Path
import pty
import select
import signal
import subprocess
import tempfile
import time
import unittest


BOOTSTRAP = Path(__file__).resolve().parents[2] / "bootstrap.sh"
ORIGIN = "https://github.com/milyin/hermes-kanban-workflow.git"
OLD_ORIGIN = "git@github.com:milyin/HERMES_KANBAN_TEMPLATE.git"
CURRENT = "main"
ALTERNATE = "project-aware-kanban"
TEMPLATE = ".hermes-local/kanban-workflow/source"
LEGACY_TEMPLATE = ".hermes-kanban-workflow"
OLD_TEMPLATE = "HERMES_KANBAN_TEMPLATE"


def run_piped_bootstrap(directory, env, args, answers):
    return run_terminal_command(directory, env, 'set -o pipefail; cat "$BOOTSTRAP_SCRIPT" | bash -s -- "$@"',
                                args, answers)


def run_terminal_command(directory, env, command, args, answers):
    child, terminal = pty.fork()
    if child == 0:
        os.chdir(directory)
        os.execvpe("bash", ["bash", "-c", command, "terminal-test", *map(str, args)], env)
    output = bytearray()
    responses = iter(answers)
    answer = next(responses, None)
    matched = 0
    deadline = time.monotonic() + 15
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([terminal], [], [], max(0, deadline - time.monotonic()))
            if not ready:
                break
            try:
                data = os.read(terminal, 4096)
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
                break
            if not data:
                break
            output.extend(data)
            if answer is not None:
                marker, response = answer
                position = output.find(marker.encode(), matched)
                if position >= 0:
                    matched = position + len(marker)
                    if callable(response):
                        response = response()
                    os.write(terminal, response if isinstance(response, bytes) else f"{response}\n".encode())
                    answer = next(responses, None)
        if time.monotonic() >= deadline:
            try:
                os.killpg(child, signal.SIGKILL)
            except ProcessLookupError:
                pass
    finally:
        os.close(terminal)
        _, status = os.waitpid(child, 0)
    return os.waitstatus_to_exitcode(status), output.decode(errors="replace")


class BootstrapTest(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.area = Path(area.name).resolve()
        self.remote = self.area / "remote"
        self.remote.mkdir()
        self.receipt = self.area / "receipt"
        self.update_receipt = self.area / "update-receipt"
        self.env = {
            **os.environ,
            "BOOTSTRAP_SCRIPT": str(BOOTSTRAP),
            "BOOTSTRAP_RECEIPT": str(self.receipt),
            "BOOTSTRAP_UPDATE_RECEIPT": str(self.update_receipt),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{self.remote.as_uri()}.insteadOf",
            "GIT_CONFIG_VALUE_0": ORIGIN,
            "GIT_TERMINAL_PROMPT": "1",
        }
        self.git(self.remote, "init", "-b", CURRENT)
        (self.remote / "install.sh").write_text(
            "#!/usr/bin/env bash\nset -eu\n"
            "if [[ ${1:-} == --non-interactive ]]; then\n"
            "    [[ ! -t 0 ]]\n"
            "    if read -r unexpected; then exit 1; fi\n"
            "else\n"
            "    [[ -t 0 ]]\n"
            "fi\n"
            "printf '%s\\n' \"$PWD\" \"$HERMES_INSTALL_PARENT\" \"$GIT_TERMINAL_PROMPT\" \"$@\" > \"$BOOTSTRAP_RECEIPT\"\n"
        )
        (self.remote / "update.sh").write_text(
            '#!/usr/bin/env bash\nset -eu\n'
            'printf "%s\\n" "$GIT_TERMINAL_PROMPT" "$@" > "$BOOTSTRAP_UPDATE_RECEIPT"\n'
            'exit "${BOOTSTRAP_UPDATE_STATUS:-0}"\n'
        )
        (self.remote / ".gitignore").write_text("/.hermes-local/\n")
        (self.remote / "version").write_text("first\n")
        self.commit("First release")
        self.git(self.remote, "branch", ALTERNATE)

    def git(self, checkout, *args):
        return subprocess.check_output(
            ["git", "-C", str(checkout), "-c", "user.name=Bootstrap Test",
             "-c", "user.email=bootstrap@example.invalid", *args],
            env=self.env, text=True, stderr=subprocess.DEVNULL,
        ).strip()

    def commit(self, message):
        self.git(self.remote, "add", "-A")
        self.git(self.remote, "commit", "-m", message)

    def run_bootstrap(self, *args, parent_input=None):
        responses = (parent_input if isinstance(parent_input, list) else
                     [] if parent_input is None else [parent_input])
        return run_piped_bootstrap(self.area, self.env, args,
                                   [("Installation directory > ", response) for response in responses])

    def test_pipe_prompts_and_hands_interactive_terminal_to_selected_parent(self):
        parent = self.area / "a new parent"
        alternate = self.area / "cdpath"
        (alternate / parent.name).mkdir(parents=True)
        self.env["CDPATH"] = str(alternate)
        code, output = self.run_bootstrap(parent_input=parent.name)
        self.assertEqual(code, 0, output)
        self.assertIn("The directory you choose will be the root of this local Hermes instance.", output)
        self.assertIn(".hermes-local/ directory stores the runtime and state", output)
        self.assertIn("The shared workflow is installed inside .hermes-local/.", output)
        self.assertIn("The project workflow supplies repository settings, role prompts, and memory in .hermes-kanban-project-workflow/", output)
        self.assertIn("Hermes creates a scratch directory for each card", output)
        self.assertIn("press Enter to start with local Git", output)
        self.assertIn(f"absolute path or a path relative to {self.area}", output)
        self.assertIn(f"Using {parent} as the local Hermes instance root.", output)
        self.assertNotIn(f"Using {self.area} as the local Hermes instance root.", output)
        checkout = parent / TEMPLATE
        self.assertEqual(self.git(checkout, "branch", "--show-current"), CURRENT)
        self.assertEqual(self.git(checkout, "config", "remote.origin.url"), ORIGIN)
        self.assertEqual(self.receipt.read_text().splitlines(), [str(parent), str(parent), "1"])
        self.assertFalse(list(parent.glob(".hermes-template.*")))

    def test_non_interactive_bootstrap_forwards_copilot_profile_with_closed_stdin(self):
        parent = self.area / "unattended"
        result = subprocess.run(
            ["bash", str(BOOTSTRAP), "--parent", str(parent), "--non-interactive",
             "--workflow-repo", "", "--copilot-worker", "reviewer"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, env=self.env,
            start_new_session=True, timeout=15,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual([str(parent), str(parent), "0", "--non-interactive", "--workflow-repo", "",
                          "--copilot-worker", "reviewer"], self.receipt.read_text().splitlines())

    def test_explicit_parent_rejects_the_real_home_and_its_aliases_before_terminal_access(self):
        home = Path.home()
        alias = self.area / "home alias"
        alias.symlink_to(home, target_is_directory=True)
        for value in ("~", "~//", f"{home}/missing-bootstrap-parent/..", str(alias)):
            with self.subTest(value=value):
                result = subprocess.run(
                    ["bash", "-s", "--", "--parent", value], input=BOOTSTRAP.read_bytes(),
                    capture_output=True, env=self.env, start_new_session=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"The installation directory cannot be your home directory.", result.stderr)
                self.assertFalse(self.receipt.exists())

    def test_interactive_home_selection_reprompts_and_accepts_a_home_subfolder(self):
        fake_home = self.area / "fixture-home"
        fake_home.mkdir()
        alias = self.area / "home alias"
        alias.symlink_to(fake_home, target_is_directory=True)
        # Override home discovery only in the child Python process so this
        # regression test cannot write to the account's real home.
        site = self.area / "python-fixture"
        site.mkdir()
        (site / "sitecustomize.py").write_text(
            "import os\nfrom pathlib import Path\n"
            "Path.home = classmethod(lambda cls: cls(os.environ['BOOTSTRAP_FIXTURE_HOME']))\n"
        )
        self.env.update(PYTHONPATH=str(site), BOOTSTRAP_FIXTURE_HOME=str(fake_home))
        code, output = self.run_bootstrap(parent_input=[str(alias), "~/hermes-install"])
        self.assertEqual(code, 0, output)
        self.assertIn("The installation directory cannot be your home directory.", output)
        self.assertEqual(output.count("Installation directory > "), 2)
        chosen = fake_home / "hermes-install"
        self.assertEqual(self.receipt.read_text().splitlines()[:2], [str(chosen), str(chosen)])
        self.assertFalse((fake_home / TEMPLATE).exists())

    def test_interactive_directory_reprompts_after_invalid_input_and_occupied_path(self):
        occupied = self.area / "occupied"
        occupied.write_text("Keep this file.\n")
        outside = self.area / "outside-runtime"
        outside.mkdir()
        linked = self.area / "linked-runtime"
        linked.mkdir()
        (linked / ".hermes-local").symlink_to(outside, target_is_directory=True)
        code, output = self.run_bootstrap(parent_input=[
            "", b"invalid-\xd1-directory\n", "~another-user", occupied.name, linked.name, "valid-install",
        ])
        self.assertEqual(0, code, output)
        self.assertIn("Enter an installation directory.", output)
        self.assertIn("Could not read the installation directory.", output)
        self.assertIn("Use ~/ for your home directory", output)
        self.assertIn("Could not prepare the installation directory.", output)
        self.assertIn("The Hermes runtime must use regular directories.", output)
        self.assertEqual(6, output.count("Installation directory > "))
        self.assertEqual("Keep this file.\n", occupied.read_text())
        self.assertEqual([], list(outside.iterdir()))
        self.assertEqual(str(self.area / "valid-install"), self.receipt.read_text().splitlines()[0])

    def test_interactive_directory_reprompts_when_parent_or_runtime_is_unwritable(self):
        parent = self.area / "unwritable-parent"
        parent.mkdir(mode=0o555)
        self.addCleanup(parent.chmod, 0o755)
        if os.access(parent, os.W_OK):
            self.skipTest("requires an account that respects directory write permissions")
        another_parent = self.area / "unwritable-runtime"
        another_parent.mkdir()
        runtime = another_parent / ".hermes-local"
        runtime.mkdir(mode=0o555)
        self.addCleanup(runtime.chmod, 0o755)

        code, output = self.run_bootstrap("--non-interactive", "--parent", parent)
        self.assertEqual(1, code, output)
        self.assertIn("Choose a writable directory.", output)
        self.assertNotIn("Installation directory > ", output)
        self.assertFalse(self.receipt.exists())

        code, output = self.run_bootstrap(parent_input=[parent.name, another_parent.name, "valid-install"])
        self.assertEqual(0, code, output)
        self.assertIn("Could not prepare the installation directory.", output)
        self.assertIn("Could not prepare the Hermes runtime.", output)
        self.assertEqual(3, output.count("Installation directory > "))
        self.assertNotIn(f"Using {parent} as", output)
        self.assertNotIn(f"Using {another_parent} as", output)
        self.assertEqual(str(self.area / "valid-install"), self.receipt.read_text().splitlines()[0])

    def test_reuses_original_checkout_and_refuses_uncommitted_source_edits(self):
        parent = self.area / "existing"
        code, output = self.run_bootstrap("--parent", parent)
        self.assertEqual(code, 0, output)
        checkout = parent / TEMPLATE
        state = checkout / ".hermes-local"
        state.mkdir()
        (state / "memory").write_bytes(b"existing state")
        (self.remote / "version").write_text("second\n")
        self.commit("Second release")
        code, output = self.run_bootstrap("--parent", parent)
        self.assertEqual(code, 0, output)
        self.assertEqual((checkout / "version").read_text(), "first\n")
        self.assertEqual((state / "memory").read_bytes(), b"existing state")

        self.receipt.unlink()
        (checkout / "version").write_text("local change\n")
        code, output = self.run_bootstrap("--parent", parent)
        self.assertNotEqual(code, 0, output)
        self.assertIn("local changes", output)
        self.assertEqual((checkout / "version").read_text(), "local change\n")
        self.assertFalse(self.receipt.exists())

    def bind_project(self, parent, *, manifest=False):
        settings = parent / ".hermes-local" / "kanban-workflow"
        settings.mkdir(parents=True, exist_ok=True)
        (settings / "workprompts-root").write_text(f"{parent}/.hermes-kanban-project-workflow\n")
        (settings / "kanban.py").touch()
        return settings

    def test_existing_managed_branch_is_reused_without_fetching(self):
        parent = self.area / "completed managed deployment"
        code, output = self.run_bootstrap("--parent", parent)
        self.assertEqual(0, code, output)
        self.assertFalse(self.update_receipt.exists())
        self.bind_project(parent, manifest=True)
        checkout = parent / TEMPLATE
        branch = "hermes-local/completed-managed-deployment"
        self.git(checkout, "switch", "-c", branch)
        self.git(checkout, "commit", "--allow-empty", "-m", "Preserve local workflow edits")
        head = self.git(checkout, "rev-parse", "HEAD")
        self.git(checkout, "config", f"branch.{branch}.remote", "origin")
        self.git(checkout, "config", f"branch.{branch}.merge", "refs/heads/main")
        self.git(checkout, "config", "hermes.templateUpstream", json.dumps({
            "remote": "origin", "source": f"refs/heads/{CURRENT}",
            "tracking": f"refs/remotes/origin/{CURRENT}", "branch": branch,
        }))

        self.receipt.unlink()
        code, output = self.run_bootstrap("--parent", parent)
        self.assertEqual(0, code, output)
        self.assertFalse(self.update_receipt.exists())
        self.assertEqual([str(parent), str(parent), "1"], self.receipt.read_text().splitlines())
        self.assertEqual(head, self.git(checkout, "rev-parse", "HEAD"))


    def test_legacy_checkout_is_moved_with_its_git_history(self):
        parent = self.area / "legacy installation"
        parent.mkdir()
        legacy = parent / LEGACY_TEMPLATE
        self.git(parent, "clone", "--branch", CURRENT, "--", ORIGIN, str(legacy))
        self.bind_project(parent)
        previous = self.git(legacy, "rev-parse", "HEAD")

        self.env["BOOTSTRAP_UPDATE_STATUS"] = "17"
        code, output = self.run_bootstrap("--parent", parent)
        self.assertEqual(17, code, output)
        self.assertTrue(legacy.is_dir())
        self.assertFalse((parent / TEMPLATE).exists())

        self.env["BOOTSTRAP_UPDATE_STATUS"] = "0"
        legacy.chmod(0o500)
        code, output = self.run_bootstrap("--parent", parent)
        self.assertEqual(0, code, output)
        self.assertEqual(["0", "--deployment-root", str(parent)], self.update_receipt.read_text().splitlines())
        self.assertFalse(legacy.exists())
        migrated = parent / TEMPLATE
        self.addCleanup(migrated.chmod, 0o700)
        self.assertEqual(0, migrated.stat().st_mode & 0o200)
        self.assertEqual(previous, self.git(migrated, "rev-parse", "HEAD"))

    def test_completed_and_interrupted_setup_reuse_installed_sources(self):
        parent = self.area / "bound tracking branch"
        code, output = self.run_bootstrap("--parent", parent)
        self.assertEqual(0, code, output)
        settings = self.bind_project(parent)
        (self.remote / "version").write_text("second\n")
        self.commit("Second release")
        checkout = parent / TEMPLATE
        code, output = self.run_bootstrap("--parent", parent)
        self.assertEqual(0, code, output)
        self.assertFalse(self.update_receipt.exists())
        self.assertEqual("first\n", (checkout / "version").read_text())

        (settings / "fresh-install-pending").write_text("pending\n")
        code, output = self.run_bootstrap("--parent", parent)
        self.assertEqual(0, code, output)
        self.assertFalse(self.update_receipt.exists())
        self.assertEqual("first\n", (checkout / "version").read_text())

    def test_fresh_bootstrap_leaves_the_previous_checkout_in_place(self):
        parent = self.area / "previous installation"
        previous = parent / OLD_TEMPLATE
        parent.mkdir()
        self.git(parent, "clone", "--branch", CURRENT, "--", ORIGIN, str(previous))
        self.git(previous, "remote", "set-url", "origin", OLD_ORIGIN)
        runtime = previous / ".hermes-local"
        runtime.mkdir()
        (runtime / "memory").write_bytes(b"existing state")
        (self.remote / "version").write_text("renamed release\n")
        self.commit("Rename workflow repository")

        code, output = self.run_bootstrap("--parent", parent)

        self.assertEqual(code, 0, output)
        self.assertEqual("renamed release\n", (parent / TEMPLATE / "version").read_text())
        self.assertEqual("first\n", (previous / "version").read_text())
        self.assertEqual(b"existing state", (runtime / "memory").read_bytes())
        self.assertEqual(OLD_ORIGIN, self.git(previous, "config", "--local", "--get", "remote.origin.url"))
        self.assertEqual([str(parent), str(parent), "1"], self.receipt.read_text().splitlines())

    def test_bound_old_installation_does_not_mix_with_the_hidden_layout(self):
        parent = self.area / "bound old installation"
        binding = self.bind_project(parent) / "workprompts-root"
        original = binding.read_bytes()
        code, output = self.run_bootstrap("--parent", parent)
        self.assertNotEqual(code, 0, output)
        self.assertIn("already bound to another workflow checkout", output)
        self.assertEqual(original, binding.read_bytes())
        self.assertFalse((parent / TEMPLATE).exists())
        self.assertFalse(self.receipt.exists())

    def test_unrelated_old_name_does_not_prevent_a_fresh_canonical_checkout(self):
        parent = self.area / "with old name"
        previous = parent / OLD_TEMPLATE
        previous.mkdir(parents=True)
        (previous / "keep").touch()

        code, output = self.run_bootstrap("--parent", parent)

        self.assertEqual(code, 0, output)
        self.assertTrue((previous / "keep").is_file())
        self.assertEqual(ORIGIN, self.git(parent / TEMPLATE, "config", "--local", "--get", "remote.origin.url"))

    def test_reuses_committed_and_ignored_local_files(self):
        ahead = self.area / "ahead"
        code, output = self.run_bootstrap("--parent", ahead)
        self.assertEqual(code, 0, output)
        ahead_checkout = ahead / TEMPLATE
        self.git(ahead_checkout, "commit", "--allow-empty", "-m", "Local commit")
        revision = self.git(ahead_checkout, "rev-parse", "HEAD")
        code, output = self.run_bootstrap("--parent", ahead)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.git(ahead_checkout, "rev-parse", "HEAD"), revision)

        collision = self.area / "collision"
        code, output = self.run_bootstrap("--parent", collision)
        self.assertEqual(code, 0, output)
        checkout = collision / TEMPLATE
        state = checkout / ".hermes-local"
        state.mkdir()
        (state / "memory").write_bytes(b"existing state")
        remote_state = self.remote / ".hermes-local"
        remote_state.mkdir()
        (remote_state / "memory").write_bytes(b"published file")
        self.git(self.remote, "add", "-f", ".hermes-local/memory")
        self.commit("Accidentally track a previously ignored file")
        code, output = self.run_bootstrap("--parent", collision)
        self.assertEqual(code, 0, output)
        self.assertEqual((state / "memory").read_bytes(), b"existing state")

    def test_existing_unrelated_path_and_failed_download_are_preserved(self):
        parent = self.area / "existing"
        occupied = parent / TEMPLATE
        occupied.mkdir(parents=True)
        (occupied / "keep").touch()
        code, output = self.run_bootstrap("--parent", parent)
        self.assertNotEqual(code, 0, output)
        self.assertTrue((occupied / "keep").is_file())
        self.assertFalse(self.receipt.exists())
        missing = self.area / "missing"
        code, output = self.run_bootstrap("--parent", missing, "--ref", "nonexistent")
        self.assertNotEqual(code, 0, output)
        self.assertIn("The selected branch was not found. Check --ref.", output)
        self.assertFalse((missing / TEMPLATE).exists())
        self.assertFalse(list(missing.glob(".hermes-template.*")))

    def test_explicit_workflow_repository_and_branch_are_forwarded(self):
        parent = self.area / "with governing project"
        options = ["--workflow-repo", "org/prompts", "--workflow-branch", "release",
                   "--enable-field-service-upstream", "--enable-field-service-downstream"]
        code, output = self.run_bootstrap("--parent", parent, *options)
        self.assertEqual(code, 0, output)
        self.assertEqual([str(parent), str(parent), "1", *options], self.receipt.read_text().splitlines())

    def test_empty_repository_arguments_are_forwarded_to_the_wizard(self):
        parent = self.area / "with local repositories"
        options = ["--workflow-repo", ""]
        code, output = self.run_bootstrap("--parent", parent, *options)
        self.assertEqual(code, 0, output)
        self.assertEqual([str(parent), str(parent), "1", *options], self.receipt.read_text().splitlines())

    def test_explicit_alternate_branch_and_no_terminal_behavior(self):
        parent = self.area / "future"
        code, output = self.run_bootstrap("--parent", parent, "--ref", ALTERNATE)
        self.assertEqual(code, 0, output)
        self.assertIn(f"Using {parent} as the local Hermes instance root.", output)
        self.assertEqual(self.git(parent / TEMPLATE, "branch", "--show-current"), ALTERNATE)
        unattended = self.area / "unattended"
        result = subprocess.run(
            ["bash", "-s", "--", "--parent", str(unattended)], input=BOOTSTRAP.read_bytes(),
            capture_output=True, env=self.env, start_new_session=True, timeout=15,
        )
        self.assertEqual(1, result.returncode)
        self.assertIn(b"interactive terminal", result.stderr)
        self.assertFalse(unattended.exists())

    def test_unattended_clone_forwards_explicit_local_git_with_closed_stdin(self):
        parent = self.area / "unattended with spaces"
        options = ["--non-interactive", "--workflow-repo", "", "--workflow-branch", ALTERNATE]
        result = subprocess.run(
            ["bash", str(BOOTSTRAP), "--parent", str(parent), *options],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            env=self.env, start_new_session=True, timeout=15,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual([str(parent), str(parent), "0", *options], self.receipt.read_text().splitlines())
        self.assertNotIn("Installation directory >", result.stderr)
        self.assertEqual(CURRENT, self.git(parent / TEMPLATE, "branch", "--show-current"))

    def test_unattended_requires_explicit_parent(self):
        result = subprocess.run(
            ["bash", str(BOOTSTRAP), "--non-interactive", "--workflow-repo", ""],
            cwd=self.area, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            env=self.env, start_new_session=True, timeout=15,
        )
        self.assertEqual(1, result.returncode)
        self.assertIn("Use --parent DIRECTORY", result.stderr)
        self.assertFalse((self.area / TEMPLATE).exists())
        self.assertFalse(self.receipt.exists())


if __name__ == "__main__":
    unittest.main()
