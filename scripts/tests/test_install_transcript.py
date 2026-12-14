# Copyright (c) 2026

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_bootstrap import BOOTSTRAP, ORIGIN, TEMPLATE, run_piped_bootstrap


PROJECT_URL = "https://github.com/example/transcript-workflow.git"
PROJECT = ".hermes-kanban-project-workflow"
SECRET = "synthetic-transcript-credential"
TOOLS = """
import json
import os
from pathlib import Path
import sys

tool = Path(sys.argv[0]).name
args = sys.argv[1:]
failure = os.environ.get("TRANSCRIPT_FAILURE")

def record(stage):
    with open(os.environ["TRANSCRIPT_CALLS"], "a") as sink:
        sink.write(json.dumps([stage, args]) + "\\n")

def noisy(message):
    print(message, flush=True)
    print("https://synthetic-transcript-credential@example.invalid", file=sys.stderr, flush=True)
    print("Authorization: Bearer synthetic-transcript-credential", file=sys.stderr, flush=True)
    print("raw-child-log " * 12000, flush=True)

if tool == "git":
    if args[:3] == ["-c", "core.hooksPath=/dev/null", "clone"]:
        stage = "template" if args[-2] == os.environ["TRANSCRIPT_TEMPLATE_URL"] else "project"
        record(stage)
        noisy("Receiving objects: 99%")
        if failure == stage:
            print("fatal: Authentication failed for https://synthetic-transcript-credential@example.invalid",
                  file=sys.stderr)
            sys.exit(23)
    os.execv(REAL_GIT, ["git", *args])
elif tool == "hermes":
    if args == ["-p", "default", "pm", "install"]:
        record("hermes")
        noisy("Installing Python dependencies")
        noisy("Installing Python dependencies")
        if failure == "hermes":
            print("Read timed out while installing from a private index", file=sys.stderr)
            sys.exit(24)
    else:
        assert args[-1] == "--help", args
        if failure == "hermes-help" and args[2:4] == ["pm", "install"]:
            record("hermes-help")
            noisy("Preparing the isolated Hermes runtime")
            print("No space left on device", file=sys.stderr)
            sys.exit(26)
        print("--isolated --workspace")
elif tool == "codex":
    assert args == ["--version"], args
    print("codex-cli 0.172.0")
elif tool == "python3":
    if args[:2] == ["-m", "venv"]:
        record("venv")
        destination = Path(args[2]) / "bin/python"
        destination.parent.mkdir(parents=True)
        destination.symlink_to(sys.argv[0])
    else:
        if args and Path(args[0]).name == "install.py":
            args[0] = str(Path(args[0]).with_name("transcript_entry.py"))
        os.execv(sys.executable, [sys.executable, *args])
elif tool == "python":
    if args[:2] == ["-m", "pip"]:
        record("pip")
        assert args[2:4] == ["install", "-r"], args
        assert Path(args[4]).is_file(), args
        noisy("Collecting workflow dependencies")
        if failure == "pip":
            print("ERROR: No matching distribution found for synthetic-transcript-credential", file=sys.stderr)
            sys.exit(25)
        print("Successfully installed workflow dependencies")
    elif args != ["-c", "import markdown_it"]:
        assert args[1] == "install", args
        record("workflow")
else:
    raise AssertionError(tool)
"""

INSTALL_DRIVER = """
import shutil
import sys

import install

# Substitute the platform operations after the dependency setup. The shipped
# installer handles acquisition, all prompts, branch setup, and final status.
sys.executable = shutil.which("python3")
install.prepare_board = lambda root: "default"
install.configure_approvals = lambda *args: None
install.configure_cron_jobs = lambda root: None
install.configure_native_dispatch = lambda *args: None
raise SystemExit(install.main())
"""


class InstallationTranscriptTest(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.area = Path(area.name).resolve()
        self.root = self.area / "install with spaces"
        self.template = self.area / "template"
        self.remote = self.area / "project"
        self.calls_file = self.area / "calls.jsonl"
        self.bin = self.area / "bin"
        self.bin.mkdir()
        self.real_git = shutil.which("git")
        self.env = {
            "PATH": os.pathsep.join((str(self.bin), os.defpath)),
            "TRANSCRIPT_CALLS": str(self.calls_file),
            "TRANSCRIPT_TEMPLATE_URL": ORIGIN,
            "BOOTSTRAP_SCRIPT": str(BOOTSTRAP),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": f"url.{self.template.as_uri()}.insteadOf",
            "GIT_CONFIG_VALUE_0": ORIGIN,
            "GIT_CONFIG_KEY_1": f"url.{self.remote.as_uri()}.insteadOf",
            "GIT_CONFIG_VALUE_1": PROJECT_URL,
            "GIT_AUTHOR_NAME": "Transcript Test",
            "GIT_AUTHOR_EMAIL": "transcript@example.invalid",
            "GIT_COMMITTER_NAME": "Transcript Test",
            "GIT_COMMITTER_EMAIL": "transcript@example.invalid",
        }
        for name in ("git", "hermes", "codex", "python3"):
            executable = self.bin / name
            executable.write_text(f"#!{sys.executable}\nREAL_GIT = {self.real_git!r}\n{TOOLS}", encoding="utf-8")
            executable.chmod(0o755)
        self.template.mkdir()
        for name in ("scripts", "workflow"):
            shutil.copytree(BOOTSTRAP.parent / name, self.template / name,
                            ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc"))
        shutil.copy2(BOOTSTRAP.parent / "install.sh", self.template)
        (self.template / "scripts/transcript_entry.py").write_text(INSTALL_DRIVER, encoding="utf-8")
        self.git(self.template, "init", "-b", "main")
        self.git(self.template, "add", ".")
        self.git(self.template, "commit", "-m", "Disposable installer source")
        self.git(self.area, "init", "--bare", "-b", "main", str(self.remote))

    def git(self, directory, *args):
        return subprocess.check_output([self.real_git, "-C", str(directory), *args], env=self.env,
                                       stderr=subprocess.PIPE, text=True, timeout=15).strip()

    def unattended(self, *args, failure=None, installer=False):
        env = self.env | ({"TRANSCRIPT_FAILURE": failure} if failure else {})
        if installer:
            command = ["bash", str(self.root / TEMPLATE / "install.sh"), "init", "--non-interactive", *args]
            input_options = {"stdin": subprocess.DEVNULL}
        else:
            command = ["bash", "-s", "--", "--non-interactive", "--parent", str(self.root), *args]
            input_options = {"input": BOOTSTRAP.read_bytes()}
        result = subprocess.run(command, cwd=self.area, env=env, **input_options,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True, timeout=15)
        return result.returncode, result.stdout.decode(errors="replace")

    def calls(self):
        return [json.loads(line) for line in self.calls_file.read_text().splitlines()]

    def assert_concise(self, transcript):
        normalized = transcript.replace(str(self.area), "<fixture>")
        self.assertLess(len(normalized), 6000, normalized[:6000])
        for raw in (SECRET, "raw-child-log", "Receiving objects:", "Installing Python dependencies",
                    "Collecting workflow dependencies", "Successfully installed workflow dependencies"):
            self.assertNotIn(raw, transcript)

    def assert_in_order(self, transcript, *markers):
        position = 0
        for marker in markers:
            position = transcript.index(marker, position) + len(marker)

    def test_piped_guided_setup_preserves_prompts_and_distinguishes_stages(self):
        status, transcript = run_piped_bootstrap(
            self.area, self.env, (),
            [("Installation directory > ", self.root.name),
             ("Project workflow policy repository (", PROJECT_URL),
             ("Policy starting branch [main]: ", ""),
             ("Allow setup to sync and publish this policy branch (yes/no) [no]: ", "yes"),
             ("Publish Field Service drafts to shared upstream (yes/no) [no]: ", ""),
             ("Install Field Service updates here (yes/no) [no]: ", ""),
             ("GitHub App for this deployment", "skip"),
             ("Dashboard access (local/ssh) [local]: ", ""),
             ("Dashboard port on this host (choose a free port, Enter for CLI-only): ", ""),
             ("Hermes model for the developer profile", ""),
             ("Hermes model for the reviewer profile", ""),
             ("Hermes model for the coordinator profile", ""),
             ("Hermes model for the architect profile", ""),
             ("Codex agent model for workflow jobs", ""),
             ("Customize the named workers (yes/no) [no]: ", "")],
        )
        self.assertEqual(0, status, transcript)
        self.assert_concise(transcript)
        self.assert_in_order(
            transcript, "Installation directory > ", f"Cloning the shared workflow template into {self.root / TEMPLATE}",
            "Project workflow policy repository (", "Policy starting branch [main]: ",
            f"Cloning the project workflow repository into {self.root / PROJECT}",
            "The remote repository is empty.", "Project workflow policy repository — GitHub example/transcript-workflow",
            "Starting branch — main", "Installation branch — hermes-project/",
            "Setup commits missing policy defaults", "Allow setup to sync and publish this policy branch",
            f"Installing Hermes runtime dependencies in {self.root / '.hermes-local'}",
            "Creating the workflow Python environment", "Installing workflow Python dependencies",
            "Project workflow branch:", "Publish Field Service drafts to shared upstream", "Project initialized.",
        )
        self.assertEqual(["template", "project", "hermes", "venv", "pip", "workflow"],
                         [stage for stage, _ in self.calls()])
        branch = self.git(self.root / PROJECT, "branch", "--show-current")
        self.assertTrue(branch.startswith("hermes-project/"))
        self.assertEqual(branch, self.git(self.remote, "for-each-ref", "--format=%(refname:short)"))

    def test_piped_guided_setup_can_cancel_before_runtime_setup_and_publication(self):
        status, transcript = run_piped_bootstrap(
            self.area, self.env, (),
            [("Installation directory > ", self.root.name),
             ("Project workflow policy repository (", PROJECT_URL),
             ("Policy starting branch [main]: ", ""),
             ("Allow setup to sync and publish this policy branch (yes/no) [no]: ", "")],
        )
        self.assertEqual(1, status, transcript)
        self.assert_concise(transcript)
        self.assert_in_order(transcript, "Setup commits missing policy defaults",
                             "Allow setup to sync and publish this policy branch",
                             "Installation cancelled before publishing the project workflow.")
        self.assertEqual(["template", "project"], [stage for stage, _ in self.calls()])
        self.assertEqual("", self.git(self.remote, "for-each-ref", "--format=%(refname)"))
        self.assertFalse((self.root / ".hermes-local/kanban-workflow/workprompts-root").exists())

    def test_closed_stdin_and_repeat_setup_keep_the_same_operations(self):
        status, first = self.unattended("--workflow-repo", "")
        self.assertEqual(0, status, first)
        status, repeat = self.unattended()
        self.assertEqual(0, status, repeat)
        for transcript in (first, repeat):
            self.assert_concise(transcript)
            self.assertNotIn("Installation directory >", transcript)
            self.assertNotIn("Project workflow policy repository (", transcript)
            self.assertNotIn("withheld", transcript)
            self.assert_in_order(transcript, "Installing Hermes runtime dependencies",
                                 "Installing workflow Python dependencies", "Project initialized.")
        self.assertIn("Initializing the local project workflow repository", first)
        self.assertIn("Using the existing shared workflow template", repeat)
        self.assertIn("Using the existing project workflow repository", repeat)
        self.assertIn("Using the existing workflow Python environment", repeat)
        self.assertNotIn("Cloning", repeat)
        self.assertEqual(["template", "hermes", "venv", "pip", "workflow", "hermes", "pip", "workflow"],
                         [stage for stage, _ in self.calls()])

    def test_verbose_diagnostics_are_explicit_and_sanitized(self):
        status, transcript = self.unattended("--workflow-repo", PROJECT_URL, "--verbose")
        self.assertEqual(0, status, transcript)
        self.assert_concise(transcript)
        self.assert_in_order(transcript, "Shared template git clone exited with status 0",
                             "Observed Git object transfer", "Observed Hermes runtime preparation",
                             "Python package resolution", "Project initialized.")
        status, transcript = self.unattended("--verbose", installer=True)
        self.assertEqual(0, status, transcript)
        self.assert_concise(transcript)
        self.assertIn("bytes of child output withheld", transcript)

    def test_child_failures_report_the_stage_and_stop_setup(self):
        for failure, status, stage, cause, calls in (
            ("template", 23, "shared workflow template clone", "Check access", ["template"]),
            ("project", 23, "Cloning the project workflow repository", "Check credentials", ["template", "project"]),
            ("hermes-help", 26, "hermes -p default pm install --help", "Free disk space",
             ["template", "project", "hermes-help"]),
            ("hermes", 24, "Installing Hermes runtime dependencies", "Check the network",
             ["template", "project", "hermes"]),
            ("pip", 25, "Installing workflow Python dependencies", "Check the package index",
             ["template", "project", "hermes", "venv", "pip"]),
        ):
            with self.subTest(failure=failure):
                self.root = self.area / failure
                self.calls_file.unlink(missing_ok=True)
                result, transcript = self.unattended("--workflow-repo", PROJECT_URL, failure=failure)
                self.assertEqual(status, result, transcript)
                self.assert_concise(transcript)
                self.assert_in_order(transcript, "failed:", stage, str(status), cause)
                self.assertNotIn("Project initialized", transcript)
                self.assertEqual(calls, [name for name, _ in self.calls()])
                self.assertFalse(list(self.root.glob(".hermes-template.*")))
                self.assertFalse(list(self.root.glob(".hermes-clone-*")))
                if failure in ("template", "project"):
                    self.assertFalse((self.root / PROJECT).exists())
