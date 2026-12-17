# Copyright (c) 2026

from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_bootstrap import BOOTSTRAP, ORIGIN, TEMPLATE, run_piped_bootstrap, run_terminal_command


PROJECT_URL = "https://github.com/example/transcript-workflow.git"
PROJECT = ".hermes-kanban-project-workflow"
SECRET = "synthetic-transcript-credential"
PUBLICATION_PROMPT = "Allow setup to sync and publish this policy branch (yes/no) [no]: "
SEED_BRANCH = "project/seed"
PENDING = ".hermes-local/kanban-workflow/fresh-install-pending"
PENDING_WORKERS = ".hermes-local/kanban-workflow/pending-copilot-workers.json"
BINDING = ".hermes-local/kanban-workflow/workprompts-root"
APP_KEY = ".hermes-local/kanban-workflow/credentials/github-app.pem"
COPILOT_TOKEN = ".hermes-local/kanban-workflow/credentials/copilot-token"
COPILOT_POLICY = "synthetic-managed-settings.json"
COPILOT_ACTION = "Managed Copilot setup (recheck/defer): "
COPILOT_TOKEN_PROMPT = "GitHub Copilot token (hidden, Enter to skip): "
DEVELOPER_EFFORT = "Reasoning effort for the developer card worker"
REVIEWER_EFFORT = "Reasoning effort for the reviewer card worker"
WORKER = "reviewer/worker.yaml"
GUIDED_SETUP = [
    ("Publish Field Service drafts to shared upstream (yes/no) [no]: ", ""),
    ("Install Field Service updates here (yes/no) [no]: ", ""),
    ("GitHub App for this deployment", "skip"),
    ("Dashboard access (local/ssh) [local]: ", ""),
    ("Dashboard port on this host (choose a free port, Enter skips dashboard startup): ", ""),
]
MODEL_REVIEW = "Model and card worker settings (keep/customize) [keep]: "
KEEP_SETTINGS = [*GUIDED_SETUP, (MODEL_REVIEW, "")]
CUSTOM_MODELS = [
    (MODEL_REVIEW, "customize"),
    ("Hermes model for the developer profile", "fixture-hermes-developer"),
    ("Hermes model for the reviewer profile", ""),
    ("Hermes model for the coordinator profile", ""),
    ("Hermes model for the architect profile", ""),
]
CUSTOM_WORKERS = [
    ("Default Codex model for named workers", "fixture-codex-default"),
    ("Card worker for developer (codex/copilot)", "codex"),
    ("Model for the developer card worker (blank inherits fixture-codex-default)", "fixture-developer-worker"),
    (DEVELOPER_EFFORT, ""),
    ("Card worker for reviewer (codex/copilot)", "copilot"),
]
CUSTOM_SETTINGS = [*GUIDED_SETUP, *CUSTOM_MODELS, *CUSTOM_WORKERS]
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
    if "push" in args and any("HEAD:refs/heads/hermes-project/" in arg for arg in args):
        with open(os.environ["TRANSCRIPT_PUSHES"], "a") as sink:
            sink.write(args[-1] + "\\n")
    os.execv(REAL_GIT, ["git", *args])
elif tool == "hermes":
    if args == ["-p", "default", "pm", "install"]:
        record("hermes")
        noisy("Installing Python dependencies")
        noisy("Installing Python dependencies")
        if failure == "hermes":
            print("Read timed out while installing from a private index", file=sys.stderr)
            sys.exit(24)
    elif args == ["-p", "default", "kanban", "boards", "list", "--all", "--json"]:
        print('[{"slug": "default", "archived": false}]')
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
elif tool == "copilot":
    assert args == ["--no-auto-update", "--version"], args
    print("GitHub Copilot CLI 1.0.124")
elif tool == "bwrap":
    assert args == ["--unshare-all", "--ro-bind", "/", "/", "--", "/bin/true"], args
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
        runtime = Path(os.environ["HERMES_HOME"]) / "kanban-workflow"
        (runtime / "kanban.py").write_text("# Synthetic installed workflow\\n")
        if "--codex-model" in args:
            (runtime / "default-codex-model").write_text(args[args.index("--codex-model") + 1] + "\\n")
else:
    raise AssertionError(tool)
"""

INSTALL_DRIVER = """
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sys

import install
import copilot_runner
import project_setup

# Substitute the platform operations after the dependency setup. The shipped
# installer handles acquisition, all prompts, branch setup, and final status.
sys.executable = shutil.which("python3")

def record(stage, args):
    with open(os.environ["TRANSCRIPT_CALLS"], "a") as sink:
        sink.write(json.dumps([stage, args]) + "\\n")

def prepare_board(root):
    record("board", [])
    return "default"

def preflight_copilot(model, *, policy, private_paths, environment, token, effort=None):
    record("copilot", [model, *([effort] if effort else [])])
    print("Synthetic managed Copilot check started.", flush=True)
    failure = os.environ.get("TRANSCRIPT_FAILURE")
    if failure in {"copilot-credential", "copilot-policy"}:
        # Exercise the runner's prerequisite diagnostics without launching a model or reading host policy.
        assert shutil.which("copilot", path=environment["PATH"])
        copilot_runner.admin_settings = lambda path: json.loads(path.read_text())
        policy_path = Path(environment["HERMES_HOME"]).parent / "synthetic-managed-settings.json"
        copilot_runner.check_cli(environment, token, native_sandbox=True, network_enabled=False,
                                 sandbox_policy_path=policy_path)
    if expected := os.environ.get("TRANSCRIPT_TOKEN_SHA256"):
        assert sha256(token.encode()).hexdigest() == expected
    else:
        assert token == "synthetic-transcript-credential"
    if failure == "copilot":
        raise copilot_runner.WorkflowError("Synthetic Copilot preflight failed")

install.prepare_board = prepare_board
install.configure_approvals = lambda *args: None
install.configure_cron_jobs = lambda root: None
install.configure_native_dispatch = lambda *args: None
copilot_runner.preflight_copilot = preflight_copilot
if os.environ.get("TRANSCRIPT_DISCOVERY"):
    def fixture_catalog(home, agent, env):
        return {"status": "current", "models": [{"id": "suggested-model", "efforts": ["high"]}],
                "effort_syntax": ["high"], "fusion_tiers": ["standard", "high", "max"]}
    project_setup.worker_catalog = fixture_catalog
    install.worker_catalog = fixture_catalog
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
        self.pushes_file = self.area / "pushes"
        self.bin = self.area / "bin"
        self.bin.mkdir()
        self.real_git = shutil.which("git")
        self.env = {
            "PATH": os.pathsep.join((str(self.bin), os.defpath)),
            "TRANSCRIPT_CALLS": str(self.calls_file),
            "TRANSCRIPT_PUSHES": str(self.pushes_file),
            "TRANSCRIPT_TEMPLATE_URL": ORIGIN,
            "COPILOT_GITHUB_TOKEN": SECRET,
            "BOOTSTRAP_SCRIPT": str(BOOTSTRAP),
            "GIT_ALLOW_PROTOCOL": "file",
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
        for name in ("git", "hermes", "codex", "copilot", "bwrap", "python3"):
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

    def pushes(self):
        return self.pushes_file.read_text().splitlines() if self.pushes_file.exists() else []

    def command(self, command, *args):
        result = subprocess.run(["bash", "-c", command, "install-test", *args], cwd=self.area, env=self.env,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        return result.returncode, result.stdout + result.stderr

    def recovery_command(self, transcript):
        intro = "then run this command to resume setup.\n"
        return transcript.replace("\r\n", "\n").split(intro, 1)[1].splitlines()[0].strip()

    def seed_project(self, remote):
        checkout = self.area / "project seed" if remote else self.root / PROJECT
        checkout.mkdir(parents=True)
        self.git(checkout, "init", "-b", SEED_BRANCH)
        (checkout / "github-app.yaml").write_text(
            "app_id: '123'\nslug: fixture-app\nrepositories: [example/transcript-workflow]\n")
        (checkout / "project-sentinel.txt").write_text("Keep synthetic project files.\n")
        self.git(checkout, "add", ".")
        self.git(checkout, "commit", "-m", "Synthetic project settings")
        if remote:
            self.git(checkout, "push", str(self.remote), f"HEAD:refs/heads/{SEED_BRANCH}")
        return self.git(checkout, "rev-parse", "HEAD")

    def assert_recovered(self, checkout, seed, branch, remote, writes):
        self.assertFalse((self.root / PENDING).exists())
        self.assertEqual(checkout, Path((self.root / BINDING).read_text().strip()))
        self.assertEqual(branch, self.git(checkout, "branch", "--show-current"))
        self.assertTrue(branch.startswith("hermes-project/"))
        self.assertEqual(seed, self.git(checkout, "merge-base", "HEAD", seed))
        self.assertEqual("Keep synthetic project files.\n", (checkout / "project-sentinel.txt").read_text())
        self.assertEqual("Keep the installed source.\n", (self.root / TEMPLATE / "source-sentinel.txt").read_text())
        self.assertEqual(writes, self.pushes())
        if remote:
            self.assertEqual(seed, self.git(self.remote, "rev-parse", SEED_BRANCH))
            self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), self.git(self.remote, "rev-parse", branch))
        status, transcript = self.command('bash "$1" check', str(self.root / TEMPLATE / "install.sh"))
        self.assertEqual(0, status, transcript)
        self.assertIn("Kanban board default is ready for scratch cards", transcript)

    def guided_local(self, answers, *, failure=None):
        env = self.env | ({"TRANSCRIPT_FAILURE": failure} if failure else {})
        return run_piped_bootstrap(self.area, env, ("--parent", self.root, "--workflow-repo", "",
                                                   "--workflow-branch", "main"), answers)

    def assert_concise(self, transcript, *, limit=6000):
        normalized = transcript.replace(str(self.area), "<fixture>")
        self.assertLess(len(normalized), limit, normalized[:limit])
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
             (PUBLICATION_PROMPT, "yes"), *KEEP_SETTINGS],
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
            "Project workflow branch:", "Publish Field Service drafts to shared upstream",
            "Install Field Service updates here", "GitHub App for this deployment",
            "Dashboard access (local/ssh)", "Dashboard port on this host",
            "Proposed model and worker settings",
            "A Hermes profile's provider determines which models Hermes can use.",
            "New workflow profiles use openai-codex. Setup keeps saved provider and model choices.",
            "same-named worker preset (<profile>/worker.yaml)",
            "Codex CLI (codex) and GitHub Copilot CLI (copilot) use their own models and sign-ins.",
            "./session.sh WORKER CARD_ID shows Codex transcripts or completed Copilot responses.",
            "--take joins or resumes eligible Codex sessions. "
            "Copilot resumes eligible saved sessions on active cards after dispatch.",
            "Hermes profile models (provider / model)", "developer — openai-codex / gpt-6.1-terra",
            "Named card workers (CLI / effective model)", "developer — codex / gpt-6.2-sol",
            "reviewer — codex / gpt-6.2-sol",
            "A blank worker model uses gpt-6.2-sol for Codex or auto for Copilot.", MODEL_REVIEW,
            "Project initialized.", "Hermes model readiness: unverified.", "Codex model readiness: unverified.",
        )
        self.assertEqual(1, transcript.count(MODEL_REVIEW))
        for individual in ("Hermes model for the", "Default Codex model for named workers", "Card worker for"):
            self.assertNotIn(individual, transcript)
        self.assertEqual(["template", "project", "hermes", "venv", "pip", "board", "workflow"],
                         [stage for stage, _ in self.calls()])
        _, args = self.calls()[-1]
        self.assertEqual(["--provider", "openai-codex", "--codex-model", "gpt-6.2-sol",
                          "--profile-model", "developer", "gpt-6.1-terra"], args[2:9])
        branch = self.git(self.root / PROJECT, "branch", "--show-current")
        self.assertTrue(branch.startswith("hermes-project/"))
        self.assertEqual(branch, self.git(self.remote, "for-each-ref", "--format=%(refname:short)"))

    def test_guided_app_setup_saves_public_identity_without_repository_list(self):
        pem_prompt = "Local GitHub App PEM path (Enter to defer): "
        status, transcript = self.guided_local([
            *GUIDED_SETUP[:2],
            ("GitHub App for this deployment", "configure"),
            ("GitHub App ID (numeric)", "123"),
            ("GitHub App slug (without [bot])", "fixture-app"),
            (pem_prompt, "~nonexistent-hermes-user-201/key.pem"),
            (pem_prompt, ""),
            *GUIDED_SETUP[3:], (MODEL_REVIEW, ""),
        ])
        self.assertEqual(0, status, transcript)
        self.assert_in_order(transcript, "copy the numeric App ID", "GitHub App ID (numeric)",
                             "GitHub App slug", "https://github.com/apps/fixture-app/installations/new",
                             pem_prompt, "Could not resolve the home directory in that path.", pem_prompt,
                             "GitHub App settings committed", "Project initialized.")
        self.assertFalse((self.root / APP_KEY).exists())
        self.assertNotIn("GitHub repositories for App publication", transcript)
        self.assertEqual("app_id: '123'\nslug: fixture-app",
                         self.git(self.root / PROJECT, "show", "HEAD:github-app.yaml"))
        self.assertNotIn("HERMES_DASHBOARD_PORT", (self.root / ".hermes-local/dashboard.env").read_text())

    def test_piped_guided_setup_can_cancel_before_runtime_setup_and_publication(self):
        status, transcript = run_piped_bootstrap(
            self.area, self.env, (),
            [("Installation directory > ", self.root.name),
             ("Project workflow policy repository (", PROJECT_URL),
             ("Policy starting branch [main]: ", ""),
             (PUBLICATION_PROMPT, "")],
        )
        self.assertEqual(1, status, transcript)
        self.assert_concise(transcript)
        self.assert_in_order(transcript, "Setup commits missing policy defaults",
                             "Allow setup to sync and publish this policy branch",
                             "Installation cancelled before publishing the project workflow.")
        self.assertEqual(["template", "project"], [stage for stage, _ in self.calls()])
        self.assertEqual("", self.git(self.remote, "for-each-ref", "--format=%(refname)"))
        self.assertEqual([], self.pushes())
        self.assertTrue((self.root / PENDING).is_file())
        self.assertFalse((self.root / BINDING).exists())
        command = self.recovery_command(transcript)
        self.assertIn(f"--workflow-repo {PROJECT_URL} --workflow-branch main", command)

        status, resumed = run_terminal_command(self.area, self.env, command, (),
                                               [(PUBLICATION_PROMPT, "yes"), *KEEP_SETTINGS])
        self.assertEqual(0, status, resumed)
        self.assertNotIn("Cloning the project workflow repository", resumed)
        self.assertIn("Project initialized.", resumed)
        self.assertFalse((self.root / PENDING).exists())
        branch = self.git(self.root / PROJECT, "branch", "--show-current")
        self.assertEqual([f"HEAD:refs/heads/{branch}"], self.pushes())
        self.assertEqual(branch, self.git(self.remote, "for-each-ref", "--format=%(refname:short)"))

    def test_invalid_remote_sandbox_policy_stops_confirmed_publication(self):
        seed = self.area / "policy seed"
        seed.mkdir()
        self.git(seed, "init", "-b", "main")
        (seed / "codex-sandbox.yaml").write_text(
            f"version: 1\nfilesystem: read-only\nnetwork:\n  enabled: {SECRET}\n  domains: {{}}\n",
            encoding="utf-8",
        )
        self.git(seed, "add", "codex-sandbox.yaml")
        self.git(seed, "commit", "-m", "Seed invalid synthetic policy")
        self.git(seed, "push", PROJECT_URL, "main")
        refs = ("for-each-ref", "--format=%(refname) %(objectname)")
        before = self.git(self.remote, *refs)

        status, transcript = run_piped_bootstrap(
            self.area, self.env, (),
            [("Installation directory > ", self.root.name),
             ("Project workflow policy repository (", PROJECT_URL),
             ("Policy starting branch [main]: ", ""),
             (PUBLICATION_PROMPT, "yes")],
        )
        self.assertEqual(1, status, transcript)
        self.assert_concise(transcript)
        self.assert_in_order(transcript, PUBLICATION_PROMPT, "Installing workflow Python dependencies",
                             "Installation failed", "network.enabled must be a boolean")
        self.assertEqual(["template", "project", "hermes", "venv", "pip"],
                         [stage for stage, _ in self.calls()])
        self.assertEqual(before, self.git(self.remote, *refs))
        self.assertFalse((self.root / ".hermes-local/kanban-workflow/workprompts-root").exists())

    def test_customize_a_codex_developer_and_copilot_reviewer(self):
        status, transcript = self.guided_local(
            [*CUSTOM_SETTINGS, ("Model for the reviewer card worker", ""), (REVIEWER_EFFORT, "")])
        self.assertEqual(0, status, transcript)
        self.assert_concise(transcript, limit=8250)
        self.assert_in_order(
            transcript, "use their own models and sign-ins.", MODEL_REVIEW,
            "blank inherits fixture-codex-default", "blank inherits auto",
            "Selected model and worker settings", "Hermes profile models (provider / model)",
            "developer — openai-codex / fixture-hermes-developer", "reviewer — openai-codex / gpt-6.2-sol",
            "Named card workers (CLI / effective model)",
            "developer — codex / fixture-developer-worker", "reviewer — copilot / auto",
            "Managed Copilot requires GitHub Copilot CLI", "administrator-managed policy",
            "Copilot uses a separate login", "COPILOT_GITHUB_TOKEN",
            "Synthetic managed Copilot check started.", "Copilot preflight passed",
            "Project initialized.", "Codex model readiness: unverified.",
        )
        self.assertEqual(1, transcript.count(MODEL_REVIEW))
        checkout = self.root / PROJECT
        self.assertEqual("model: fixture-developer-worker\n", (checkout / "developer/worker.yaml").read_text())
        self.assertEqual("agent: copilot\n", (checkout / "reviewer/worker.yaml").read_text())
        self.assertEqual(["copilot", ["auto"]], self.calls()[-2])
        stage, args = self.calls()[-1]
        self.assertEqual("workflow", stage)
        self.assertEqual(["--codex-model", "fixture-codex-default", "--profile-model", "developer",
                          "fixture-hermes-developer"], args[4:9])

    def test_guided_model_and_effort_picker_and_manual_entries_match(self):
        self.env["TRANSCRIPT_DISCOVERY"] = "1"
        developer = "Model for the developer card worker"
        reviewer = "Model for the reviewer card worker"
        status, transcript = self.guided_local([
            *GUIDED_SETUP, *CUSTOM_MODELS, ("Default Codex model for named workers", ""),
            ("Card worker for developer", ""), (developer, "#1"), (DEVELOPER_EFFORT, "#1"),
            ("Card worker for reviewer", ""), (reviewer, "suggested-model"), (REVIEWER_EFFORT, "high"),
        ])
        self.assertEqual(0, status, transcript)
        self.assertIn("#1 suggested-model", transcript)
        self.assertEqual("model: suggested-model\neffort: high\n",
                         (self.root / PROJECT / "developer/worker.yaml").read_text())
        self.assertEqual((self.root / PROJECT / "developer/worker.yaml").read_bytes(),
                         (self.root / PROJECT / WORKER).read_bytes())

    def test_unattended_settings_forward_a_fusion_tier(self):
        status, transcript = self.unattended("--workflow-repo", "", "--copilot-worker", "reviewer",
                                             "--worker-model", "reviewer", "fusion", "--worker-effort", "reviewer", "max",
                                             "--worker-model", "developer", "manual-model",
                                             "--worker-effort", "developer", "custom-effort")
        self.assertEqual(0, status, transcript)
        self.assertNotIn(DEVELOPER_EFFORT, transcript)
        self.assertEqual(["copilot", ["fusion", "max"]], self.calls()[-2])
        self.assertIn("effort: max", (self.root / PROJECT / WORKER).read_text())
        self.assertIn("effort: custom-effort", (self.root / PROJECT / "developer/worker.yaml").read_text())

    def test_resumes_the_pending_fusion_tier_and_preserves_manual_model(self):
        status, transcript = self.guided_local([
            *GUIDED_SETUP, *CUSTOM_MODELS, *CUSTOM_WORKERS[:-2], (DEVELOPER_EFFORT, "custom-effort"),
            ("Card worker for reviewer", "copilot"), ("Model for the reviewer card worker", "fusion"),
            ("Fusion routing tier for the reviewer card worker", "max"),
            (COPILOT_ACTION, "defer"),
        ], failure="copilot")
        self.assertEqual(0, status, transcript)
        pending = json.loads((self.root / PENDING_WORKERS).read_text())
        self.assertEqual("max", pending["reviewer"][-1])
        self.assertEqual("custom-effort", pending["developer"][-1])
        self.assertFalse((self.root / PROJECT / WORKER).exists())
        status, resumed = self.unattended(installer=True)
        self.assertEqual(0, status, resumed)
        self.assertIn("Resuming pending worker choices", resumed)
        self.assertIn("effort: max", (self.root / PROJECT / WORKER).read_text())
        self.assertIn("effort: custom-effort", (self.root / PROJECT / "developer/worker.yaml").read_text())
        self.assertEqual([["copilot", ["fusion", "max"]]] * 2,
                         [call for call in self.calls() if call[0] == "copilot"])

    def test_invalid_terminal_model_input_reprompts_and_preserves_saved_setup(self):
        codex_prompt = "Default Codex model for named workers [gpt-6.2-sol]: "
        dashboard_prompt = GUIDED_SETUP[3][0]
        field_service = ".hermes-local/kanban-workflow/field-service.yaml"
        codex_model = ".hermes-local/kanban-workflow/default-codex-model"
        model = "gpt-6.3-astra"
        for errors in ("strict", "surrogateescape"):
            with self.subTest(errors=errors):
                self.root = self.area / f"invalid model input {errors}"
                self.env["PYTHONIOENCODING"] = f"utf-8:{errors}"
                self.env["TERM"] = "xterm-256color"
                if errors == "strict":
                    self.env["NO_COLOR"] = "1"
                else:
                    self.env.pop("NO_COLOR")

                checkout = self.root / PROJECT
                saved = {}

                def read_saved_setup():
                    self.assertTrue((self.root / PENDING).is_file())
                    self.assertFalse((self.root / codex_model).exists())
                    self.assertEqual("board", self.calls()[-1][0])
                    for path in (BINDING, field_service, f"{PROJECT}/github-app.yaml"):
                        saved[path] = (self.root / path).read_bytes()
                    saved["policy head"] = self.git(checkout, "rev-parse", "HEAD")
                    return model

                status, transcript = self.guided_local([
                    GUIDED_SETUP[0],
                    ("Install Field Service updates here", "yes"),
                    ("GitHub App for this deployment", "configure"),
                    ("GitHub App ID (numeric)", "123"),
                    ("GitHub App slug (without [bot])", "fixture-app"),
                    ("Local GitHub App PEM path", ""),
                    (dashboard_prompt, "remote"),
                    *GUIDED_SETUP[3:], *CUSTOM_MODELS[:-1],
                    ("Hermes model for the architect profile", "fixture-архитектор"),
                    ("Hermes model for the field_service profile", ""),
                    (codex_prompt, b"gpt-6.3-\xd1astra\n"),
                    (codex_prompt, "two words"),
                    (codex_prompt, read_saved_setup),
                    ("Card worker for developer (codex/copilot)", ""),
                    ("Model for the developer card worker", ""), (DEVELOPER_EFFORT, ""),
                    ("Card worker for reviewer (codex/copilot)", ""),
                    ("Model for the reviewer card worker", ""), (REVIEWER_EFFORT, ""),
                ])
                self.assertEqual(0, status, transcript)
                self.assertEqual(errors == "surrogateescape", "\x1b[" in transcript, transcript)
                self.assert_in_order(
                    transcript, dashboard_prompt, "Enter one of these choices (local, ssh).", dashboard_prompt,
                    codex_prompt, "Could not read the answer for Default Codex model for named workers.",
                    codex_prompt, "Enter a single Codex model ID.", codex_prompt,
                    f"developer — codex / {model}", "Project initialized.",
                )
                self.assertNotIn("resume setup", transcript)
                self.assertFalse((self.root / PENDING).exists())
                self.assertEqual(f"{model}\n", (self.root / codex_model).read_text())
                self.assertIn(b"downstream: true", saved[field_service])
                self.assertIn(b"slug: fixture-app", saved[f"{PROJECT}/github-app.yaml"])
                self.assertEqual(saved.pop("policy head"), self.git(checkout, "rev-parse", "HEAD"))
                for path, contents in saved.items():
                    self.assertEqual(contents, (self.root / path).read_bytes(), path)

    def test_unattended_missing_managed_credentials_stops_setup(self):
        self.env.pop("COPILOT_GITHUB_TOKEN")
        status, transcript = self.unattended("--workflow-repo", "", "--copilot-worker", "reviewer",
                                             failure="copilot-credential")
        self.assertEqual(1, status, transcript)
        self.assert_concise(transcript, limit=6500)
        self.assert_in_order(transcript, "Copilot uses a separate login", "Synthetic managed Copilot check started.",
                             "Installation failed: Configure COPILOT_GITHUB_TOKEN", "Worker preset changes are still unsaved")
        self.assertNotIn(COPILOT_ACTION, transcript)
        self.assertNotIn("Copilot preflight passed", transcript)
        self.assertNotIn("Project initialized", transcript)
        self.assertEqual(["copilot", ["auto"]], self.calls()[-1])
        self.assertNotIn("workflow", [stage for stage, _ in self.calls()])
        for relative in (
            PENDING_WORKERS, f"{PROJECT}/developer/worker.yaml", f"{PROJECT}/reviewer/worker.yaml",
            ".hermes-local/kanban-workflow/default-codex-model", ".hermes-local/profiles/developer/config.yaml",
            ".hermes-local/codex/config.toml", ".hermes-local/dashboard.env",
        ):
            self.assertFalse((self.root / relative).exists(), relative)

    def provision_copilot_policy(self):
        (self.root / COPILOT_POLICY).write_text(json.dumps({
            "sandbox": {"enabled": True, "failIfUnavailable": True, "allowBypass": False},
        }))

    def test_guided_copilot_can_recheck_after_credential_and_policy_correction(self):
        self.env.pop("COPILOT_GITHUB_TOKEN")

        def recheck_after_credential():
            token = self.root / COPILOT_TOKEN
            token.parent.mkdir(mode=0o700, exist_ok=True)
            token.write_text(SECRET + "\n")
            token.chmod(0o600)
            return "recheck"

        def recheck_after_policy():
            self.provision_copilot_policy()
            return "recheck"

        answers = [*CUSTOM_SETTINGS, ("Model for the reviewer card worker", "fixture-copilot-model"),
                   (REVIEWER_EFFORT, ""), (COPILOT_TOKEN_PROMPT, ""),
                   (COPILOT_ACTION, recheck_after_credential), (COPILOT_ACTION, recheck_after_policy)]
        status, transcript = self.guided_local(answers, failure="copilot-credential")
        self.assertEqual(0, status, transcript)
        self.assert_concise(transcript, limit=9500)
        self.assert_in_order(transcript, "Configure COPILOT_GITHUB_TOKEN for the Hermes gateway", COPILOT_ACTION,
                             "Managed Copilot isolation requires an administrator policy", COPILOT_ACTION,
                             "Copilot preflight passed", "Project initialized.")
        self.assertEqual(1, transcript.count(COPILOT_TOKEN_PROMPT))
        self.assertEqual([["copilot", ["fixture-copilot-model"]]] * 3,
                         [call for call in self.calls() if call[0] == "copilot"])
        self.assertFalse((self.root / PENDING_WORKERS).exists())
        self.assertEqual("model: fixture-developer-worker\n", (self.root / PROJECT / "developer/worker.yaml").read_text())
        self.assertEqual("agent: copilot\nmodel: fixture-copilot-model\n",
                         (self.root / PROJECT / WORKER).read_text())

    def test_guided_copilot_defers_the_mixed_pair_and_resumes_it_after_setup(self):
        self.env.pop("COPILOT_GITHUB_TOKEN")
        answers = [*CUSTOM_SETTINGS, ("Model for the reviewer card worker", "fixture-copilot-model"),
                   (REVIEWER_EFFORT, ""), (COPILOT_TOKEN_PROMPT, ""),
                   (COPILOT_ACTION, "defer")]
        status, deferred = self.guided_local(answers, failure="copilot-credential")
        self.assertEqual(0, status, deferred)
        self.assert_concise(deferred, limit=8750)
        self.assert_in_order(deferred, "Configure COPILOT_GITHUB_TOKEN for the Hermes gateway", COPILOT_ACTION,
                             "Deferred worker preset changes for developer, reviewer", "Project initialized.")
        self.assertNotIn("Copilot preflight passed", deferred)
        checkout = self.root / PROJECT
        self.assertFalse((checkout / "developer/worker.yaml").exists())
        self.assertFalse((checkout / WORKER).exists())
        self.assertFalse((self.root / PENDING).exists())
        pending = self.root / PENDING_WORKERS
        # A previous installer saved only agent, model and fingerprint.
        pending.write_text(json.dumps({profile: values[:3] for profile, values in json.loads(pending.read_text()).items()}))
        saved = pending.read_bytes()
        self.assertTrue((self.root / ".hermes-local/dashboard.env").exists())
        self.assertTrue((self.root / "env.sh").exists())
        self.assertEqual("fixture-codex-default\n", (self.root / ".hermes-local/kanban-workflow/default-codex-model").read_text())

        status, failed = self.unattended(failure="copilot-credential", installer=True)
        self.assertEqual(1, status, failed)
        self.assertIn("Installation failed: Configure COPILOT_GITHUB_TOKEN", failed)
        self.assertNotIn(COPILOT_ACTION, failed)
        self.assertEqual(saved, pending.read_bytes())
        self.assertFalse((checkout / "developer/worker.yaml").exists())
        self.assertFalse((checkout / WORKER).exists())

        command = deferred.replace("\r\n", "\n").split("resume the pending worker choices.\n", 1)[1].splitlines()[0].strip()
        status, resumed = run_terminal_command(self.area, self.env | {"COPILOT_GITHUB_TOKEN": SECRET}, command, (),
                                               [*GUIDED_SETUP[:3], ("Dashboard port on this host", ""),
                                                (MODEL_REVIEW, "")])
        self.assertEqual(0, status, resumed)
        self.assert_in_order(resumed, "Resuming pending worker choices for developer, reviewer",
                             "reviewer — copilot / fixture-copilot-model", "Copilot preflight passed",
                             "Project initialized.")
        self.assertEqual("model: fixture-developer-worker\n", (checkout / "developer/worker.yaml").read_text())
        self.assertEqual("agent: copilot\nmodel: fixture-copilot-model\n", (checkout / WORKER).read_text())
        self.assertFalse(pending.exists())

    def test_guided_token_entry_is_hidden_and_stored_only_in_the_runtime_file(self):
        self.env.pop("COPILOT_GITHUB_TOKEN")
        supplied = "fixture-guided-credential-safety-value"
        self.env["TRANSCRIPT_TOKEN_SHA256"] = sha256(supplied.encode()).hexdigest()
        history = self.area / "shell-history"
        self.env["HISTFILE"] = str(history)
        answers = [*CUSTOM_SETTINGS, ("Model for the reviewer card worker", ""), (REVIEWER_EFFORT, ""),
                   (COPILOT_TOKEN_PROMPT, supplied)]
        status, transcript = self.guided_local(answers)
        self.assertEqual(0, status, transcript)
        self.assert_in_order(transcript, "Copilot Requests under Account permissions", COPILOT_TOKEN_PROMPT,
                             "Copilot preflight passed")
        self.assertNotIn(supplied, transcript)
        self.assertNotIn(supplied, json.dumps(self.calls()))
        self.assertFalse(history.exists())
        token = self.root / COPILOT_TOKEN
        self.assertEqual(0o600, token.stat().st_mode & 0o777)
        self.assertEqual(0o700, token.parent.stat().st_mode & 0o777)
        self.assertEqual(supplied + "\n", token.read_text())
        self.assertFalse((self.root / PENDING_WORKERS).exists())
        checkout = self.root / PROJECT
        self.assertEqual("agent: copilot\n", (checkout / WORKER).read_text())
        for file in self.root.rglob("*"):
            if file.is_file() and not file.is_symlink() and file != token and ".git" not in file.parts:
                self.assertNotIn(supplied.encode(), file.read_bytes(), str(file))

    def test_guided_copilot_recheck_prompts_after_skipped_and_malformed_entry(self):
        self.env.pop("COPILOT_GITHUB_TOKEN")
        malformed = "synthetic invalid credential"
        supplied = "fixture-copilot-recheck-credential"
        self.env["TRANSCRIPT_TOKEN_SHA256"] = sha256(supplied.encode()).hexdigest()

        def recheck_after_skip():
            self.provision_copilot_policy()
            return "recheck"

        answers = [*CUSTOM_SETTINGS, ("Model for the reviewer card worker", ""), (REVIEWER_EFFORT, ""),
                   (COPILOT_TOKEN_PROMPT, ""), (COPILOT_ACTION, recheck_after_skip),
                   (COPILOT_TOKEN_PROMPT, malformed), (COPILOT_ACTION, "recheck"),
                   (COPILOT_TOKEN_PROMPT, supplied)]
        status, transcript = self.guided_local(answers, failure="copilot-credential")
        self.assertEqual(0, status, transcript)
        self.assert_in_order(transcript, COPILOT_TOKEN_PROMPT, "Configure COPILOT_GITHUB_TOKEN", COPILOT_ACTION,
                             COPILOT_TOKEN_PROMPT, "Enter one Copilot-authorized token on a single line.",
                             COPILOT_ACTION, COPILOT_TOKEN_PROMPT, "Copilot preflight passed")
        self.assertNotIn(malformed, transcript)
        self.assertNotIn(supplied, transcript)
        self.assertEqual(supplied + "\n", (self.root / COPILOT_TOKEN).read_text())
        self.assertEqual([["copilot", ["auto"]]] * 2, [call for call in self.calls() if call[0] == "copilot"])
        self.assertEqual("agent: copilot\n", (self.root / PROJECT / WORKER).read_text())

    def test_repeat_setup_preflights_legacy_pending_choice_using_the_sandbox(self):
        status, transcript = self.unattended("--workflow-repo", "")
        self.assertEqual(0, status, transcript)
        project = self.root / PROJECT
        worker = project / WORKER
        worker.write_text("agent: copilot\nmodel: previous-model\nhost_mode: true\nprompt: Keep this guidance\n")
        original = worker.read_bytes()

        status, repeat = self.unattended(installer=True)
        self.assertEqual(0, status, repeat)
        self.assertIn("reviewer has a retired Copilot setting", repeat)
        self.assertEqual(original, worker.read_bytes())
        self.assertFalse(any(stage == "copilot" for stage, _ in self.calls()))

        pending = self.root / PENDING_WORKERS
        pending.write_text(json.dumps({"reviewer": ["copilot", "fusion", sha256(original).hexdigest(), True, "max"]}))
        status, resumed = self.unattended(installer=True)
        self.assertEqual(0, status, resumed)
        self.assert_in_order(resumed, "Pending Copilot choices for reviewer now use the native sandbox",
                             "Resuming pending worker choices", "Copilot preflight passed")
        self.assertEqual([["copilot", ["fusion", "max"]]], [call for call in self.calls() if call[0] == "copilot"])
        self.assertEqual("agent: copilot\nmodel: fusion\nprompt: Keep this guidance\neffort: max\n", worker.read_text())
        self.assertFalse(pending.exists())

    def test_guided_deferral_preserves_an_existing_preset_and_refuses_to_replace_later_edits(self):
        status, transcript = self.unattended("--workflow-repo", "")
        self.assertEqual(0, status, transcript)
        preset = self.root / PROJECT / WORKER
        preset.write_text("# Current preset\nmodel: current-codex\n")
        original = preset.read_bytes()
        setup = 'bash "$1" init --copilot-worker reviewer'
        args = (self.root / TEMPLATE / "install.sh",)
        status, deferred = run_terminal_command(self.area, self.env | {"TRANSCRIPT_FAILURE": "copilot-policy"},
                                                setup, args, [*GUIDED_SETUP[:3], ("Dashboard port on this host", ""),
                                                              (MODEL_REVIEW, ""), (COPILOT_ACTION, "defer")])
        self.assertEqual(0, status, deferred)
        self.assertIn("Managed Copilot isolation requires an administrator policy", deferred)
        self.assertEqual(original, preset.read_bytes())
        preset.write_text("# Edited preset\nmodel: operator-codex\n")
        edited = preset.read_bytes()
        status, failed = self.unattended(installer=True)
        self.assertEqual(1, status, failed)
        self.assertIn("changed since the pending worker choices were entered", failed)
        self.assertEqual(edited, preset.read_bytes())
        self.assertTrue((self.root / PENDING_WORKERS).exists())

    def test_rerun_reviews_saved_overrides_and_unattended_flags_stay_explicit(self):
        status, transcript = self.unattended("--workflow-repo", "")
        self.assertEqual(0, status, transcript)
        saved = {
            ".hermes-local/kanban-workflow/default-codex-model": "saved-codex\n",
            ".hermes-local/profiles/developer/config.yaml": "model: {provider: openai-codex, default: saved-hermes}\n",
            ".hermes-local/profiles/reviewer/config.yaml": "model: {provider: openrouter, default: saved-reviewer}\n",
            ".hermes-local/profiles/coordinator/config.yaml": "model: {provider: openrouter}\n",
            ".hermes-local/profiles/architect/config.yaml": "model: saved-legacy-architect\n",
            ".hermes-local/profiles/custom/config.yaml": "model: {provider: openrouter, default: saved-custom-hermes}\n",
            f"{PROJECT}/developer/worker.yaml": "# Keep this comment\nmodel: saved-developer-worker\n",
            f"{PROJECT}/reviewer/worker.yaml": "agent: copilot\nmodel: saved-reviewer-worker\n",
            f"{PROJECT}/custom/worker.yaml": "prompt: Keep this custom worker prompt.\n",
        }
        for relative, content in saved.items():
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        status, guided = run_piped_bootstrap(
            self.area, self.env, ("--parent", self.root),
            [*GUIDED_SETUP[:3], ("Dashboard port on this host", "")],
        )
        self.assertEqual(0, status, guided)
        self.assert_in_order(guided, "Proposed model and worker settings",
                             "Setup keeps saved provider and model choices.",
                             "developer — openai-codex / saved-hermes", "reviewer — openrouter / saved-reviewer",
                             "coordinator — openrouter / model resolved by Hermes",
                             "architect — provider resolved by Hermes / saved-legacy-architect",
                             "custom — openrouter / saved-custom-hermes",
                             "developer — codex / saved-developer-worker", "reviewer — copilot / saved-reviewer-worker",
                             "custom — codex / saved-codex", "saved-codex for Codex or auto for Copilot",
                             "Project initialized.", "Check Hermes credentials for each profile's provider.",
                             "For openai-codex, check the shared Hermes login.")
        self.assertNotIn(MODEL_REVIEW, guided)
        self.assertNotIn("Synthetic managed Copilot check", guided)
        status, unattended = self.unattended("--copilot-worker", "architect", "--copilot-worker", "architect",
                                             "--enable-field-service-upstream", installer=True)
        self.assertEqual(0, status, unattended)
        self.assertNotIn("Proposed model and worker settings", unattended)
        self.assertNotIn("GitHub App for this deployment", unattended)
        self.assertIn("upstream: true", (self.root / ".hermes-local/kanban-workflow/field-service.yaml").read_text())
        self.assertEqual("agent: copilot\n", (self.root / PROJECT / "architect/worker.yaml").read_text())
        self.assertEqual([["copilot", ["auto"]]], [call for call in self.calls() if call[0] == "copilot"])
        for relative, content in saved.items():
            self.assertEqual(content, (self.root / relative).read_text(), relative)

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
        policy = self.root / PROJECT / "codex-sandbox.yaml"
        self.assertTrue(policy.is_file())
        self.assertIn("Using the existing shared workflow template", repeat)
        self.assertIn("Using the existing project workflow repository", repeat)
        self.assertIn("Using the existing workflow Python environment", repeat)
        self.assertNotIn("Cloning", repeat)
        self.assertEqual(["template", "hermes", "venv", "pip", "board", "workflow",
                          "hermes", "pip", "board", "workflow"],
                         [stage for stage, _ in self.calls()])

    def test_existing_sandbox_policy_stops_init_until_repaired(self):
        header = "version: 1\nfilesystem: read-only\n"
        valid = f"{header}network:\n  enabled: false\n  domains: {{}}\n"
        invalid = (
            (f"{valid}unfinished: [{SECRET}\n", "must contain valid YAML"),
            (f"{header}network: !!float {SECRET}\n", "must contain valid YAML"),
            (f"{header}network:\n  enabled: false\n", "network.domains is required and must be a mapping"),
            (f"{valid}  mode: {SECRET}\n", "network.mode is unsupported"),
            (f"{valid}{SECRET}: extra\n", "Policy has an unexpected key at mapping entry 4"),
            (valid.replace("enabled: false", f"enabled: {SECRET}"), "network.enabled must be a boolean"),
            (valid.replace("domains: {}", f"domains: [{SECRET}]"), "network.domains must be a mapping"),
        )
        for guided in (True, False):
            with self.subTest(guided=guided):
                self.root = self.area / ("guided" if guided else "unattended")
                checkout = self.root / PROJECT
                checkout.mkdir(parents=True)
                self.git(checkout, "init", "-b", "main")
                policy = checkout / "codex-sandbox.yaml"
                home = self.root / ".hermes-local"

                def run_init():
                    args = ("--workflow-repo", "", "--workflow-branch", "main")
                    if guided:
                        return run_piped_bootstrap(self.area, self.env, ("--parent", self.root, *args), KEEP_SETTINGS)
                    return self.unattended(*args)

                for content, diagnostic in invalid:
                    with self.subTest(diagnostic=diagnostic):
                        policy.write_text(content, encoding="utf-8")
                        self.git(checkout, "add", policy.name)
                        self.git(checkout, "commit", "-m", "Synthetic sandbox policy")
                        head = self.git(checkout, "rev-parse", "HEAD")
                        self.calls_file.unlink(missing_ok=True)
                        status, transcript = run_init()
                        self.assertEqual(1, status, transcript)
                        self.assert_concise(transcript)
                        self.assert_in_order(transcript, "Installing workflow Python dependencies", "Installation failed",
                                             "shared sandbox policy for managed Codex and Copilot workers",
                                             str(policy), diagnostic, "network.enabled: false", "network.domains: {}")
                        for later in ("Project workflow branch:", "GitHub App for this deployment",
                                      "Proposed model and worker settings", "Project initialized."):
                            self.assertNotIn(later, transcript)
                        self.assertFalse({"board", "workflow"} & {stage for stage, _ in self.calls()})
                        self.assertEqual(head, self.git(checkout, "rev-parse", "HEAD"))
                        self.assertEqual("main", self.git(checkout, "branch", "--list", "--format=%(refname:short)"))
                        self.assertEqual("", self.git(checkout, "status", "--porcelain"))
                        self.assertEqual(content, policy.read_text(encoding="utf-8"))
                        for artifact in ("kanban-workflow/workprompts-root", "kanban-workflow/field-service.yaml",
                                         "dashboard.env"):
                            self.assertFalse((home / artifact).exists(), artifact)

                # Retry in the same checkout with the operator's corrected policy.
                valid_with_comment = "# Keep this project policy.\n" + valid
                policy.write_text(valid_with_comment, encoding="utf-8")
                self.git(checkout, "add", policy.name)
                self.git(checkout, "commit", "-m", "Repair synthetic sandbox policy")
                status, transcript = run_init()
                self.assertEqual(0, status, transcript)
                self.assertIn("Project initialized.", transcript)
                self.assertTrue(self.git(checkout, "branch", "--show-current").startswith("hermes-project/"))
                self.assertEqual(valid_with_comment, policy.read_text(encoding="utf-8"))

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

    def test_unattended_resume_before_binding_uses_the_original_repository_and_branch(self):
        seed = self.seed_project(remote=True)
        args = ("--workflow-repo", PROJECT_URL, "--workflow-branch", SEED_BRANCH)
        status, baseline = self.unattended(*args)
        self.assertEqual(0, status, baseline)
        self.assertEqual(1, baseline.count("Project initialized."))

        self.root = self.area / "early 'interruption' with spaces"
        status, failed = self.unattended(*args, failure="pip")
        self.assertEqual(25, status, failed)
        self.assert_concise(failed)
        self.assertIn("checkout has not been bound", failed)
        self.assertTrue((self.root / PENDING).is_file())
        self.assertFalse((self.root / BINDING).exists())
        checkout = self.root / PROJECT
        self.assertEqual(SEED_BRANCH, self.git(checkout, "branch", "--show-current"))
        self.assertEqual(seed, self.git(checkout, "rev-parse", "HEAD"))
        self.assertEqual(1, len(self.pushes()))
        command = self.recovery_command(failed)
        self.assertIn("--non-interactive", command)
        self.assertIn(f"--workflow-repo {PROJECT_URL} --workflow-branch {SEED_BRANCH}", command)
        (self.root / TEMPLATE / "source-sentinel.txt").write_text("Keep the installed source.\n")

        status, resumed = self.command(command)
        self.assertEqual(0, status, resumed)
        self.assertEqual(1, (failed + resumed).count("Project initialized."))
        self.assertNotIn("Cloning", resumed)
        branch = self.git(checkout, "branch", "--show-current")
        writes = [self.pushes()[0], f"HEAD:refs/heads/{branch}"]
        self.assert_recovered(checkout, seed, branch, True, writes)

    def test_cancelled_repository_prompt_can_resume_with_local_git(self):
        branch_prompt = "Policy starting branch [main]: "
        status, failed = run_piped_bootstrap(
            self.area, self.env, ("--parent", self.root),
            [("Project workflow policy repository (", ""), (branch_prompt, "two words"), (branch_prompt, b"\x04")],
        )
        self.assertEqual(1, status, failed)
        self.assert_in_order(failed, branch_prompt, "Enter a valid Git branch name", branch_prompt,
                             "Installation cancelled.")
        self.assertTrue((self.root / PENDING).is_file())
        self.assertFalse((self.root / PROJECT).exists())
        command = self.recovery_command(failed)
        self.assertIn("--workflow-repo ''", command)
        status, resumed = run_terminal_command(self.area, self.env, command, (),
                                               [("Policy starting branch", ""), *KEEP_SETTINGS])
        self.assertEqual(0, status, resumed)
        self.assertNotIn("Project workflow policy repository (", resumed)
        self.assertEqual(1, (failed + resumed).count("Project initialized."))
        self.assertFalse((self.root / PENDING).exists())

    def test_worker_failure_after_app_import_resumes_without_repeating_saved_steps(self):
        for remote in (False, True):
            with self.subTest(remote=remote):
                self.root = self.area / ("remote interruption's directory" if remote else "local interruption's directory")
                seed = self.seed_project(remote)
                source = PROJECT_URL if remote else ""
                interrupted_root = self.root
                self.root = self.area / f"normal installation {remote}"
                flags = ("--workflow-repo", source, "--workflow-branch", SEED_BRANCH)
                status, baseline = self.unattended(*flags)
                self.assertEqual(0, status, baseline)
                self.assertEqual(1, baseline.count("Project initialized."))
                self.root = interrupted_root
                before_pushes = self.pushes()
                pem = self.area / "synthetic app key.pem"
                pem.write_bytes(subprocess.check_output(["openssl", "genrsa", "1024"], stderr=subprocess.DEVNULL))
                saved_key = self.root / APP_KEY
                field_service = self.root / ".hermes-local/kanban-workflow/field-service.yaml"
                checkout = self.root / PROJECT
                remaining = [
                    *GUIDED_SETUP[3:], *CUSTOM_MODELS, ("Hermes model for the field_service profile", ""),
                    *CUSTOM_WORKERS, ("Model for the reviewer card worker (blank inherits auto)", "synthetic-model"),
                    (REVIEWER_EFFORT, ""),
                ]
                consent = [(PUBLICATION_PROMPT, "yes")] if remote else []
                guided = [
                    *consent,
                    ("Publish Field Service drafts to shared upstream", ""),
                    ("Install Field Service updates here", "yes"),
                    ("GitHub App for this deployment", "import"),
                    ("Local GitHub App PEM path", str(pem)),
                    *remaining, (COPILOT_ACTION, b"\x04"),
                ]
                failing_env = self.env | {"TRANSCRIPT_FAILURE": "copilot"}
                status, failed = run_piped_bootstrap(self.area, failing_env, ("--parent", self.root, *flags), guided)
                self.assertEqual(1, status, failed)
                self.assert_concise(failed, limit=9000)
                self.assert_in_order(
                    failed, "Installed the GitHub App PEM", "Proposed model and worker settings",
                    "reviewer — copilot / synthetic-model", "Synthetic Copilot preflight failed",
                    "Worker preset changes are still unsaved.", "Installation cancelled.", "Project workflow binding saved",
                    "Field Service settings are saved.", "A GitHub App key is installed locally.",
                    "Dashboard settings are still unsaved.", "The default Codex model is still unsaved.",
                    "GitHub App publication access is unverified.",
                )
                self.assertNotIn("-----BEGIN", failed)
                self.assertFalse((self.root / "env.sh").exists())
                self.assertTrue((self.root / PENDING).exists())
                self.assertEqual(saved_key.read_bytes(), pem.read_bytes())
                key_inode = saved_key.stat().st_ino
                self.assertIn("downstream: true", field_service.read_text())
                field_inode = field_service.stat().st_ino
                self.assertFalse((checkout / WORKER).exists())
                self.assertFalse((checkout / "developer/worker.yaml").exists())
                branch = self.git(checkout, "branch", "--show-current")
                writes = before_pushes + ([f"HEAD:refs/heads/{branch}"] if remote else [])
                self.assertEqual(writes, self.pushes())
                (self.root / TEMPLATE / "source-sentinel.txt").write_text("Keep the installed source.\n")

                command = self.recovery_command(failed)
                self.assertNotIn("--workflow-repo", command)
                self.assertNotIn("--workflow-branch", command)
                pem.unlink()
                status, failed_again = run_terminal_command(self.area, failing_env, command, (),
                                                            [*consent, *remaining, (COPILOT_ACTION, b"\x04")])
                self.assertEqual(1, status, failed_again)
                self.assertTrue((self.root / PENDING).exists())
                self.assertFalse((checkout / WORKER).exists())
                self.assertEqual(writes, self.pushes())

                if remote:
                    status, unattended_failure = self.unattended("--copilot-worker", "reviewer", failure="copilot",
                                                                 installer=True)
                    self.assertEqual(1, status, unattended_failure)
                    command = self.recovery_command(unattended_failure)
                    self.assertIn("--non-interactive --copilot-worker reviewer", command)
                    self.assertFalse((checkout / WORKER).exists())
                    self.assertEqual(writes, self.pushes())
                    status, resumed = self.command(command + " <&-")
                else:
                    status, resumed = run_terminal_command(self.area, self.env, self.recovery_command(failed_again), (),
                                                           remaining)
                self.assertEqual(0, status, resumed)
                self.assertEqual(1, (failed + failed_again + resumed).count("Project initialized."))
                for transcript in (failed_again, resumed):
                    self.assertNotIn("GitHub App for this deployment", transcript)
                    self.assertNotIn("Publish Field Service drafts to shared upstream", transcript)
                    self.assertNotIn("Install Field Service updates here", transcript)
                self.assertEqual(key_inode, saved_key.stat().st_ino)
                self.assertEqual(field_inode, field_service.stat().st_ino)
                preset = (checkout / WORKER).read_text()
                self.assertIn("agent: copilot", preset)
                if not remote:
                    self.assertIn("model: synthetic-model", preset)
                self.assert_recovered(checkout, seed, branch, remote, writes)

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
