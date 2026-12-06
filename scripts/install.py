"""Configure this checkout as an isolated Hermes Kanban workspace."""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import site
import subprocess
import sys
import tempfile
import sqlite3

TEMPLATE = Path(__file__).resolve().parents[1]
sys.path.insert(1, str(TEMPLATE / "workflow"))

from cron_setup import ensure_default_jobs
from github_app_setup import (PROJECT_KEY, configure_github_app, read_project_config, validate_private_key,
                              validate_project_config)
from hermes_dashboard import (PORT_ENV, DashboardPortInUse, dashboard_running, parse_port,
                              read_dashboard_settings, ssh_defaults)


from project import (
    HOME_NAME, PLAIN_REPOSITORY_FILE, WORKSPACE_NAME, PROJECT_REF_FILE, PROJECT_SOURCE_FILE, approved_file, approved_manifest,
    approved_ref,
    bind_workspace, default_workspace, deployment_home, environment, github_repo, hermes,
    installation_lock, migrate_workspace, plain_workspace, prepare_repositories, register, register_workspace,
    require_dedicated_install_parent, run_git, validate_git_workspace, validate_workspace, verify_registration,
    verify_workspace_registration, write_runtime_text,
)
from profile_names import installed_profile_names
from runtime_packages import PROFILE_DISTRIBUTIONS
from template_guard import protect_if_deployed
from workprompts import prompt_commit, register as register_workprompts
from workprompts import registered_repository
from workspace_setup import (
    DEPLOYMENT_NAMES, ORIGIN_REFS, TEMPLATE_NAME, WORKPROMPTS_NAME, acquire_workspace, acquire_workprompts,
    branch_name, destination_key, github_clone_url, publish_workprompts,
    workprompts_destination,
)


FRESH_INSTALL_PENDING = Path("kanban-workflow/fresh-install-pending")
MIN_CODEX = (0, 172, 0)
HERMES_PROVIDER = "openai-codex"
DEFAULT_NETWORK_DOMAINS = (
    "api.github.com",
    "github.com",
    "index.crates.io",
    "plugins-artifacts.gradle.org",
    "plugins.gradle.org",
    "static.crates.io",
)


def check_prerequisites(workspace):
    env = environment(workspace)
    missing = [name for name in ("bash", "flock", "git", "hermes", "codex", "python3")
               if not shutil.which(name, path=env.get("PATH"))]
    if sys.version_info < (3, 9):
        missing.append("Python 3.9 or later")
    if any(importlib.util.find_spec(module) is None for module in ("venv", "ensurepip")):
        missing.append("Python venv with pip support (python3-venv on Debian/Ubuntu)")
    if missing:
        raise RuntimeError("Missing prerequisites: " + ", ".join(missing))

    probe(env, "hermes", "-p", "default", "pm", "install", "--help")
    version = re.search(r"\bcodex-cli (\d+)\.(\d+)\.(\d+)", probe(env, "codex", "--version"))
    if not version or tuple(map(int, version.groups())) < MIN_CODEX:
        raise RuntimeError("Codex CLI 0.172.0 or later is required.")
    return env


def probe(env, *command):
    result = subprocess.run(command, env=env, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    if result.returncode:
        raise RuntimeError(f"{shlex.join(command)} failed:\n{result.stdout.strip()}")
    return result.stdout


def check_hermes_features(env, project):
    if "--isolated" not in probe(env, "hermes", "-p", "default", "dashboard", "--help"):
        raise RuntimeError("Upgrade Hermes to a version with hermes dashboard --isolated support.")
    probe(env, "hermes", "-p", "default", "kanban", "boards", "set-default-workdir", "--help")
    if project:
        probe(env, "hermes", "-p", "default", "project", "bind-board", "--help")
        if "--project" not in probe(env, "hermes", "-p", "default", "kanban", "create", "--help"):
            raise RuntimeError("Upgrade Hermes to a version with project-linked Kanban cards.")


def profile_model(home, profile, env):
    if not (home / "profiles" / profile / "config.yaml").is_file():
        return None
    result = subprocess.run(
        ["hermes", "-p", profile, "config", "get", "model", "--json"],
        env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True,
    )
    if result.returncode:
        return None
    try:
        model = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if isinstance(model, dict) and model.get("provider") == HERMES_PROVIDER:
        return model.get("default")
    return None


def ask(label, default, validate=str):
    prompt = f"{label} [{default}]" if default else label
    while True:
        value = input(f"{prompt}: ").strip() or str(default)
        try:
            return validate(value)
        except ValueError as error:
            print(error, file=sys.stderr)


def access_mode(value):
    value = value.lower()
    if value not in ("local", "ssh"):
        raise ValueError("Enter local or ssh.")
    return value


def ssh_host(value):
    if not re.fullmatch(r"[\w:.%\-]+", value, re.ASCII):
        raise ValueError("Enter a hostname, SSH alias, or IP address.")
    return value


def ssh_user(value):
    if not re.fullmatch(r"[\w.][\w.\-]*", value, re.ASCII):
        raise ValueError("Enter the username used to sign in to the Hermes host.")
    return value


def codex_model_id(value):
    if len(value.split()) != 1 or value.startswith("-"):
        raise ValueError("Enter a single Codex model ID.")
    return value


def select_dashboard(settings):
    inferred_mode = "ssh" if settings.get("HERMES_DASHBOARD_SSH_HOST") or os.environ.get("SSH_CONNECTION") else "local"
    mode = ask("Dashboard access (local/ssh)", settings.get("HERMES_DASHBOARD_ACCESS") or inferred_mode,
               access_mode)
    settings["HERMES_DASHBOARD_ACCESS"] = mode
    if mode == "ssh":
        host, ssh_port, user = ssh_defaults()
        settings["HERMES_DASHBOARD_SSH_HOST"] = ask(
            "SSH hostname or IP (as seen by your client)", settings.get("HERMES_DASHBOARD_SSH_HOST") or host,
            ssh_host,
        )
        settings["HERMES_DASHBOARD_SSH_USER"] = ask(
            "SSH username", settings.get("HERMES_DASHBOARD_SSH_USER") or user, ssh_user,
        )
        settings["HERMES_DASHBOARD_SSH_PORT"] = str(ask(
            "SSH server port", settings.get("HERMES_DASHBOARD_SSH_PORT") or ssh_port, parse_port,
        ))
        forward_port = ask(
            "Forwarded port on your client (optional)", settings.get("HERMES_DASHBOARD_FORWARD_PORT") or "",
            lambda value: str(parse_port(value)) if value else "",
        )
        if forward_port:
            settings["HERMES_DASHBOARD_FORWARD_PORT"] = forward_port


def select_dashboard_port(settings, home):
    current = settings.get(PORT_ENV, "")
    choice = "Enter to keep, off for CLI-only" if current else "choose a free port, Enter for CLI-only"

    def validate(value):
        if not value or value.lower() == "off":
            return ""
        port = parse_port(value)
        try:
            dashboard_running(home, port)
        except (DashboardPortInUse, OSError) as error:
            raise ValueError(f"{error} Choose another dashboard port.") from error
        return str(port)

    port = ask(f"Dashboard port on this host ({choice})", current, validate)
    if port:
        settings[PORT_ENV] = port
    else:
        settings.pop(PORT_ENV, None)


def save_settings(settings_file, settings):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=settings_file.parent, delete=False) as output:
        temp = Path(output.name)
        try:
            for key, value in settings.items():
                output.write(f"{key}={shlex.quote(value)}\n")
            output.close()
            temp.replace(settings_file)
        finally:
            temp.unlink(missing_ok=True)


def refresh_workflow(workspace, env, models=None, codex_model=None):
    home = deployment_home(workspace)
    if models is None and env.get("HERMES_TEMPLATE_UPDATE_COMMIT"):
        from template_update import verify_runtime_capture

        verify_runtime_capture(TEMPLATE, home)
    venv_python = home / "workflow-venv" / "bin" / "python"
    if not venv_python.is_file():
        raise ValueError(f"Workflow Python is missing at {venv_python}. Run ./install.sh init.")
    command = [str(venv_python), str(TEMPLATE / "workflow" / "kanban.py"), "install"]
    if models is None:
        command.extend(("--refresh", "--provider", HERMES_PROVIDER))
    else:
        command.extend(("--provider", HERMES_PROVIDER, "--codex-model", codex_model))
        for profile, model in models.items():
            command.extend(("--profile-model", profile, model))
    subprocess.run(command, cwd=workspace, env=env, check=True)


def initialize_workflow(workspace, env):
    home = deployment_home(workspace)
    subprocess.run(["hermes", "-p", "default", "pm", "install"], cwd=workspace, env=env, check=True)
    venv = home / "workflow-venv"
    venv_python = venv / "bin" / "python"
    if not venv_python.is_file():
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    subprocess.run(
        [str(venv_python), "-m", "pip", "install", "-r", str(TEMPLATE / "workflow" / "requirements.txt")],
        env=env, check=True,
    )
    site.addsitedir(str(venv / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"))


def install_root_launcher(workspace, home, *, script="env.sh"):
    parent = home.parent
    if home != workspace.parent / HOME_NAME:
        return None
    action, source, source_message = {
        "env.sh": ("shell", "env.sh", "Run ./env.sh to open the project shell. Type exit to return."),
        "update.sh": ("update", "update.sh", "Run ./update.sh to update the Hermes Kanban deployment."),
        "session.sh": ("session", "workflow/session.sh", "Run ./session.sh to open a project session."),
        "quota.sh": ("quota", "quota.sh", "Run ./quota.sh to show the current Codex quota."),
    }[script]
    launcher = parent / script
    template_script = shlex.quote(os.path.relpath(TEMPLATE / source, parent))
    marker = "# Hermes Kanban session launcher.\n" if script == "session.sh" else ""
    contents = f'''#!/usr/bin/env bash
# Copyright (c) 2026
# Generated by the Hermes Kanban installer.
{marker}
if [[ -z ${{BASH_VERSION-}} || ${{BASH_SOURCE[0]}} != "$0" ]]; then
    printf '{source_message}\\n' >&2
    return 1
fi

set -euo pipefail
root=$(CDPATH= cd -- "$(dirname -- "${{BASH_SOURCE[0]}}")" && pwd -P)
exec "$root"/{template_script} --deployment-root "$root" "$@"
'''.encode("utf-8")
    try:
        if not launcher.exists() and not launcher.is_symlink():
            with tempfile.NamedTemporaryFile(dir=parent, prefix=".hermes-env-", delete=True) as staged:
                staged.write(contents)
                staged.flush()
                os.fchmod(staged.fileno(), 0o755)
                try:
                    os.link(staged.name, launcher)
                except FileExistsError:
                    pass
                else:
                    return launcher
        if (not launcher.is_symlink() and launcher.is_file()
                and launcher.read_bytes() == contents and os.access(launcher, os.X_OK)):
            return launcher
        print(f"Using the template {action} command because {launcher} is already occupied.", file=sys.stderr)
    except OSError as error:
        print(f"Using the template {action} command because the root launcher is unavailable ({error}).", file=sys.stderr)
    return None


def shell_entry_command(workspace, launcher):
    directory = launcher.parent if launcher else TEMPLATE
    command = ["./env.sh"]
    if launcher is None and workspace != TEMPLATE:
        command.append(str(workspace))
    return f"{shlex.join(['cd', str(directory)])} && {shlex.join(command)}"


def show_next_steps(workspace, settings_file, project, launcher=None):
    print(f"\nWorkspace prepared. Dashboard settings saved to {settings_file}")
    print("\nOpen the project shell.")
    print(f"  {shell_entry_command(workspace, launcher)}")
    print("Your prompt will show (hermes). Type exit to return to your previous shell.")
    print("\nCheck the shared Hermes login for the Hermes profiles.")
    print(f"  hermes -p default auth status {HERMES_PROVIDER}")
    print("If Hermes is logged out, sign in once for the profiles.")
    print(f"  hermes -p default auth add {HERMES_PROVIDER} --type oauth")
    print("\nCheck the Codex CLI login used to do the work on cards.")
    print("  codex login status")
    print("\nSign in to Codex if it is logged out.")
    print("  codex login")
    if project:
        print("\nIf the workspace gateway is stopped, start it to run the scheduled jobs.")
    else:
        print("\nIf the workspace gateway is stopped, start it and leave it running.")
    print("  hermes gateway run")


def model_settings(home, env, non_interactive):
    installed = set(installed_profile_names(home))
    model_file = home / "kanban-workflow" / "default-codex-model"
    codex_default = "gpt-6.2-sol"
    saved_codex = model_file.is_file()
    codex = (model_file.read_text().strip() if saved_codex else "") or codex_default
    prompt_codex = not non_interactive and not saved_codex
    if not non_interactive and (PROFILE_DISTRIBUTIONS.keys() - installed or prompt_codex):
        print(
            "A Hermes profile has its own model, skills, and memory.\n"
            "Workflow jobs sent to Codex use a separate model."
        )

    models = {}
    for profile, distribution in PROFILE_DISTRIBUTIONS.items():
        default = distribution.model
        if profile in installed:
            models[profile] = profile_model(home, profile, env) or default
        else:
            models[profile] = default if non_interactive else ask(f"Hermes model for the {profile} profile", default)
    if prompt_codex:
        codex = ask("Codex agent model for workflow jobs", codex_default, codex_model_id)
    return models, codex


def check_managed_runtime(workspace, *, manifest):
    home = deployment_home(workspace)
    if manifest and (not (home / PROJECT_REF_FILE).is_file() or not (home / PROJECT_SOURCE_FILE).is_file()):
        raise ValueError("Trusted project settings are missing. Run ./install.sh init.")
    for artifact in ("workflow-venv/bin/python", "kanban-workflow/kanban.py"):
        if not (home / artifact).is_file():
            raise ValueError(f"Missing installed workflow file: {home / artifact}. Run ./install.sh init.")


def default_sandbox_policy():
    module_path = Path(__file__).resolve().parents[1] / "workflow" / "worker_sandbox.py"
    spec = importlib.util.spec_from_file_location("worker_sandbox", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    policy = module.DEFAULT_POLICY
    return {**policy, "network": {**policy["network"], "enabled": True,
                                  "domains": dict.fromkeys(DEFAULT_NETWORK_DOMAINS, "allow")}}


def configure_workprompts(workspace, home, new_checkout=None):
    current = registered_repository(home)
    if current is not None:
        if new_checkout is not None and current != new_checkout:
            raise ValueError(f"This Hermes deployment already uses project workflow checkout {current}")
        return workprompts_destination(workspace, TEMPLATE, current)
    if new_checkout is None:
        raise ValueError(f"No project workflow checkout is bound to the existing Hermes deployment at {home}")
    destination = workprompts_destination(workspace, TEMPLATE, workspace.parent / WORKPROMPTS_NAME)
    if destination != new_checkout:
        raise ValueError(f"The project workflow checkout must be at {destination}")
    validate_git_workspace(destination)
    path = register_workprompts(home, destination)
    print(f"Project workflow prompts are stored at {path}.")
    return path


def default_app_repositories(workspace, manifest):
    if manifest:
        targets = [manifest["workspace"], *manifest.get("repositories", [])]
        return sorted({github_repo(target["url"]) for target in targets})
    origin = run_git(workspace, "config", "--local", "--get", "remote.origin.url")
    if origin.returncode == 0:
        try:
            return [github_repo(origin.stdout.rstrip("\n"))]
        except ValueError:
            pass
    return []


def select_github_app(workspace, home, manifest):
    try:
        current = read_project_config(home)
    except (OSError, ValueError) as error:
        print(f"Could not read the existing GitHub App settings. {error}", file=sys.stderr)
        current = None
    host_key = home / PROJECT_KEY
    key_exists = host_key.exists() or host_key.is_symlink()
    choices = ("create", "configure", "import", "skip") if current else ("create", "configure", "skip")
    default = "import" if current and not key_exists else "skip"

    def choice(value):
        value = value.casefold()
        if value == "keep":
            value = "skip"
        if value not in choices:
            raise ValueError(f"Choose {'/'.join(choices)}.")
        return value

    action = ask(f"GitHub App for PR and report publication ({'/'.join(choices)})", default, choice)
    if action == "skip":
        if not current or not key_exists:
            print("GitHub App publication is unavailable until App settings and a host PEM key are configured.")
        return

    if action == "import":
        config = current
    else:
        print("GitHub App settings: https://github.com/settings/apps")
        if action == "create":
            print("Register the App in your browser: https://github.com/settings/apps/new")
            print("For an organization, open its Settings, Developer settings, GitHub Apps.")
            print("Use the project's GitHub repository URL as the Homepage URL.")
            print("Registration guide: https://docs.github.com/en/apps/creating-github-apps/"
                  "registering-a-github-app/registering-a-github-app")
        print("Turn off the webhook. Grant Contents and Pull requests read/write under Repository permissions.")
        print("Grant Workflows write only where the App publishes changes under .github/workflows/.")
        defaults = current or {}
        identity = defaults if action == "configure" else {}

        def app_id(value):
            if not re.fullmatch(r"[1-9][0-9]*", value) and value != identity.get("app_id"):
                raise ValueError("Enter the numeric App ID from GitHub App settings.")
            return value

        def app_slug(value):
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", value):
                raise ValueError("Enter the App slug from its GitHub URL, without the [bot] suffix.")
            return value

        def repositories(value):
            entries = re.split(r"[,\s]+", value.strip())
            repos = [github_repo(entry) for entry in entries]
            if len(set(repos)) != len(repos):
                raise ValueError("List each GitHub repository once.")
            return repos

        config = {"app_id": ask("GitHub App ID (numeric)", identity.get("app_id", ""), app_id),
                  "slug": ask("GitHub App slug (without [bot])", identity.get("slug", ""), app_slug)}
        allowed = defaults.get("repositories") or default_app_repositories(workspace, manifest)
        config["repositories"] = ask("GitHub repositories for App publication (owner/repo, comma-separated)",
                                     ", ".join(allowed), repositories)

        config = validate_project_config(config)
        print(f"Install the App for the chosen repositories: https://github.com/apps/{config['slug']}/installations/new")
        print(f"In Install App, select only these repositories: {', '.join(config['repositories'])}.")

    replacing = key_exists and (current is None or config["app_id"] != current["app_id"])
    if not key_exists or replacing or action == "import":
        print("The Hermes host uses the PEM to request short-lived GitHub App installation tokens.")
        print("In the App settings, open Credentials → Key pairs → New key. Enter the downloaded PEM's local path.")
        print("Key guide: https://docs.github.com/en/apps/creating-github-apps/"
              "authenticating-with-a-github-app/managing-private-keys-for-github-apps")
    blank_action = "skip this change" if replacing else "keep current key" if key_exists else "defer"
    key_path = ask(f"Local GitHub App PEM path (Enter to {blank_action})", "",
                   lambda value: validate_private_key(Path(value).expanduser()) if value else None)
    if key_path is None and (replacing or action == "import"):
        if replacing:
            print("A different App ID requires its own PEM. Kept the existing App settings and key.")
        elif not key_exists:
            print("GitHub App publication is unavailable until a host PEM key is installed.")
        return
    try:
        revision = configure_github_app(home, config, key_path=key_path, key_only=action == "import")
    except (OSError, ValueError) as error:
        print(f"GitHub App setup could not finish. {error}", file=sys.stderr)
        return
    if action != "import":
        print(f"GitHub App settings recorded locally at {revision}.")
    if key_path is not None:
        print("Installed the GitHub App PEM in the host credentials directory.")
    elif not key_exists:
        print("GitHub App publication is unavailable until a host PEM key is installed.")


def check_deployment(workspace, manifest):
    check_managed_runtime(workspace, manifest=manifest)
    prompts = registered_repository(deployment_home(workspace))
    if prompts is None:
        raise ValueError(f"No project workflow checkout is bound to the existing Hermes deployment at {workspace}")
    workprompts_destination(workspace, TEMPLATE, prompts)
    prompt_commit(prompts)
    if manifest:
        prepare_repositories(workspace, manifest)
        return verify_registration(workspace, manifest)
    return verify_workspace_registration(workspace)


def configure_cron_jobs(workspace):
    for job, status in ensure_default_jobs(workspace).items():
        print(f"{status.capitalize()} the {job.replace('-', ' ').capitalize()} cron job.")
    print("View the schedules and next run times in the project shell with `hermes -p default cron list`.")


def install(workspace, manifest, mode, non_interactive, legacy, project_ref, *, workprompts=None, workflow_branch=None):
    external = not legacy and mode == "init" and workspace != TEMPLATE
    home = deployment_home(workspace, external=external)
    if mode == "init":
        require_dedicated_install_parent(home)
    if not legacy and mode != "update":
        if manifest:
            validate_workspace(workspace, manifest, home=home)
        else:
            validate_git_workspace(workspace)
    if mode == "check":
        if legacy:
            raise ValueError(f"No installed project workspace at {workspace}")
        project_id = check_deployment(workspace, manifest)
        board = manifest["board"] if manifest else plain_workspace(workspace)["board"]
        print(f"Hermes project {project_id} is bound to board {board} at {workspace}")
        return
    if not external:
        env = check_prerequisites(workspace)
    if mode == "update":
        if not home.is_dir():
            raise ValueError(f"Deployment is missing at {home}. Run ./install.sh init.")
        with installation_lock(workspace):
            check_hermes_features(env, not legacy)
            if not legacy:
                check_managed_runtime(workspace, manifest=manifest)
            elif not (home / "kanban-workflow/kanban.py").is_file():
                raise ValueError(f"No installed standalone workflow at {home}")
            if not legacy:
                configure_workprompts(workspace, home)
            refresh_workflow(workspace, env)
            launcher = install_root_launcher(workspace, home)
            install_root_launcher(workspace, home, script="update.sh")
            install_root_launcher(workspace, home, script="session.sh")
            install_root_launcher(workspace, home, script="quota.sh")
            protect_if_deployed(TEMPLATE, workspace, home)
            if not legacy:
                configure_cron_jobs(workspace)
        print(f"Updated managed workflow files in {home}")
        print("\nOpen the project shell.")
        print(f"  {shell_entry_command(workspace, launcher)}")
        print("\nIf the Hermes gateway is running, restart it after active runs finish.")
        print("  hermes gateway restart")
        if not legacy:
            print("\nIf the workspace gateway is stopped, start it to run the scheduled jobs.")
            print("  hermes gateway run")
        return
    with installation_lock(workspace, external=external) as home:
        if not legacy:
            bind_workspace(workspace, home)
        pending = home / FRESH_INSTALL_PENDING
        if workprompts is not None:
            write_runtime_text(pending, "pending\n")
        if manifest:
            # Serialize ref selection with init, and refuse a raced change to the trusted ref.
            approved_ref(workspace, project_ref)
        if external:
            env = check_prerequisites(workspace)
        initialize_workflow(workspace, env)
        if workprompts is not None and workflow_branch is not None:
            publish_workprompts(workprompts, workflow_branch, sandbox_policy=default_sandbox_policy())
            print(f"Project workspace for card worktrees is {workspace}.")
        if not legacy:
            configure_workprompts(workspace, home, workprompts)
            if not non_interactive:
                select_github_app(workspace, home, manifest)
        settings_file = home / "dashboard.env"
        settings = read_dashboard_settings(settings_file)
        previous_settings = settings.copy()
        settings_exist = settings_file.is_file()
        if non_interactive or (settings_exist and not legacy):
            settings.setdefault("HERMES_DASHBOARD_ACCESS", "local")
        else:
            select_dashboard(settings)
        if not non_interactive:
            select_dashboard_port(settings, home)
        env = environment(workspace)
        check_hermes_features(env, not legacy)
        models, codex_model = model_settings(home, env, non_interactive)
        if manifest:
            prepare_repositories(workspace, manifest, clone=True)
        refresh_workflow(workspace, env, models, codex_model)
        if manifest:
            pin = home / PROJECT_REF_FILE
            source = home / PROJECT_SOURCE_FILE
            if not pin.exists():
                hermes(workspace, "config", "set", "kanban.dispatch_in_gateway", "false")
            if not source.exists():
                repo = manifest["workspace"]
                source.write_text(github_repo(repo.get("source_url", repo["url"])) + "\n", encoding="utf-8")
            if not pin.exists():
                pin.write_text(project_ref + "\n", encoding="utf-8")
            project_id = register(workspace, manifest)
            print(f"Hermes project {project_id} is bound to board {manifest['board']}")
        elif not legacy:
            if plain_workspace(workspace) is None:
                hermes(workspace, "config", "set", "kanban.dispatch_in_gateway", "false")
            project_id = register_workspace(workspace)
            print(f"Hermes project {project_id} is bound to board {plain_workspace(workspace)['board']}")
        if not settings_exist or settings != previous_settings:
            save_settings(settings_file, settings)
        launcher = install_root_launcher(workspace, home)
        install_root_launcher(workspace, home, script="update.sh")
        install_root_launcher(workspace, home, script="session.sh")
        install_root_launcher(workspace, home, script="quota.sh")
        protect_if_deployed(TEMPLATE, workspace, home)
        if not legacy:
            configure_cron_jobs(workspace)
        if workprompts is not None:
            pending.unlink()
    show_next_steps(workspace, settings_file, not legacy, launcher)


def select_project(args, *, interactive):
    parent = TEMPLATE.parent
    install_parent = os.environ.get("HERMES_INSTALL_PARENT")
    if install_parent and Path(install_parent).resolve(strict=True) != parent:
        raise ValueError(f"HERMES_INSTALL_PARENT must match the template's parent directory {parent}")
    require_dedicated_install_parent(parent / HOME_NAME)
    if interactive and not install_parent:
        print(
            "Hermes Kanban Workflow setup\n"
            f"{parent} will contain the Hermes runtime and the two project checkouts.\n"
            f"  {WORKSPACE_NAME}/ supplies code and AGENTS.md to Kanban worktrees.\n"
            f"  {WORKPROMPTS_NAME}/ supplies role prompts and project policy.\n"
            "Setup commits missing role prompts and sandbox settings and pushes them when you select a GitHub workflow repository.",
            flush=True,
        )

    def setting(key, label, validate, default=""):
        value = getattr(args, key)
        if value is None:
            return ask(label, default, validate) if interactive else validate(default)
        return validate(value)

    def repository(value):
        return github_clone_url(value) if value else None

    workspace_repo = setting("workspace_repo", "Project workspace repository "
                             "(source code, GitHub owner/repo or URL, press Enter for a new local Git repository)", repository)
    workspace_branch = setting("workspace_branch", "Project workspace branch", branch_name, "main")
    workflow_repo = setting("workflow_repo", "Project workflow prompts repository "
                            "(role prompts and policy, GitHub owner/repo or URL, press Enter for a new local Git repository)", repository)
    workflow_branch = setting("workflow_branch", "Project workflow prompts branch", branch_name, "main")
    if args.project_ref and workspace_repo is None:
        raise ValueError("--project-ref requires a GitHub project workspace repository.")
    destination = parent / WORKSPACE_NAME
    prompts = workprompts_destination(destination, TEMPLATE, parent / WORKPROMPTS_NAME)
    workspace = acquire_workspace(parent, workspace_repo, workspace_branch)
    acquire_workprompts(prompts, workflow_repo, workflow_branch)
    return workspace, prompts, workflow_branch


def ensure_project_ref(workspace, ref):
    if run_git(workspace, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").returncode == 0:
        return
    validate_git_workspace(workspace)
    origin = run_git(workspace, "config", "--local", "--get", "remote.origin.url")
    if origin.returncode:
        raise ValueError(f"Set a GitHub origin on {workspace} to fetch the trusted project definition")
    github_repo(origin.stdout.rstrip("\n"))
    branch = ref.removeprefix(ORIGIN_REFS)
    subprocess.run(
        ["git", "-C", str(workspace), "fetch", "--no-tags", "--no-recurse-submodules", "origin",
         f"refs/heads/{branch}:{ref}"], check=True,
    )


def delegate_template_update(workspace, home):
    if TEMPLATE.name != TEMPLATE_NAME or workspace == TEMPLATE or home != TEMPLATE.parent / HOME_NAME:
        return None
    commit = os.environ.get("HERMES_TEMPLATE_UPDATE_COMMIT")
    if commit:
        current = run_git(TEMPLATE, "rev-parse", "--verify", "HEAD^{commit}")
        if current.returncode == 0 and current.stdout.strip() == commit:
            return None

    # Older installed wrappers fast-forwarded the template before reaching this installer.
    from template_update import update

    return update(TEMPLATE, workspace, legacy_entry=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("init", "update", "check", "migrate"), nargs="?")
    parser.add_argument("workspace", type=Path, nargs="?", help="project Git checkout")
    parser.add_argument("--project-ref", help="trusted refs/remotes/origin/<branch> for manifest-based init or migration")
    parser.add_argument("--clone-components", action="store_true", help="clone missing component repositories during migration")
    parser.add_argument("--workspace-repo", help="GitHub repository containing the project source code, or an empty value for local Git")
    parser.add_argument("--workspace-branch", help="branch of the project workspace repository (default: main)")
    parser.add_argument("--workflow-repo", help="GitHub repository containing role prompts and project policy, or an empty value for local Git")
    parser.add_argument("--workflow-branch", help="branch of the project workflow repository (default: main)")
    parser.add_argument("--non-interactive", action="store_true", help="use defaults for new settings")
    argv = sys.argv[1:] if argv is None else argv
    args = parser.parse_args(argv)
    repository_flags = ("workspace_repo", "workspace_branch", "workflow_repo", "workflow_branch")
    requested_repositories = any(getattr(args, flag) is not None for flag in repository_flags)
    if args.mode == "migrate" and args.project_ref is None:
        parser.error("migrate requires --project-ref")
    if args.clone_components and args.mode != "migrate":
        parser.error("--clone-components requires migrate")
    if args.mode in ("update", "check", "migrate") and requested_repositories:
        parser.error("Repository and branch flags are for fresh init. Existing deployments keep their bindings.")
    try:
        interactive = not args.non_interactive and sys.stdin.isatty()
        selected = args.workspace.resolve(strict=True) if args.workspace is not None else default_workspace(TEMPLATE)
        if selected != TEMPLATE and destination_key(selected.name) in DEPLOYMENT_NAMES:
            raise ValueError(f"{selected} is reserved for the Hermes installation. Choose a separate project workspace.")
        workspace = selected
        home = deployment_home(workspace)
        pending = home / FRESH_INSTALL_PENDING
        if pending.is_symlink():
            raise ValueError(f"The installation recovery marker must be a regular file inside {home}")
        incomplete = pending.is_file()
        if incomplete and args.mode in ("update", "check", "migrate"):
            raise ValueError(f"Finish the interrupted setup with ./install.sh init at {home.parent} first")
        legacy_installed = home.parent == workspace and (home / "kanban-workflow/kanban.py").is_file()
        registered = not incomplete and ((home / PLAIN_REPOSITORY_FILE).is_file()
                                         or (home / PROJECT_REF_FILE).is_file() or legacy_installed)
        prompts = None
        workflow_branch = None
        if args.mode in (None, "init") and not registered:
            if args.workspace is not None:
                raise ValueError("Fresh setup takes repository choices and branches. Omit the workspace path.")
            if not interactive:
                missing = ["--" + flag.replace("_", "-") for flag in ("workspace_repo", "workflow_repo")
                           if getattr(args, flag) is None]
                if missing:
                    raise ValueError("Unattended setup requires " + ", ".join(missing))
            workspace, prompts, workflow_branch = select_project(args, interactive=interactive)
            home = deployment_home(workspace)
        elif requested_repositories:
            raise ValueError("Existing deployments keep their repository bindings. Use ./install.sh update.")
        if args.mode == "migrate":
            check_managed_runtime(workspace, manifest=None)
            with installation_lock(workspace):
                installed_policy = home / "kanban-workflow" / "project.py"
                if (not installed_policy.is_file()
                        or installed_policy.read_bytes() != (TEMPLATE / "scripts" / "project.py").read_bytes()):
                    raise ValueError("Update the installed workflow from this template before migration")
                project_id = migrate_workspace(workspace, args.project_ref, clone=args.clone_components)
            print(f"Hermes project {project_id} uses the trusted project definition at {args.project_ref}")
            return 0
        plain = plain_workspace(workspace)
        pin = home / PROJECT_REF_FILE
        manifest_mode = not plain and (args.project_ref is not None or pin.exists() or pin.is_symlink())
        if args.project_ref is not None and (plain or args.mode in ("check", "update")):
            parser.error("Use migrate --project-ref for an existing plain deployment, or init --project-ref for a new one")
        if args.mode == "update":
            delegated = delegate_template_update(workspace, home)
            if delegated is not None:
                return delegated
        legacy = not manifest_mode and not plain and (
            workspace == TEMPLATE or args.mode == "update" and home.parent == workspace
        )
        manifest = None
        project_ref = None
        if manifest_mode:
            project_ref = approved_ref(workspace, args.project_ref)
            if args.project_ref is not None:
                ensure_project_ref(workspace, project_ref)
            manifest, revision = approved_manifest(workspace, ref=project_ref)
            for doc in manifest.get("authoritative_docs", []):
                approved_file(workspace, revision, doc)
        options = {"workprompts": prompts}
        if workflow_branch is not None:
            options["workflow_branch"] = workflow_branch
        install(workspace, manifest, args.mode or "init", not interactive, legacy, project_ref, **options)
    except (EOFError, KeyboardInterrupt):
        print("\nInstallation cancelled.", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as error:
        print(f"Installation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
