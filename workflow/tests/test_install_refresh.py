# Copyright (c) 2026

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from deployment import environment
import install
import kanban
from runtime_packages import PROJECT_FILES, WORKFLOW_FILES, distribution_yaml
import workprompts

sys.path.insert(0, str(kanban.SOURCE / "code"))
from proxy_cron import effective_jobs


class InstallRefreshTest(unittest.TestCase):
    def test_refresh_provisions_the_comment_parser_before_running_workflow_code(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            home = install.deployment_home(root)
            python = home / "workflow-venv/bin/python"
            python.parent.mkdir(parents=True)
            python.touch()
            env = {"HERMES_HOME": str(home)}
            with patch.object(install.subprocess, "run", side_effect=[SimpleNamespace(returncode=1), None]) as run, \
                    patch.object(install, "run_stage") as stage:
                install.refresh_workflow(root, env)
            self.assertEqual([
                call([str(python), "-c", "import markdown_it"], env=env, capture_output=True),
                call([str(python), str(install.TEMPLATE / "workflow/kanban.py"), "install",
                      "--refresh", "--provider", install.HERMES_PROVIDER], cwd=root, env=env, check=True),
            ], run.call_args_list)
            self.assertEqual(
                [str(python), "-m", "pip", "install", "-r", str(install.TEMPLATE / "workflow/requirements.txt")],
                stage.call_args.args[2],
            )

    def test_project_update_refreshes_managed_files_and_preserves_local_state(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp).resolve()
            self.check_refresh(workspace)

    def check_refresh(self, workspace):
        home = workspace / ".hermes-local"
        project = workprompts.initialize(workspace / install.WORKPROMPTS_NAME, templates={
            "architect": "Plan for the local deployment.",
            "coordinator": "Respect the local release freeze.",
        })
        (project / "cron.yaml").write_text("""jobs:
  tactical:
    elements:
      cards:
        append_prompts: [local-cards.md]
""")
        (project / "local-cards.md").write_text("Map only issues assigned to the local deployment.\n")
        app_settings = {"app_id": "123", "slug": "fixture-app", "installation_id": 321}
        (project / "github-app.yaml").write_text(json.dumps({**app_settings, "repositories": ["example/old"]}))
        workprompts._git(project, "add", "cron.yaml", "local-cards.md", "github-app.yaml")
        workprompts._git(project, "commit", "-m", "Set project-specific scheduling guidance")
        workprompts.register(home, project)
        project_revision = workprompts.prompt_commit(project)
        saved = {
            "config.yaml": b"kanban:\n  dispatch_in_gateway: false\n",
            "dashboard.env": b"HERMES_DASHBOARD_PORT=9120\n",
            "auth.json": b'{"sentinel": "local Hermes credentials"}\n',
            "codex/auth.json": b'{"sentinel": "local Codex credentials"}\n',
            "codex/config.toml": b'default_permissions = "operator-chosen"\n',
            "kanban-workflow/default-codex-model": b"custom-codex-model\n",
            "kanban-workflow/github-app.yaml": b'{"sentinel": "local App configuration"}\n',
            "kanban-workflow/credentials/github-app.pem": b"synthetic App key",
            "kanban-workflow/project-ref": b"refs/remotes/origin/main\n",
            "kanban-workflow/project-source": b"example/workspace\n",
            "kanban/boards/example/board.json": b'{"project_id":"p_existing","name":"Project"}\n',
            "kanban/boards/example/kanban.db": b"existing Kanban history",
            "profiles/architect/projects.db": b"existing project registry",
            "profiles/architect/memories/MEMORY.md": b"Verified architecture notes.\n",
            "profiles/architect/skills/operator-custom/SKILL.md": b"An operator's custom skill.\n",
            "profiles/custom-planning/config.yaml": (b"platform_toolsets:\n  cli: [terminal, file]\n"
                                                     b"terminal:\n  shell_init_files: [/custom/init.sh]\n"),
            "profiles/custom-planning/SOUL.md": b"An operator's custom prompt.\n",
            "profiles/opted-out/config.yaml": b"plugins:\n  disabled: [hermes-kanban-role]\n",
            "scripts/hermes-kanban-architect.sh": b"An existing launcher for a scheduled profile.\n",
        }
        roles = ("developer", "reviewer", "coordinator", "architect")
        for role in roles:
            provider = "openrouter" if role == "coordinator" else "openai-codex"
            saved[f"profiles/{role}/config.yaml"] = f"model:\n  provider: {provider}\n  default: operator-selected\n".encode()
            saved[f"profiles/{role}/skills/.usage.json"] = json.dumps({
                "operator-custom": {"pinned": True, "uses": 7},
                f"hermes-kanban-{role}": {"locked": True, "uses": 3},
            }, indent=4).encode() + b"\n"
        saved["profiles/architect/config.yaml"] += (b"platform_toolsets:\n  cli: [hermes_kanban_role, hermes_workprompt, web]\n"
                                                    b"  local: [terminal, file]\n")
        for relative, content in saved.items():
            path = home / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        for role in ("architect", "coordinator"):
            plugin = home / "profiles" / role / "plugins" / "hermes-kanban-role"
            plugin.mkdir(parents=True)
            (plugin / "plugin.yaml").write_text("stale managed plugin")
        for role in roles:
            (home / "profiles" / role / "SOUL.md").write_text("stale managed prompt")
            distribution = home / "kanban-workflow" / "profiles" / role
            distribution.mkdir(parents=True)
            (distribution / "distribution.yaml").write_text(distribution_yaml(role))
            (distribution / "SOUL.md").write_text("stale managed prompt")
            skill = home / "profiles" / role / "skills" / f"hermes-kanban-{role}"
            skill.mkdir()
            (skill / "SKILL.md").write_text("stale managed skill")
        (home / "kanban-workflow" / "kanban.py").write_text("stale managed launcher")
        python = home / "workflow-venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.touch()

        toolsets = {}
        shell_init = {}
        enabled_plugins = set()

        def hermes_command(argv, *, env):
            self.assertEqual(str(home), env["HERMES_HOME"])
            if argv[1] == "-p":
                if argv[3:5] == ["plugins", "enable"]:
                    enabled_plugins.add((argv[2], argv[5]))
                elif argv[5].startswith("platform_toolsets."):
                    self.assertEqual(["config", "set"], argv[3:5])
                    toolsets[argv[2], argv[5]] = json.loads(argv[6])
                elif argv[5] == "terminal.shell_init_files":
                    shell_init[argv[2]] = json.loads(argv[6])
                else:
                    self.fail(f"Unexpected Hermes config change: {argv}")
                return
            self.assertEqual(["hermes", "profile", "install"], argv[:3])
            self.assertEqual(["--force", "--yes"], argv[4:])
            source = Path(argv[3])
            role = source.name
            self.assertIn(role, roles)
            distribution = source / "distribution.yaml"
            self.assertEqual("  - SOUL.md\n", distribution.read_text().split("distribution_owned:\n")[1])
            (home / "profiles" / role / "SOUL.md").write_bytes((source / "SOUL.md").read_bytes())

        def run_workflow(argv, *, env, cwd=None, check=False, capture_output=False):
            self.assertEqual(str(python), argv[0])
            if argv[1:] == ["-c", "import markdown_it"]:
                self.assertTrue(capture_output)
                return SimpleNamespace(returncode=0)
            self.assertEqual(workspace, cwd)
            self.assertTrue(check)
            self.assertEqual(["install", "--refresh"], argv[2:4])
            preflight.assert_called_once_with(install.TEMPLATE, home)
            with patch.dict("os.environ", env, clear=True), patch.object(sys, "argv", argv[1:]), \
                    patch.object(kanban.os, "umask"):
                self.assertEqual(0, kanban.main())

        preflight = Mock()
        with ExitStack() as context:
            context.enter_context(patch.dict("os.environ", {"HERMES_TEMPLATE_UPDATE_COMMIT": "a" * 40}))
            context.enter_context(patch.dict(sys.modules, {"template_update": SimpleNamespace(verify_runtime_capture=preflight)}))
            context.enter_context(patch.object(install, "prepare_board", return_value="example"))
            context.enter_context(patch.object(install, "ensure_default_jobs"))
            dispatch = context.enter_context(patch.object(install, "configure_native_dispatch"))
            runner = Mock(side_effect=run_workflow)
            context.enter_context(patch.object(install, "subprocess", SimpleNamespace(run=runner)))
            context.enter_context(patch.object(kanban.shutil, "which", return_value="/test/bin/tool"))
            command = context.enter_context(patch.object(kanban, "command", side_effect=hermes_command))
            context.enter_context(redirect_stdout(StringIO()))
            install.install(workspace, "update", True)
        self.assertEqual(2, runner.call_count)
        dispatch.assert_called_once()
        self.assertEqual((home,), dispatch.call_args.args[1:])
        self.assertEqual(21, command.call_count)
        self.assertEqual({
            ("default", "hermes-kanban-workflow"),
            *((role, "hermes-kanban-role") for role in ("default", *roles, "custom-planning")),
        }, enabled_plugins)
        manifest = home / "plugins/hermes-kanban-workflow/dashboard/manifest.json"
        self.assertEqual("/workflow", json.loads(manifest.read_text())["tab"]["path"])
        github_shell = str(home / "kanban-workflow/code/github-shell.sh")
        self.assertEqual({"default", *roles, "custom-planning", "opted-out"}, shell_init.keys())
        self.assertEqual(["/custom/init.sh", github_shell], shell_init["custom-planning"])
        self.assertEqual(["~/.profile", "~/.bash_profile", "~/.bashrc", github_shell], shell_init["architect"])
        expected_toolsets = ["kanban", "terminal", "file", "skills", "hermes_kanban_memory"]
        self.assertEqual(["web", *expected_toolsets], toolsets["architect", "platform_toolsets.cli"])
        plugin = home / "profiles/custom-planning/plugins/hermes-kanban-role"
        self.assertEqual((kanban.SOURCE / "role_plugin.py").read_bytes(), (plugin / "__init__.py").read_bytes())
        self.assertEqual((kanban.SOURCE / "role-plugin.yaml").read_bytes(), (plugin / "plugin.yaml").read_bytes())
        for relative, content in saved.items():
            with self.subTest(path=relative):
                self.assertEqual(content, (home / relative).read_bytes())
        self.assertFalse((workspace / "missing-component").exists())
        for role in roles:
            installed = home / "profiles" / role / "skills" / f"hermes-kanban-{role}" / "SKILL.md"
            if role != "reviewer":
                self.assertFalse(installed.exists())
            else:
                self.assertEqual((kanban.SOURCE / "skills" / role / "SKILL.md").read_bytes(), installed.read_bytes())
            prompt = (kanban.SOURCE / f"{role}.md").read_bytes()
            self.assertEqual(prompt, (home / "profiles" / role / "SOUL.md").read_bytes())
            self.assertEqual(prompt, (home / "kanban-workflow" / "profiles" / role / "SOUL.md").read_bytes())
        runtime = home / "kanban-workflow"
        self.assertEqual(project, workprompts.registered_repository(home))
        self.assertEqual(project_revision, workprompts._git_text(project, "rev-parse", "HEAD^"))
        self.assertEqual("github-app.yaml", workprompts._git_text(project, "diff", "--name-only", project_revision))
        self.assertEqual(app_settings, install.read_yaml(project / "github-app.yaml"))
        for role, expected in (("architect", "Plan for the local deployment."),
                               ("coordinator", "Respect the local release freeze.")):
            self.assertEqual(expected, workprompts.read_prompt(project, role).strip())
        code = runtime / "code"
        for name in ("cron.yaml", "cron-prompts/plan.md", "cron-prompts/cards.md",
                     "cron-prompts/issue-sources/github.md", "cron-prompts/flow.md", "cron-prompts/memory.md"):
            self.assertEqual((kanban.SOURCE / "code" / name).read_bytes(), (code / name).read_bytes())
        jobs = effective_jobs(code, project)
        self.assertEqual("architect", jobs["strategic"]["elements"]["plan"]["profile"])
        cards = jobs["tactical"]["elements"]["cards"]
        self.assertEqual("coordinator", cards["profile"])
        self.assertTrue(cards["prompt"].endswith("Map only issues assigned to the local deployment."))
        memory_skill = "skills/project-memory/SKILL.md"
        self.assertEqual((kanban.SOURCE / "code" / memory_skill).read_bytes(),
                         (runtime / "code" / memory_skill).read_bytes())
        for source, filenames in ((kanban.SOURCE, WORKFLOW_FILES), (install.TEMPLATE / "scripts", PROJECT_FILES)):
            for filename in filenames:
                deployed = runtime / "code" / filename
                self.assertEqual((source / filename).read_bytes(), deployed.read_bytes())
                self.assertEqual(Path("code") / filename, (runtime / filename).readlink())
        env = {**os.environ, "HERMES_KANBAN_HOME": str(workspace / "wrong-home"), "PYTHONDONTWRITEBYTECODE": "1"}
        session = runtime / "cards" / "fixture" / "t_a"
        result = session / "runs" / "1" / "result.json"
        result.parent.mkdir(parents=True)
        result.write_text("{}\n")
        for name in ("codex_runner.py", "kanban.py"):
            with self.subTest(entrypoint=name):
                invocation = subprocess.run(
                    [sys.executable, str(runtime / name), "session", "t_a", "1", "--board", "fixture"],
                    check=True, capture_output=True, text=True, env=env,
                )
                self.assertEqual({"status": "finished", "operator_command": None}, json.loads(invocation.stdout))
        self.assertFalse((workspace / "wrong-home").exists())

    def test_init_and_refresh_configure_distributions_missing_model_settings(self):
        for refresh in (False, True):
            with self.subTest(refresh=refresh), tempfile.TemporaryDirectory() as temp:
                home = Path(temp).resolve()
                (home / "config.yaml").write_text("kanban: {}\n")
                coordinator = home / "profiles" / "coordinator"
                coordinator.mkdir(parents=True)
                provider = "openai-codex" if refresh else "openrouter"
                (coordinator / "config.yaml").write_text(f"model:\n  provider: {provider}\n")
                if refresh:
                    developer = home / "profiles" / "developer"
                    developer.mkdir()
                    (developer / "config.yaml").write_text("model:\n  default: operator-selected\n")

                def hermes_command(argv, *, env):
                    if argv[1:3] == ["profile", "install"]:
                        # A native profile install can copy the distribution without a config.
                        profile = Path(argv[3]).name
                        (home / "profiles" / profile).mkdir(parents=True, exist_ok=True)

                chosen_models = None if refresh else [("architect", "chosen-architect")]
                args = SimpleNamespace(refresh=refresh, provider="openai-codex",
                                       codex_model="worker-model", profile_model=chosen_models)
                with patch.object(kanban, "hermes_home", return_value=home), \
                        patch.object(kanban.shutil, "which", return_value="/test/bin/tool"), \
                        patch.object(kanban, "managed_skill_locked", return_value=True), \
                        patch.object(kanban, "command", side_effect=hermes_command) as command, \
                        redirect_stdout(StringIO()):
                    kanban.cmd_install(args)

                calls = [call.args[0] for call in command.call_args_list]
                changes = {(argv[2], argv[5]): argv[6] for argv in calls
                           if argv[3:5] == ["config", "set"] and argv[5].startswith("model.")}
                providers = {"architect", "reviewer", "developer"}
                self.assertEqual(providers, {role for role, key in changes if key == "model.provider"})
                defaults = {role: default for (role, key), default in changes.items() if key == "model.default"}
                expected = {"architect": "gpt-6.2-sol", "reviewer": "gpt-6.2-sol"}
                if refresh:
                    expected["coordinator"] = "gpt-6.2-sol"
                if not refresh:
                    expected.update(architect="chosen-architect", developer="gpt-6.1-terra")
                self.assertEqual(expected, defaults)
                for role in ("architect", "coordinator", "developer", "reviewer"):
                    self.assertIn(["hermes", "-p", role, "plugins", "enable", "hermes-kanban-role"], calls)
                    self.assertTrue((home / "profiles" / role / "plugins" / "hermes-kanban-role" / "plugin.yaml").is_file())
                self.assertIn(["hermes", "-p", "reviewer", "skills", "install", "sdlc-review", "--yes"], calls)

    def test_existing_unowned_skill_is_rejected_before_profile_staging(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp).resolve()
            skill = home / "profiles" / "reviewer" / "skills" / "hermes-kanban-reviewer"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("operator skill\n")
            with patch.object(kanban, "hermes_home", return_value=home), \
                    patch.object(kanban.shutil, "which", return_value="/test/bin/tool"), \
                    patch.object(kanban, "command") as command:
                with self.assertRaises((ValueError, kanban.WorkflowError)):
                    kanban.cmd_install(SimpleNamespace(refresh=True))
            command.assert_not_called()
            self.assertFalse((home / "kanban-workflow" / "profiles").exists())
            self.assertEqual("operator skill\n", (skill / "SKILL.md").read_text())


class NativeDispatchSettingsTest(unittest.TestCase):
    def test_legacy_config_converges_on_each_install_without_replacing_other_keys(self):
        settings = {"kanban.auto_decompose": "true", "kanban.review_dispatch": "false",
                    "kanban.dispatch_in_gateway": "false", "kanban.max_spawn": "4"}

        def probe(env, *command):
            if command == ("hermes", "-p", "default", "kanban", "boards", "list", "--json"):
                return '[{"slug":"default"}]'
            executable, flag, profile, config, action, key, value = command
            self.assertEqual(("hermes", "-p", "default", "config"), (executable, flag, profile, config))
            if action == "set":
                settings[key] = value
            else:
                self.assertEqual("--json", value)
                return settings[key] + "\n"

        expected = {"kanban.auto_decompose": "false", "kanban.review_dispatch": "true",
                    "kanban.dispatch_in_gateway": "true", "kanban.max_spawn": "4"}
        with patch.object(install, "probe", side_effect=probe):
            install.configure_native_dispatch({}, Path("/unused"))
            self.assertEqual(expected, settings)
            install.configure_native_dispatch({}, Path("/unused"))
            self.assertEqual(expected, settings)

    def test_runtime_missing_review_dispatch_is_rejected_before_config_writes(self):
        with patch.object(install, "probe", side_effect=["true", "null"]) as probe:
            with self.assertRaisesRegex(RuntimeError, "Upgrade Hermes.*kanban.review_dispatch"):
                install.configure_native_dispatch({}, Path("/unused"))
        self.assertEqual(["get", "get"], [call.args[5] for call in probe.call_args_list])


class ManagedSkillLockTest(unittest.TestCase):
    def test_only_unsupported_hermes_allows_an_unlocked_install(self):
        pending = [("reviewer", Path("/unused"), "hermes-kanban-reviewer")]
        stderr = StringIO()
        with patch.object(kanban, "command", side_effect=kanban.WorkflowError(
                "hermes: invalid choice: 'lock'")), redirect_stderr(stderr):
            kanban.lock_managed_skills(pending, {})
        self.assertIn("lacks curator lock", stderr.getvalue())
        with patch.object(kanban, "command", side_effect=kanban.WorkflowError("Hermes is not writable")):
            with self.assertRaisesRegex(kanban.WorkflowError, "not writable"):
                kanban.lock_managed_skills(pending, {})

    @unittest.skipUnless(os.environ.get("TEST_HERMES_PROJECT_CLI") == "1", "requires installed Hermes CLI")
    def test_native_managed_lock_preserves_custom_skill_and_skips_relocking(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp).resolve()
            profile_home = workspace / ".hermes-local" / "profiles" / "reviewer"
            skills = profile_home / "skills"
            skill = "hermes-kanban-reviewer"
            managed = skills / skill / "SKILL.md"
            managed.parent.mkdir(parents=True)
            managed.write_bytes((kanban.SOURCE / "skills" / "reviewer" / "SKILL.md").read_bytes())
            custom_file = skills / "local-decision-process" / "SKILL.md"
            custom_file.parent.mkdir()
            custom = b"---\nname: local-decision-process\ndescription: Local project decisions.\n---\n"
            custom_file.write_bytes(custom)
            settings = "security:\n  allow_lazy_installs: false\n"
            (workspace / ".hermes-local" / "config.yaml").write_text(settings)
            (profile_home / "config.yaml").write_text(settings)
            sidecar = skills / ".usage.json"
            custom_usage = {"locked": False, "pinned": True, "uses": 4}
            sidecar.write_text(json.dumps({"local-decision-process": custom_usage}))
            self.assertFalse(kanban.managed_skill_locked(profile_home, skill))
            env = environment(workspace)
            # A native command initializes dependencies for Hermes launchers that skip setup for --help.
            kanban.command(["hermes", "-p", "default", "kanban", "boards", "list", "--json"], env=env)
            kanban.lock_managed_skills([("reviewer", profile_home, skill)], env)
            self.assertTrue(kanban.managed_skill_locked(profile_home, skill))
            self.assertEqual(custom_usage, json.loads(sidecar.read_bytes())["local-decision-process"])
            self.assertEqual(custom, custom_file.read_bytes())
            usage = sidecar.read_bytes()
            # A managed refresh can replace the skill itself without retouching its usage record.
            kanban.write_file(managed, managed.read_text() + "\n")
            with patch.object(kanban, "command") as command:
                pending = [] if kanban.managed_skill_locked(profile_home, skill) else [("reviewer", profile_home, skill)]
                kanban.lock_managed_skills(pending, environment(workspace))
                command.assert_not_called()
            self.assertEqual(usage, sidecar.read_bytes())
