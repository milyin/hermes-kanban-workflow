"""Configure an isolated Hermes Kanban deployment."""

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
import stat

import install_ui as ui

TEMPLATE = Path(__file__).resolve().parents[1]
sys.path.insert(1, str(TEMPLATE / "workflow"))

from command_approvals import desired_approvals, reconcile_approvals, report_approval_prerequisites
from cron_setup import ensure_default_jobs
from github_app_setup import (PROJECT_KEY, configure_github_app, read_project_config,
                              validate_private_key, validate_project_config)
from hermes_dashboard import (PORT_ENV, DashboardPortInUse, dashboard_running, parse_port,
                              read_dashboard_settings, ssh_defaults)
from install_progress import InstallStageError, failure_cause, matching_failures, run_stage


from deployment import (BOARD_SLUG, UNINSTALLED, board_database, configured_board, deployment_home, environment,
                        hermes,
                        installation_lock, installation_root, prepare_board, read_board, source_checkout)
from project import (github_repo, require_dedicated_install_parent, validate_git_checkout,
                     write_runtime_text)
from project_policy import project_repositories, read_yaml
from model_choices import effort_summary, worker_catalog
from project_setup import choose_worker_pair, describe_catalog, model_options, pick_identifier, proposed_worker
from project_service import disable as disable_project_service
from worker_sandbox import DEFAULT_POLICY, POLICY_PATH, validate_policy
from worker_settings import CODEX_MODEL_FILE, read_worker, validate_worker, worker_launch, worker_path
from field_service_settings import SETTINGS as FIELD_SERVICE_SETTINGS, directions
from profile_names import installed_profile_names, profile_directory, profile_name
from runtime_packages import (BUILTINS, CODE_ROOT, check_parents, info, read_file,
                              profile_distributions, read_state, write_atomic)
from template_guard import protect_if_deployed
from workprompts import edit_lock, initialize, prompt_commit, register as register_workprompts
from workprompts import recorded_repository, registered_repository
from project_branches import configure_branch, git as project_git, installation_branch, project_branch, sync_project_branch
from template_update import PUBLICATION_REPOSITORY
from upgrade_configuration import add_upgrade_options, approval_args, reconcile_upgrade
from workspace_setup import (WORKPROMPTS_NAME, acquire_workprompts, branch_name, current_branch, destination_state,
                             git_commit, github_clone_url, workprompts_destination)


FRESH_INSTALL_PENDING = Path("kanban-workflow/fresh-install-pending")
COPILOT_SETUP_PENDING = Path("kanban-workflow/pending-copilot-workers.json")
APP_SETUP_COMPLETE = "pending\napp-setup-complete\n"
ROOT_LAUNCHERS = ("workflow", "env.sh", "update.sh", "session.sh", "quota.sh", "setup.sh")
GATEWAY_DISPATCH = "dispatch_in_gateway"
DISABLED_GATEWAY_CONFIG = b"kanban:\n  dispatch_in_gateway: false\n"
GATEWAY_SUSPENSION_BLOCK = b"\n# Temporary Hermes Kanban uninstall setting\n" + DISABLED_GATEWAY_CONFIG
MIN_CODEX = (0, 172, 0)
HERMES_PROVIDER = "openai-codex"
DEFAULT_CODEX_MODEL = "gpt-6.2-sol"
CARD_WORKER_PROFILES = ("developer", "reviewer")
APP_PUBLICATION_UNAVAILABLE = (
    "GitHub App publication is unavailable until the App settings, host PEM key, and repository grants "
    "are in place. This includes upstream Field Service drafts. Local Kanban setup can continue."
)
DEFAULT_NETWORK_DOMAINS = (
    "api.github.com",
    "github.com",
    "index.crates.io",
    "plugins-artifacts.gradle.org",
    "plugins.gradle.org",
    "static.crates.io",
)


def check_prerequisites(root):
    env = environment(root)
    missing = [name for name in ("bash", "flock", "git", "hermes", "codex", "python3")
               if not shutil.which(name, path=env.get("PATH"))]
    if sys.version_info < (3, 9):
        missing.append("Python 3.9 or later")
    missing_modules = [module for module in ("venv", "ensurepip") if importlib.util.find_spec(module) is None]
    if missing_modules:
        missing.append("Python venv with pip support (python3-venv on Debian/Ubuntu)")
    if missing:
        instructions = ["Missing prerequisites: " + ", ".join(missing),
                        "This workflow installer requires an existing Hermes installation."]
        if "hermes" in missing:
            instructions.extend((
                "Hermes was not found on the installation PATH. If already installed, add its bin directory to PATH.",
                "Otherwise, install Hermes from your normal shell outside the project:",
                "  curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash -s -- --non-interactive",
                "Open a new terminal, then verify: hermes --version",
            ))
        if missing_modules:
            instructions.extend((
                f"Python {sys.executable} is missing: {', '.join(missing_modules)}. Installing pip alone is insufficient.",
                "On Debian/Ubuntu (including WSL), install venv support for this Python:",
                "  sudo apt update",
                "  sudo apt install python3-venv",
                "For a non-default Python, install its matching venv package or use Python with ensurepip support.",
            ))
        instructions.append("Prerequisite installation instructions: "
                            "https://github.com/milyin/hermes-kanban-workflow/blob/main/INSTALLATION.md#1-prerequisites")
        raise RuntimeError("\n".join(instructions))

    probe(env, "hermes", "-p", "default", "pm", "install", "--help")
    version = re.search(r"\bcodex-cli (\d+)\.(\d+)\.(\d+)", probe(env, "codex", "--version"))
    if not version or tuple(map(int, version.groups())) < MIN_CODEX:
        raise RuntimeError("Codex CLI 0.172.0 or later is required.")
    return env


def probe(env, *command):
    result = subprocess.run(command, env=env, text=True, errors="replace", stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    if result.returncode:
        cause = failure_cause(matching_failures(result.stdout.encode()),
                              "Check the installed command's prerequisites and configuration.")
        raise InstallStageError(shlex.join(command), result.returncode, cause)
    return result.stdout


def check_hermes_features(env):
    if "--isolated" not in probe(env, "hermes", "-p", "default", "dashboard", "--help"):
        raise RuntimeError("Upgrade Hermes to a version with hermes dashboard --isolated support.")
    if "--workspace" not in probe(env, "hermes", "-p", "default", "kanban", "create", "--help"):
        raise RuntimeError("Upgrade Hermes to a version with Kanban scratch workspaces.")


def configure_native_dispatch(env, home, *, gateway_dispatch=True):
    config = ("hermes", "-p", "default", "config")
    settings = {
        "kanban.auto_decompose": "false",
        "kanban.review_dispatch": "true",
        f"kanban.{GATEWAY_DISPATCH}": json.dumps(gateway_dispatch),
    }
    for key in settings:
        try:
            current = probe(env, *config, "get", key, "--json").strip()
        except RuntimeError as err:
            raise RuntimeError("Upgrade Hermes to a runtime with native Kanban dispatch and review settings.\n"
                               f"{err}") from err
        if current not in {"true", "false"}:
            raise RuntimeError(f"Upgrade Hermes to a runtime with native Kanban dispatch and review settings. "
                               f"Expected a boolean for {key}, got {current!r}.")
    from roles import preserve_legacy_holds

    # The gateway scans all live boards. Use the native listing with the same archive filter.
    boards = json.loads(probe(env, "hermes", "-p", "default", "kanban", "boards", "list", "--json"))
    if not isinstance(boards, list) or not boards:
        raise ValueError("Hermes did not return its live Kanban boards. Check board discovery before enabling dispatch.")
    for entry in boards:
        slug = entry.get("slug") if isinstance(entry, dict) else None
        if not isinstance(slug, str) or not BOARD_SLUG.fullmatch(slug):
            raise ValueError(f"Hermes returned an invalid live Kanban board slug: {slug!r}")
        try:
            preserve_legacy_holds(board_database(home, slug))
        except (OSError, sqlite3.Error, ValueError) as err:
            raise ValueError(f"Cannot enable native Kanban dispatch on board {slug!r}. {err}") from err
    for key, value in settings.items():
        probe(env, *config, "set", key, value)
        if probe(env, *config, "get", key, "--json").strip() != value:
            raise RuntimeError(f"Hermes did not apply {key}={value}. Check deployment configuration overrides.")


def ssh_host(value):
    if not re.fullmatch(r"[\w:.%\-]+", value, re.ASCII):
        raise ValueError("Enter a hostname, SSH alias, or IP address.")
    return value


def ssh_user(value):
    if not re.fullmatch(r"[\w.][\w.\-]*", value, re.ASCII):
        raise ValueError("Enter the username used to sign in to the Hermes host.")
    return value


def codex_model_id(value):
    if len(value.split()) != 1 or value.startswith("-") or not value.isprintable():
        raise ValueError("Enter a single Codex model ID.")
    return value


def select_dashboard(settings):
    inferred_mode = "ssh" if settings.get("HERMES_DASHBOARD_SSH_HOST") or os.environ.get("SSH_CONNECTION") else "local"
    mode = ui.choose("Dashboard access", ("local", "ssh"),
                     default=settings.get("HERMES_DASHBOARD_ACCESS") or inferred_mode)
    settings["HERMES_DASHBOARD_ACCESS"] = mode
    if mode == "ssh":
        host, ssh_port, user = ssh_defaults()
        settings["HERMES_DASHBOARD_SSH_HOST"] = ui.ask(
            "SSH hostname or IP (as seen by your client)", settings.get("HERMES_DASHBOARD_SSH_HOST") or host,
            ssh_host,
        )
        settings["HERMES_DASHBOARD_SSH_USER"] = ui.ask(
            "SSH username", settings.get("HERMES_DASHBOARD_SSH_USER") or user, ssh_user,
        )
        settings["HERMES_DASHBOARD_SSH_PORT"] = str(ui.ask(
            "SSH server port", settings.get("HERMES_DASHBOARD_SSH_PORT") or ssh_port, parse_port,
        ))
        forward_port = ui.ask(
            "Forwarded port on your client (optional)", settings.get("HERMES_DASHBOARD_FORWARD_PORT") or "",
            lambda value: str(parse_port(value)) if value else "",
        )
        if forward_port:
            settings["HERMES_DASHBOARD_FORWARD_PORT"] = forward_port


def select_dashboard_port(settings, home):
    current = settings.get(PORT_ENV, "")
    choice = ("Enter keeps the saved port, off disables startup"
              if current else "choose a free port, Enter skips dashboard startup")

    def validate(value):
        if not value or value.lower() == "off":
            return ""
        port = parse_port(value)
        try:
            dashboard_running(home, port)
        except (DashboardPortInUse, OSError) as error:
            raise ValueError(f"{error} Choose another dashboard port.") from error
        return str(port)

    port = ui.ask(f"Dashboard port on this host ({choice})", current, validate)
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


def refresh_workflow(root, env, models=None, codex_model=None, *, verbose=False):
    home = deployment_home(root)
    venv_python = home / "workflow-venv" / "bin" / "python"
    if not venv_python.is_file():
        raise ValueError(f"Workflow Python is missing at {venv_python}. Run ./install.sh init.")
    if subprocess.run([str(venv_python), "-c", "import markdown_it"], env=env, capture_output=True).returncode:
        install_workflow_requirements(venv_python, env, verbose=verbose)
        load_workflow_site(home)
    command = [str(venv_python), str(TEMPLATE / "workflow" / "kanban.py"), "install"]
    if models is None:
        command.extend(("--refresh", "--provider", HERMES_PROVIDER))
    else:
        command.extend(("--provider", HERMES_PROVIDER, "--codex-model", codex_model))
        for profile, model in models.items():
            command.extend(("--profile-model", profile, model))
    subprocess.run(command, cwd=root, env=env, check=True)


def initialize_workflow(root, env, *, verbose=False):
    home = deployment_home(root)
    run_stage(
        "Installing Hermes runtime dependencies", f"in {home}",
        ["hermes", "-p", "default", "pm", "install"], cwd=root, env=env, verbose=verbose,
        fallback="Check Hermes package manager prerequisites and access to its package sources.",
    )
    venv = home / "workflow-venv"
    venv_python = venv / "bin" / "python"
    if not venv_python.is_file():
        run_stage(
            "Creating the workflow Python environment", f"at {venv}",
            [sys.executable, "-m", "venv", str(venv)], verbose=verbose,
            fallback="Check Python venv support and write permissions.",
        )
    else:
        ui.progress(f"Using the existing workflow Python environment at {venv}.")
    install_workflow_requirements(venv_python, env, verbose=verbose)
    load_workflow_site(home)


def install_workflow_requirements(venv_python, env, *, verbose=False):
    run_stage(
        "Installing workflow Python dependencies", f"in {venv_python.parents[1]}",
        [str(venv_python), "-m", "pip", "install", "-r", str(TEMPLATE / "workflow" / "requirements.txt")],
        env=env, verbose=verbose, fallback="Check the workflow requirements and access to the package index.",
    )


def load_workflow_site(home):
    for directory in (home / "workflow-venv" / "lib").glob("python*/site-packages"):
        site.addsitedir(str(directory))


def root_launcher(script):
    action, source, source_message = {
        "workflow": ("workflow", "scripts/workflow", "Run ./workflow --help to list available commands."),
        "env.sh": ("shell", "env.sh", "Run ./env.sh to open the project shell. Type exit to return."),
        "update.sh": ("update", "update.sh", "Run ./update.sh to update the Hermes Kanban deployment."),
        "session.sh": ("session", "workflow/session.sh", "Run ./session.sh to open a project session."),
        "quota.sh": ("quota", "quota.sh", "Run ./quota.sh to show the current Codex quota."),
        "setup.sh": ("setup", "setup.sh", "Run ./setup.sh to configure workers and cron."),
    }[script]
    template_script = f".hermes-local/kanban-workflow/{script}"
    previous_target = f".hermes-kanban-workflow/{source}"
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
    return action, contents, contents.replace(template_script.encode(), previous_target.encode(), 1)


def install_root_launcher(home, *, script="env.sh"):
    parent = home.parent
    launcher = parent / script
    action, contents, legacy_contents = root_launcher(script)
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
        if (not launcher.is_symlink() and launcher.is_file()
                and launcher.read_bytes() == legacy_contents):
            write_atomic(launcher, contents, 0o755)
            return launcher
        ui.progress(f"Using the template {action} command because {launcher} is already occupied.")
    except OSError as error:
        ui.progress(f"Using the template {action} command because the root launcher is unavailable ({error}).")
    return None


def uninstall_marker(home):
    marker = home / UNINSTALLED
    check_parents(home, marker)
    return marker if info(marker) is not None else None


def saved_gateway_dispatch(marker):
    contents = read_file(marker)[0]
    if contents == b"Hermes Kanban workflow uninstalled\n":
        return None  # The earlier marker did not change native gateway configuration.
    try:
        state = json.loads(contents)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Invalid uninstall marker at {marker}") from error
    if (not isinstance(state, dict) or set(state) != {"had_config", "dispatch"}
            or type(state["had_config"]) is not bool
            or (state["dispatch"] is not None and type(state["dispatch"]) is not bool)
            or (not state["had_config"] and state["dispatch"] is not None)):
        raise ValueError(f"Invalid uninstall marker at {marker}")
    return state


def blank_gateway_config(contents):
    return all(not line or line.startswith(b"#")
               for line in map(bytes.strip, contents.removeprefix(b"\xef\xbb\xbf").splitlines()))


def retained_config_comments(contents):
    before, suspension, after = contents.partition(GATEWAY_SUSPENSION_BLOCK)
    comments = before + after
    return comments if suspension and blank_gateway_config(comments) else None


def gateway_dispatch_setting(root, home):
    path = home / "config.yaml"
    if info(path) is None:
        return None
    contents, _ = read_file(path)
    if blank_gateway_config(contents):
        return None
    if contents == DISABLED_GATEWAY_CONFIG or retained_config_comments(contents) is not None:
        return False

    load_workflow_site(home)
    try:
        import yaml
    except ModuleNotFoundError as error:
        if error.name != "yaml":
            raise
        raise ValueError(f"PyYAML is required to read {path}. Restore the workflow Python dependencies.") from error
    try:
        settings = yaml.safe_load(contents)
    except (UnicodeError, yaml.YAMLError) as error:
        raise ValueError(f"{path} must contain valid YAML") from error
    if settings is None:
        return None
    if not isinstance(settings, dict):
        raise ValueError(f"Expected a settings mapping in {path}")
    kanban = settings.get("kanban", {})
    if not isinstance(kanban, dict):
        raise ValueError(f"Expected a Kanban settings mapping in {path}")
    if GATEWAY_DISPATCH not in kanban:
        return None

    value = kanban[GATEWAY_DISPATCH]
    if type(value) is bool:
        return value
    if isinstance(value, str):
        # Hermes also accepts the YAML 1.1 booleans y and n, which PyYAML reads as strings.
        effective = native_gateway_dispatch(root)
        if effective in {"true", "false"}:
            return effective == "true"
    raise ValueError(f"Expected a boolean for kanban.{GATEWAY_DISPATCH} in {path}")


def native_gateway_dispatch(root):
    return hermes(root, "config", "get", f"kanban.{GATEWAY_DISPATCH}", "--json", capture=True).strip()


def suspend_gateway_dispatch(root, home, marker):
    path = home / "config.yaml"
    previous = gateway_dispatch_setting(root, home)
    if marker is None or saved_gateway_dispatch(marker) is None:
        state = {"had_config": info(path) is not None, "dispatch": previous}
        write_atomic(home / UNINSTALLED, json.dumps(state).encode() + b"\n", 0o600)

    if info(path) is None:
        # An interrupted install can lack both the config and a working Hermes CLI.
        write_atomic(path, DISABLED_GATEWAY_CONFIG, 0o600)
        return
    contents, _ = read_file(path)
    if blank_gateway_config(contents):
        # Hermes replaces comment-only documents on a config write. Keep the text and
        # add only the temporary gate so reinstall can remove it without a rewrite.
        write_atomic(path, contents + GATEWAY_SUSPENSION_BLOCK, stat.S_IMODE(path.lstat().st_mode))
        return
    if contents == DISABLED_GATEWAY_CONFIG or retained_config_comments(contents) is not None:
        return
    if previous is not False:
        hermes(root, "config", "set", f"kanban.{GATEWAY_DISPATCH}", "false")
        if gateway_dispatch_setting(root, home) is not False:
            raise ValueError("Hermes did not save the disabled native gateway dispatch setting.")
    if native_gateway_dispatch(root) != "false":
        raise ValueError("Hermes did not disable native gateway dispatch.")


def restore_gateway_dispatch(root, home, state):
    path = home / "config.yaml"
    current = gateway_dispatch_setting(root, home)
    previous = state["dispatch"]
    if current is previous:
        return
    if previous is None:
        contents, _ = read_file(path)
        comments = retained_config_comments(contents)
        if not state["had_config"] and contents == DISABLED_GATEWAY_CONFIG:
            path.unlink()
        elif comments is not None:
            write_atomic(path, comments, stat.S_IMODE(path.lstat().st_mode))
        else:
            hermes(root, "config", "unset", f"kanban.{GATEWAY_DISPATCH}")
    else:
        hermes(root, "config", "set", f"kanban.{GATEWAY_DISPATCH}", json.dumps(previous))
    if gateway_dispatch_setting(root, home) is not previous:
        raise ValueError("Hermes did not restore the previous native gateway dispatch setting.")


def workflow_aliases(home):
    state = read_state(home)
    if state is None:
        return
    owned = state["files"] | (state["pending_files"] or {})
    for name in sorted(BUILTINS):
        target = Path("code") / name
        if (CODE_ROOT / name).as_posix() in owned:
            yield home / CODE_ROOT.parent / name, target


def uninstall(root):
    home = deployment_home(root)
    with installation_lock(root):
        marker = uninstall_marker(home)
        disable_project_service(home)
        aliases = list(workflow_aliases(home))
        suspend_gateway_dispatch(root, home, marker)
        for path, target in aliases:
            if path.is_symlink() and path.readlink() == target:
                path.unlink()
                ui.write(f"Removed {path.relative_to(root)}")
            elif info(path) is not None:
                ui.write(f"Kept occupied {path.relative_to(root)}")
        for script in ROOT_LAUNCHERS:
            path = root / script
            details = info(path)
            if details is None:
                continue
            _, current, legacy = root_launcher(script)
            if (stat.S_IMODE(details.st_mode) == 0o755 and stat.S_ISREG(details.st_mode)
                    and details.st_nlink == 1 and read_file(path)[0] in (current, legacy)):
                path.unlink()
                ui.write(f"Removed {script}")
            else:
                ui.write(f"Kept occupied {script}")
        ui.write("Workflow uninstalled. Kept the source checkout, project workflow and Hermes state.")
        ui.write("Kept runtime code, profiles, dependencies, schedules and user data for reinstall.")


def restore_launchers(home):
    collisions = []
    missing = []
    for path, target in workflow_aliases(home):
        check_parents(home, home / CODE_ROOT.parent / target)
        details = info(path.parent / target)
        if details is None or not stat.S_ISREG(details.st_mode):
            collisions.append(path.parent / target)
        elif info(path) is None:
            missing.append((path, target))
        elif not (path.is_symlink() and path.readlink() == target):
            collisions.append(path)
    if collisions:
        raise ValueError("Restore or move these retained paths before reinstalling: " + ", ".join(map(str, collisions)))
    for path, target in missing:
        path.symlink_to(target)
    check_managed_runtime(home)
    for script in ROOT_LAUNCHERS:
        if info(home.parent / script) is None:
            install_root_launcher(home, script=script)
        else:
            ui.write(f"Kept occupied {home.parent / script}")


def shell_entry_command(launcher):
    directory = launcher.parent if launcher else installation_root(TEMPLATE)
    command = ["./workflow", "shell"] if launcher else [".hermes-local/kanban-workflow/workflow", "shell"]
    return f"{shlex.join(['cd', str(directory)])} && {shlex.join(command)}"


def show_next_steps(settings_file, launcher=None):
    ui.write(f"\nProject initialized. Dashboard settings saved to {settings_file}", style="bold green")
    ui.write("Hermes model readiness: unverified.")
    ui.write("Codex model readiness: unverified.")
    ui.section("Open the project shell.")
    ui.write(f"  {shell_entry_command(launcher)}")
    ui.write("Your prompt will show (hermes). Type exit to return to your previous shell.")
    ui.section("Check Hermes credentials for each profile's provider.")
    ui.write(f"For {HERMES_PROVIDER}, check the shared Hermes login.")
    ui.write(f"  hermes -p default auth status {HERMES_PROVIDER}")
    ui.write(f"If signed out of {HERMES_PROVIDER}, complete the shared device-code sign-in.")
    ui.write(f"  hermes -p default auth add {HERMES_PROVIDER} --type oauth")
    ui.write("\nIf a card worker uses Codex, check its CLI login.")
    ui.write("  codex login status")
    ui.write("\nIf Codex is logged out, complete its own sign-in.")
    ui.write("  codex login")
    ui.write("\nIf a card worker uses Copilot, use its separate gateway credential. "
             "See Set up managed Copilot in doc/PROJECT.md.")
    ui.section("Enable cron after sign-in.")
    command = "./workflow" if launcher else ".hermes-local/kanban-workflow/workflow"
    ui.write(f"  {command} setup service enable")
    ui.write(f"  {command} setup service status")


def show_model_plan(home, models, configured, codex, presets, updates):
    ui.write("  Hermes profile models (provider / model)")
    for profile in dict.fromkeys((*models, *configured)):
        current = configured.get(profile)
        if isinstance(current, str):
            provider, model = "provider resolved by Hermes", current
        elif current is None or isinstance(current, dict):
            current = current or {}
            provider = current.get("provider") or (HERMES_PROVIDER if profile in models else "provider resolved by Hermes")
            model = current.get("default") or (
                models.get(profile) if provider == HERMES_PROVIDER else None
            ) or "model resolved by Hermes"
        else:
            provider, model = "Hermes configured provider", "configured in Hermes"
        ui.write(f"    {profile} — {provider} / {model}")
    ui.write("  Named card workers (CLI / effective model)")
    for profile, preset in presets.items():
        selection = proposed_worker(preset, *updates[profile]) if profile in updates else preset
        agent, model, _, host_mode = worker_launch(home, selection, codex_default=codex)
        mode = ""
        if agent == "copilot":
            mode = " (host mode)" if host_mode else " (sandboxed)"
        effort = effort_summary(agent, model, selection.get("effort"))
        ui.write(f"    {profile} — {agent} / {model or '(empty model setting)'}{mode} / {effort}")
    _, copilot_default, _, _ = worker_launch(home, {"agent": "copilot"})
    ui.write(f"  A blank worker model uses {codex or '(empty)'} for Codex or {copilot_default} for Copilot.")


def model_settings(home, checkout, non_interactive, worker_choices):
    models = {name: distribution.model for name, distribution in profile_distributions(home).items()}
    model_file = home / "kanban-workflow" / CODEX_MODEL_FILE
    saved_codex = model_file.is_file()
    codex = model_file.read_text(encoding="utf-8").strip() if saved_codex else DEFAULT_CODEX_MODEL
    updates = dict(worker_choices)
    if not non_interactive:
        installed = installed_profile_names(home)
        configured = {
            profile: (read_yaml(profile_directory(home, profile) / "config.yaml") or {}).get("model")
            for profile in installed if profile != "default" or profile in updates
        }
        additional_workers = [profile for profile in installed if info(worker_path(checkout, profile)) is not None]
        assignments = dict.fromkeys((*CARD_WORKER_PROFILES, *additional_workers, *updates))
        presets = {profile: read_worker(checkout, profile) for profile in assignments}
        new_profiles = [profile for profile in models if profile not in configured]
        ui.section("Proposed model and worker settings")
        ui.write("  A Hermes profile's provider determines which models Hermes can use.")
        ui.write(f"  New workflow profiles use {HERMES_PROVIDER}. Setup keeps saved provider and model choices.")
        ui.write("  Card work uses the profile's same-named worker preset (<profile>/worker.yaml).")
        ui.write("  Codex CLI (codex) and GitHub Copilot CLI (copilot) use their own models and sign-ins.")
        ui.write("  On the Hermes host, ./workflow worker view WORKER CARD_ID shows Codex transcripts or completed Copilot responses.")
        ui.write("  ./workflow worker take WORKER CARD_ID joins or resumes eligible Codex sessions. "
                 "Copilot resumes eligible saved sessions on active cards after dispatch.")
        show_model_plan(home, models, configured, codex, presets, updates)
        if (new_profiles or not saved_codex) and ui.choose(
            "Model and card worker settings", ("keep", "customize"), default="keep"
        ) == "customize":
            for profile in new_profiles:
                models[profile] = ui.ask(f"Hermes model for the {profile} profile", models[profile],
                                         codex_model_id)
            if not saved_codex:
                catalog = worker_catalog(home, "codex", environment(home.parent, home=home))
                describe_catalog(catalog)
                codex = pick_identifier("Default Codex model for named workers", codex,
                                        model_options(catalog), codex_model_id)
            if not saved_codex and not updates:
                for profile in CARD_WORKER_PROFILES:
                    path = worker_path(checkout, profile)
                    if info(path) is not None:
                        continue
                    agent = ui.choose(f"Card worker for {profile}", ("codex", "copilot"), default="codex")
                    _, default, _, _ = worker_launch(home, {"agent": agent}, codex_default=codex)
                    model, effort = choose_worker_pair(home, profile, agent, default)
                    host_mode = None
                    if agent == "copilot":
                        ui.write("Host mode runs tools with the gateway user's host permissions. "
                                 "Sandboxed mode uses Copilot's native sandbox.")
                        host_mode = ui.choose(f"Copilot mode for {profile}", ("sandboxed", "host"),
                                              default="sandboxed") == "host"
                    updates[profile] = (agent, model, host_mode, effort)
            ui.section("Selected model and worker settings")
            show_model_plan(home, models, configured, codex, presets, updates)
    return models, codex or DEFAULT_CODEX_MODEL, [(name, *selection) for name, selection in updates.items()]


def read_pending_workers(home):
    path = home / COPILOT_SETUP_PENDING
    check_parents(home, path)
    if info(path) is None:
        return {}, {}
    try:
        pending = json.loads(read_file(path)[0])
        choices = {}
        fingerprints = {}
        for profile, (agent, model, fingerprint, *options) in pending.items():
            # Older pending choices can omit the launch mode, the effort, or both.
            if len(options) > 2:
                raise ValueError("Invalid pending worker options")
            host_mode, effort = (*options, None, None)[:2]
            profile_name(profile)
            validate_worker(proposed_worker({}, agent, model, host_mode, effort), path)
            if fingerprint is not None and not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                raise ValueError("Invalid worker preset fingerprint")
            choices[profile] = (agent, model, host_mode, effort)
            fingerprints[profile] = fingerprint
        if not any(agent == "copilot" or agent is None for agent, _, _, _ in choices.values()):
            raise ValueError("No Copilot worker in the pending choices")
    except (AttributeError, TypeError, ValueError) as error:
        raise ValueError(f"Could not read the pending worker choices at {path}. {error}") from error
    return choices, fingerprints


def configure_workers(home, checkout, updates, *, non_interactive, new_only, expected, codex_default=None):
    from project_setup import WorkerPreflightError, save_workers

    pending = home / COPILOT_SETUP_PENDING
    if not non_interactive and any(host_mode for _, _, _, host_mode, _ in updates):
        from copilot_runner import POLICY_BINDING

        ui.write(f"For host mode, ask your administrator for this deployment's protected policy root. "
                 f"Put its canonical absolute path in {home / POLICY_BINDING}. "
                 "Use a protected regular file owned by root or the gateway user.")
        ui.write('The administrator must provide a root-controlled host/managed-settings.json containing '
                 '{"sandbox":{"enabled":false}}, a protected /etc/github-copilot mount point, '
                 "and noninteractive permission for the managed mount launcher. "
                 "The policy is mounted only inside the managed launch.")
    explain = True
    while True:
        try:
            save_workers(home, checkout, updates, new_only=new_only, expected=expected, explain=explain,
                         require_local_host=True, codex_default=codex_default)
        except WorkerPreflightError as error:
            if non_interactive:
                raise
            ui.error(error)
            ui.write("Fix the reported prerequisite, then recheck. "
                     "To change setup's PATH or environment, defer and resume from a new shell.")
            if ui.choose("Managed Copilot setup", ("recheck", "defer")) == "recheck":
                expected = error.fingerprints
                explain = False
                continue
            choices = {profile: [agent, model, error.fingerprints[profile], host_mode, effort]
                       for profile, agent, model, host_mode, effort in updates}
            write_runtime_text(pending, json.dumps(choices, indent=2) + "\n")
            profiles = ", ".join(choices)
            ui.write(f"Deferred worker preset changes for {profiles}. The current presets stay in use.")
            ui.write("After fixing the Copilot prerequisite, run this command to resume the pending worker choices.")
            ui.write(f"  {init_command(home.parent)}")
            return
        pending.unlink(missing_ok=True)
        return


def check_managed_runtime(home):
    for artifact in ("workflow-venv/bin/python", "kanban-workflow/kanban.py"):
        if not (home / artifact).is_file():
            raise ValueError(f"Missing installed workflow file: {home / artifact}. Run ./install.sh init.")


def default_sandbox_policy():
    return {**DEFAULT_POLICY, "network": {**DEFAULT_POLICY["network"], "enabled": True,
                                         "domains": dict.fromkeys(DEFAULT_NETWORK_DOMAINS, "allow")}}


def validate_setup_sandbox(checkout):
    path = checkout / POLICY_PATH
    try:
        policy = read_yaml(path)
        if policy is not None:
            try:
                validate_policy(policy)
            except ValueError as error:
                raise ValueError(f"{path}: {error}") from error
    except ValueError as error:
        raise ValueError(
            f"Invalid shared sandbox policy for managed Codex and Copilot workers. {error}. "
            "Edit the policy and rerun init. If outbound access is unnecessary, use "
            "network.enabled: false, network.direct: false, and network.domains: {}."
        ) from error


def configure_workprompts(root, home, new_checkout=None, *, validate_sandbox=False):
    current = registered_repository(home)
    destination = workprompts_destination(root, TEMPLATE)
    if current is not None:
        if current != destination:
            raise ValueError(f"This deployment uses a different project workflow checkout: {current}")
    else:
        if new_checkout != destination:
            raise ValueError(f"No project workflow checkout is bound to the deployment at {home}")
        validate_git_checkout(destination)
    if validate_sandbox:
        validate_setup_sandbox(destination)
    return current or register_workprompts(home, destination)


def select_github_app(home):
    ui.section("GitHub App")
    ui.write("Bootstrap uses existing Git access. The deployment GitHub App supplies the bot identity for later commands.")
    try:
        current = read_project_config(home)
    except (OSError, ValueError) as error:
        ui.error(f"Could not read the existing GitHub App settings. {error}")
        current = None
    host_key = home / PROJECT_KEY
    key_exists = host_key.exists() or host_key.is_symlink()
    choices = ("create", "configure", "import", "skip") if current else ("create", "configure", "skip")
    default = "import" if current and not key_exists else "skip"

    action = ui.choose("GitHub App for this deployment", choices, default=default, aliases={"keep": "skip"})
    if action == "skip":
        if not current or not key_exists:
            ui.write(APP_PUBLICATION_UNAVAILABLE)
        else:
            ui.write("Keeping the saved GitHub App settings and host key. Repository grants are checked when used.")
        return True

    if action == "import":
        config = current
    else:
        ui.write("For a personal App, open https://github.com/settings/apps.")
        ui.write("For an organization App, open its Settings → Developer settings → GitHub Apps.")
        if action == "create":
            ui.write("Register the App in your browser: https://github.com/settings/apps/new")
            ui.write("Use the project policy repository's GitHub URL as the Homepage URL if it has one.")
            ui.write("Registration guide: https://docs.github.com/en/apps/creating-github-apps/"
                     "registering-a-github-app/registering-a-github-app")
        ui.write("Turn off the webhook. Grant Contents and Pull requests read/write under Repository permissions.")
        ui.write("Grant Workflows write only where the App publishes changes under .github/workflows/.")
        ui.write("Select Edit next to the App and copy the numeric App ID from its settings page.")
        identity = (current or {}) if action == "configure" else {}

        def app_id(value):
            if not re.fullmatch(r"[1-9][0-9]*", value) and value != identity.get("app_id"):
                raise ValueError("Enter the numeric App ID from GitHub App settings.")
            return value

        def app_slug(value):
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", value):
                raise ValueError("Enter the App slug from its GitHub URL, without the [bot] suffix.")
            return value

        config = {
            "app_id": ui.ask("GitHub App ID (numeric)", identity.get("app_id", ""), app_id),
            "slug": ui.ask("GitHub App slug (without [bot])", identity.get("slug", ""), app_slug),
        }
        if config["app_id"] == identity.get("app_id") and "installation_id" in identity:
            config["installation_id"] = identity["installation_id"]

        config = validate_project_config(config)
        ui.write(f"Install the App: https://github.com/apps/{config['slug']}/installations/new")
        ui.write("Choose the repositories the workflow needs in the App's GitHub installation settings.")

    replacing = key_exists and (current is None or config["app_id"] != current["app_id"])
    if not key_exists or replacing or action == "import":
        ui.write("The Hermes host uses the PEM to request short-lived GitHub App installation tokens.")
        ui.write("In the App settings, open Credentials → Key pairs → New key. Enter the downloaded PEM's local path.")
        ui.write("Key guide: https://docs.github.com/en/apps/creating-github-apps/"
                 "authenticating-with-a-github-app/managing-private-keys-for-github-apps")
    def pem_path(value):
        if not value:
            return None
        try:
            path = Path(value).expanduser()
        except RuntimeError as error:
            raise ValueError("Could not resolve the home directory in that path. Enter the full PEM path.") from error
        return validate_private_key(path)

    blank_action = "skip this change" if replacing else "keep current key" if key_exists else "defer"
    key_path = ui.ask(f"Local GitHub App PEM path (Enter to {blank_action})", "", pem_path)
    if key_path is None and (replacing or action == "import"):
        if replacing:
            ui.write("A different App ID requires its own PEM. Kept the existing App settings and key.")
        elif not key_exists:
            ui.write(APP_PUBLICATION_UNAVAILABLE)
        return True
    try:
        revision = configure_github_app(home, config, key_path=key_path, key_only=action == "import")
    except (OSError, ValueError) as error:
        ui.error(f"GitHub App setup could not finish. {error}")
        return False
    if action != "import":
        ui.write(f"GitHub App settings committed at {revision}.")
    if key_path is not None:
        ui.write("Installed the GitHub App PEM in the host credentials directory.")
    elif not key_exists:
        ui.write(APP_PUBLICATION_UNAVAILABLE)
    return True


def configure_approvals(root, desired):
    reconcile_approvals(root, desired)
    ui.write("Project command approvals:")
    if not desired:
        ui.write("  No project command exceptions are configured.")
    for profile, rules in desired.items():
        for rule in rules:
            ui.write(f"  {profile}: {rule}")
    report_approval_prerequisites(deployment_home(root), desired)


def configure_cron_jobs(root):
    for job, status in ensure_default_jobs(root).items():
        ui.write(f"{status.capitalize()} the {job.replace('-', ' ').capitalize()} cron job.")
    ui.write("View the schedules and next run times in the project shell with `hermes -p default cron list`.")


def configure_field_service(home, non_interactive, requested):
    settings = directions(home)
    if not non_interactive:
        ui.section("Field Service")
        ui.write("Field Service publication and installation are independent. Both start off.")
        ui.write(f"Shareable changes go to draft PRs in {PUBLICATION_REPOSITORY} for independent review. "
                 "The App needs Contents and Pull requests write grants, plus Contents write for pending policy commits.")
        ui.write("Installation stages on current shared upstream and replays local edits. "
                 "If required behavior checks are missing or fail, Field Service saves a snapshot and keeps the installed version.")
        for direction, label in (("upstream", "Publish Field Service drafts to shared upstream"),
                                 ("downstream", "Install Field Service updates here")):
            if direction in requested:
                continue
            settings[direction] = ui.confirm(label, default=settings[direction])
    settings.update(requested)
    text = "".join(f"{key}: {str(value).lower()}\n" for key, value in settings.items())
    path = home / FIELD_SERVICE_SETTINGS
    if not path.is_file() or path.read_text(encoding="utf-8") != text:
        write_runtime_text(path, text)


class ProjectPublicationCancelled(Exception):
    pass


def review_project_workflow(home, checkout, *, interactive):
    urls = {}
    for key in ("url", "pushurl"):
        result = project_git(checkout, "config", "--null", "--get-all", f"remote.origin.{key}", check=False)
        if result.returncode not in (0, 1):
            raise ValueError("Could not read the project workflow's Git origin.")
        urls[key] = result.stdout.split("\0")[:-1]
    origin = urls["url"]
    push = urls["pushurl"]
    repository = None
    if origin or push:
        try:
            if len(origin) != 1 or len(push) > 1:
                raise ValueError
            repository = github_repo(origin[0])
            if push and github_repo(push[0]) != repository:
                raise ValueError
        except ValueError:
            raise ValueError("Use one credential-free GitHub repository for the policy checkout's fetch and push.") from None

    branch = installation_branch(home)
    if project_branch(checkout):
        starting = f"{current_branch(checkout)} (existing installation checkout)"
    else:
        starting = branch_name(current_branch(checkout))
    policy = f"GitHub {repository}" if repository else f"local Git at {checkout}"
    ui.write(f"Project workflow policy repository — {policy}")
    ui.write(f"Starting branch — {starting}")
    ui.write(f"Installation branch — {branch}")
    ui.write(f"Shared workflow source — {PUBLICATION_REPOSITORY}")
    ui.write("Card code repositories and branches come from the policy checkout's repositories.yaml.")
    ui.write("Setup commits missing policy defaults and any public App settings you save on the installation branch.")
    if repository:
        ui.write(f"Setup can push pending commits to {branch} in {repository} using existing Git access.", flush=True)
        if interactive and not ui.confirm("Allow setup to sync and publish this policy branch"):
            raise ProjectPublicationCancelled
    else:
        ui.write("The policy commits stay local. Setup makes no project push.", flush=True)


def prepare_workflow_branch(home, checkout):
    with edit_lock(checkout):
        existing = project_branch(checkout)
        branch = configure_branch(checkout, home)
        if existing and git_commit(checkout):
            sync_project_branch(checkout)
    initialize(checkout, sandbox_policy=default_sandbox_policy())
    with edit_lock(checkout):
        sync_project_branch(checkout)
    ui.progress(f"Project workflow branch: {branch}")


def setup_settings(home, non_interactive, *, pending, resuming):
    settings_file = home / "dashboard.env"
    settings = read_dashboard_settings(settings_file)
    if not non_interactive:
        app_done = resuming and (pending.read_text(encoding="utf-8") == APP_SETUP_COMPLETE
                                or (home / PROJECT_KEY).is_file())
        if not app_done and select_github_app(home) and pending.exists():
            write_runtime_text(pending, APP_SETUP_COMPLETE)
    if non_interactive or settings_file.is_file():
        settings.setdefault("HERMES_DASHBOARD_ACCESS", "local")
    else:
        ui.section("Dashboard")
        select_dashboard(settings)
    if not non_interactive and not (resuming and settings_file.is_file()):
        select_dashboard_port(settings, home)
    return settings


def install(root, mode, non_interactive, *, workprompts=None, field_service=None, approve_command=None, args=None):
    home = deployment_home(root)
    verbose = getattr(args, "verbose", False)
    require_dedicated_install_parent(home)
    if mode == "check":
        if uninstall_marker(home) is not None:
            raise ValueError("Workflow is uninstalled. Run ./install.sh init from the retained checkout.")
        check_managed_runtime(home)
        load_workflow_site(home)
        prompt_commit(configure_workprompts(root, home))
        project_repositories(home)
        board = configured_board(home)
        info = read_board(root, board)
        if info and (info["archived"] or info.get("project_id") or info.get("default_workdir")):
            raise ValueError(f"Run ./update.sh to prepare Kanban board {board} for scratch cards")
        if info is None and board != "default":
            raise ValueError(f"Kanban board {board} is missing")
        ui.write(f"Kanban board {board} is ready for scratch cards in {root}")
        return

    setup = mode == "init"
    with installation_lock(root):
        marker = uninstall_marker(home)
        if marker is not None and not setup:
            raise ValueError("Workflow is uninstalled. Run ./install.sh init from the retained checkout.")
        dispatch_state = saved_gateway_dispatch(marker) if marker is not None else None
        pending = home / FRESH_INSTALL_PENDING
        resuming = pending.exists()
        env = environment(root, home=home)
        if setup:
            from template_update import INSTALLED_REF, revision

            installed = revision(TEMPLATE, INSTALLED_REF)
            copilot_workers = getattr(args, "copilot_worker", ())
            worker_model_choices = getattr(args, "worker_model", ())
            worker_effort_choices = getattr(args, "worker_effort", ())
            explicit_workers = bool(copilot_workers or worker_model_choices or worker_effort_choices)
            supplied_repo = args is not None and (args.workflow_repo is not None or args.workflow_branch is not None)
            if marker is not None and installed and not pending.exists():
                if supplied_repo or field_service or explicit_workers:
                    raise ValueError("Reinstall restores the existing workflow. Run init again to change setup options.")
                restore_launchers(home)
                if dispatch_state is not None:
                    restore_gateway_dispatch(root, home, dispatch_state)
                marker.unlink()
                ui.write("Workflow reinstalled using the retained runtime and settings. Run ./install.sh check.")
                return
            if installed and installed != revision(TEMPLATE):
                raise ValueError("Field Service has pending workflow changes. Apply them downstream before rerunning setup.")
            registered = registered_repository(home)
            if args is not None and registered is None:
                if not resuming:
                    write_runtime_text(pending, "pending\n")
                workprompts, _ = select_project_workflow(args, root, interactive=not non_interactive)
            elif supplied_repo:
                raise ValueError("Repository and branch flags are for fresh init. Existing deployments keep their workflow.")
            elif registered is not None:
                ui.progress(f"Using the existing project workflow repository at {registered}.")
            elif workprompts is not None and not resuming:
                write_runtime_text(pending, "pending\n")
            project = registered or workprompts
            if project is not None:
                review_project_workflow(home, project, interactive=not non_interactive)
            env = check_prerequisites(root)
            initialize_workflow(root, env, verbose=verbose)
            check_hermes_features(env)
        else:
            check_managed_runtime(home)
            load_workflow_site(home)

        checkout = configure_workprompts(root, home, workprompts, validate_sandbox=setup)
        if setup:
            prepare_workflow_branch(home, checkout)
            saved_directions = resuming and (home / FIELD_SERVICE_SETTINGS).is_file()
            if not saved_directions or field_service:
                configure_field_service(home, non_interactive or saved_directions, field_service or {})
        elif env.get("HERMES_TEMPLATE_UPDATE_COMMIT"):
            from template_update import verify_runtime_capture

            verify_runtime_capture(TEMPLATE, home)
        project_repositories(home)
        board = prepare_board(root)
        settings_file = home / "dashboard.env"
        if setup:
            settings = setup_settings(home, non_interactive, pending=pending, resuming=resuming)
            approvals = desired_approvals(home)
            choices, fingerprints = read_pending_workers(home)
            if choices:
                if explicit_workers:
                    raise ValueError("Worker choices are pending. Rerun init without worker options to resume them.")
                ui.write(f"Resuming pending worker choices for {', '.join(choices)}.")
            else:
                worker_models = {profile_name(name): value for name, value in worker_model_choices}
                worker_efforts = {profile_name(name): value for name, value in worker_effort_choices}
                profiles = dict.fromkeys((*copilot_workers, *worker_models, *worker_efforts))
                choices = {name: ("copilot" if name in copilot_workers else None,
                                  worker_models.get(name, "" if name in copilot_workers else None),
                                  None, worker_efforts.get(name)) for name in profiles}
            models, codex_model, worker_updates = model_settings(home, checkout, non_interactive, choices)
            if worker_updates:
                configure_workers(home, checkout, worker_updates, non_interactive=non_interactive,
                                  new_only=not (explicit_workers or fingerprints),
                                  expected=fingerprints if fingerprints or not non_interactive else None,
                                  codex_default=codex_model)
            refresh_workflow(root, env, models, codex_model, verbose=verbose)
            configure_approvals(root, approvals)
            if not settings_file.is_file() or read_dashboard_settings(settings_file) != settings:
                save_settings(settings_file, settings)
        else:
            refresh_workflow(root, env, verbose=verbose)
            reconcile_upgrade(root, home, approve_command=approve_command)
        launcher = install_root_launcher(home, script="workflow")
        for script in ROOT_LAUNCHERS[1:]:
            install_root_launcher(home, script=script)
        protect_if_deployed(TEMPLATE, root, home)
        configure_cron_jobs(root)
        if dispatch_state is None:
            configure_native_dispatch(env, home)
        else:
            configure_native_dispatch(env, home, gateway_dispatch=False)
        if mode == "init" and TEMPLATE == source_checkout(home):
            from template_update import INSTALLED_REF, SOURCE_REF, git, revision

            if not revision(TEMPLATE, INSTALLED_REF) and not revision(TEMPLATE, SOURCE_REF):
                head = revision(TEMPLATE)
                git(TEMPLATE, "update-ref", "--stdin",
                    data=f"update {INSTALLED_REF} {head}\nupdate {SOURCE_REF} {head}\n")
        if dispatch_state is not None:
            restore_gateway_dispatch(root, home, dispatch_state)
        if marker is not None:
            marker.unlink()
        pending.unlink(missing_ok=True)
    ui.write(f"Kanban board {board} uses per-card scratch directories.")
    if mode == "update":
        ui.write(f"Updated managed workflow files in {home}")
        ui.write("\nIf the project gateway service is running, restart it after active runs finish.")
        command = "./workflow" if launcher else ".hermes-local/kanban-workflow/workflow"
        ui.write(f"  {command} setup service restart")
    else:
        show_next_steps(settings_file, launcher)


def select_project_workflow(args, root, *, interactive):
    if interactive and not os.environ.get("HERMES_INSTALL_PARENT"):
        ui.write(
            "Hermes Kanban Workflow setup\n"
            f"{root} will contain the Hermes runtime and the project workflow repository.\n"
            f"  {WORKPROMPTS_NAME}/ holds repository settings, prompts, and project memory.\n"
            "Hermes gives each card its own scratch directory for any source checkouts it needs.",
            flush=True,
        )
    source = args.workflow_repo
    if source is None and interactive:
        ui.section("Project workflow policy")
        ui.write("Choose the repository for project policy, prompts, and memory. "
                 "Its repositories.yaml lists the code targets.")
        source = ui.ask("Project workflow policy repository (GitHub owner/repo or URL, Enter for local Git)", "",
                        lambda value: github_clone_url(value) if value else "")
    if source is None:
        raise ValueError("Unattended setup requires --workflow-repo (give an empty value for local Git)")
    args.workflow_repo = source = github_clone_url(source) if source else ""
    branch = args.workflow_branch
    if branch is None and interactive:
        branch = ui.ask("Policy starting branch", "main", branch_name)
    args.workflow_branch = branch = branch_name(branch or "main")
    destination = workprompts_destination(root, TEMPLATE)
    if destination.is_dir() and project_branch(destination):
        destination_state(destination, source or None)
        ui.progress(f"Using the existing project workflow repository at {destination}.")
    else:
        acquire_workprompts(destination, source or None, branch, verbose=getattr(args, "verbose", False))
    return destination, branch


def init_command(root, options=()):
    script = source_checkout(deployment_home(root)).relative_to(root) / "install.sh"
    command = ["bash", str(script), "init", *options]
    if "--non-interactive" in options:
        command = ["env", "GIT_TERMINAL_PROMPT=0", *command]
    return f"{shlex.join(['cd', '--', str(root)])} && {shlex.join(command)}"


def report_init_recovery(root, home, args, interactive):
    options = []
    try:
        checkout = recorded_repository(home)
    except (OSError, RuntimeError, ValueError):
        ui.progress("Repair the recorded project workflow binding before resuming.")
        can_run_unattended = True
    else:
        can_run_unattended = checkout is not None
        if checkout is None:
            ui.progress("The project workflow checkout has not been bound.")
            if args.workflow_repo is not None:
                try:
                    repo = github_clone_url(args.workflow_repo) if args.workflow_repo else ""
                except ValueError:
                    pass
                else:
                    options.extend(("--workflow-repo", repo))
                    can_run_unattended = True
            if args.workflow_branch is not None:
                try:
                    branch = branch_name(args.workflow_branch)
                except (OSError, ValueError):
                    pass
                else:
                    options.extend(("--workflow-branch", branch))
        else:
            ui.progress(f"Project workflow binding saved at {checkout}.")
            try:
                branch = project_branch(checkout)
            except (OSError, ValueError, subprocess.SubprocessError):
                branch = None
            if branch:
                ui.progress(f"Installation branch recorded as {branch}.")
    if (home / FIELD_SERVICE_SETTINGS).is_file():
        ui.progress("Field Service settings are saved.")
    if (home / PROJECT_KEY).is_file():
        ui.progress("A GitHub App key is installed locally.")
    if not (home / "dashboard.env").is_file():
        ui.progress("Dashboard settings are still unsaved.")
    if not (home / "kanban-workflow" / CODEX_MODEL_FILE).is_file():
        ui.progress("The default Codex model is still unsaved.")
    ui.progress("Hermes and Codex model access is unverified. GitHub App publication access is unverified.")
    if not interactive:
        if can_run_unattended:
            options.append("--non-interactive")
        else:
            ui.progress("Run the command in a terminal to choose the workflow repository.")
    for direction in ("upstream", "downstream"):
        if getattr(args, f"enable_field_service_{direction}"):
            options.append(f"--enable-field-service-{direction}")
    if info(home / COPILOT_SETUP_PENDING) is None:
        for profile in args.copilot_worker:
            options.extend(("--copilot-worker", profile))
        for flag, pairs in (("--worker-model", args.worker_model), ("--worker-effort", args.worker_effort)):
            for profile, value in pairs:
                options.extend((flag, profile, value))
    if args.verbose:
        options.append("--verbose")
    ui.progress(f"Fix the reported problem if needed, then run this command to resume setup.\n  {init_command(root, options)}")


INSTALL_MODES = {
    "init": "Initialize or reinstall an isolated Hermes Kanban deployment.",
    "update": "Run the installed deployment's enabled maintenance.",
    "check": "Check the installed runtime, project binding, and board.",
    "uninstall": "Remove managed launchers and disable dispatch while retaining deployment data.",
}


def install_parser(mode=None):
    parser = argparse.ArgumentParser(prog="./workflow install" + (f" {mode}" if mode else ""),
                                     description=INSTALL_MODES.get(mode, __doc__), allow_abbrev=False)
    if mode is None:
        parser.add_argument("mode", choices=INSTALL_MODES, nargs="?", default="init",
                            help="initialize or reinstall (default), run maintenance, check readiness, or uninstall")
    if mode in (None, "init"):
        parser.add_argument("--workflow-repo", help="GitHub project workflow repository, or empty for local Git")
        parser.add_argument("--workflow-branch", help="project workflow starting branch (default: main)")
        parser.add_argument("--enable-field-service-upstream", action="store_true", default=None,
                            help="enable publication of shareable workflow edits")
        parser.add_argument("--enable-field-service-downstream", action="store_true", default=None,
                            help="enable installation of upstream workflow updates")
        parser.add_argument("--copilot-worker", type=profile_name, action="append", default=[],
                            help="enable Copilot with its default model for this named profile (repeatable)")
        parser.add_argument("--worker-model", action="append", nargs=2, metavar=("PROFILE", "MODEL"), default=[],
                            help="set a named worker model (empty inherits)")
        parser.add_argument("--worker-effort", action="append", nargs=2, metavar=("PROFILE", "EFFORT"), default=[],
                            help="set a named worker effort or Fusion tier (empty clears)")
        parser.add_argument("--non-interactive", action="store_true", help="use defaults for new settings")
    if mode in (None, "init", "update"):
        parser.add_argument("--verbose", action="store_true", default=os.environ.get("HERMES_INSTALL_VERBOSE") == "1",
                            help="show sanitized transfer and installation diagnostics")
    if mode in (None, "update"):
        add_upgrade_options(parser)
    return parser


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 2 and argv[0] in INSTALL_MODES and argv[1] in ("-h", "--help"):
        install_parser(argv[0]).parse_args(argv[1:])
    parser = install_parser()
    # The updater running during the first refresh may still pass its previous positional path.
    if (len(argv) == 2 and argv[0] == "update" and not argv[1].startswith("-")
            and os.environ.get("HERMES_TEMPLATE_UPDATE_COMMIT")):
        argv = argv[:1]
    args = parser.parse_args(argv)
    if (args.copilot_worker or args.worker_model or args.worker_effort) and args.mode != "init":
        parser.error("Worker options require init")
    if args.approve_command is not None and args.mode != "update":
        parser.error("--approve-command requires update")
    interactive = not args.non_interactive and sys.stdin is not None and sys.stdin.isatty()
    recovery_home = None
    try:
        root = installation_root(TEMPLATE)
        specified = os.environ.get("HERMES_INSTALL_PARENT")
        if specified and Path(specified).resolve(strict=True) != root:
            raise ValueError(f"HERMES_INSTALL_PARENT must match the template's parent directory {root}")
        home = deployment_home(root)
        require_dedicated_install_parent(home)
        if args.mode in ("init", "uninstall") and TEMPLATE != source_checkout(home):
            raise ValueError("Run ./bootstrap.sh to install the shared workflow inside the Hermes runtime.")
        if args.mode == "init":
            recovery_home = home
        if args.mode == "uninstall":
            if any((args.workflow_repo is not None, args.workflow_branch is not None,
                    args.enable_field_service_upstream, args.enable_field_service_downstream)):
                parser.error("Repository and Field Service options are only available during init")
            uninstall(root)
            return 0
        if args.mode != "init" and uninstall_marker(home) is not None:
            raise ValueError("Workflow is uninstalled. Run ./install.sh init from the retained checkout.")
        pending = home / FRESH_INSTALL_PENDING
        if pending.is_symlink() or pending.exists() and not pending.is_file():
            raise ValueError(f"The installation recovery marker must be a regular file inside {home}")
        if pending.exists() and args.mode != "init":
            raise ValueError(f"Finish the interrupted setup first.\n  {init_command(root)}")
        if args.mode == "update" and not os.environ.get("HERMES_TEMPLATE_UPDATE_COMMIT"):
            launcher = home / "kanban-workflow/update.sh"
            env = {**os.environ, "HERMES_INSTALL_VERBOSE": "1"} if args.verbose else None
            return subprocess.run([str(launcher), "--deployment-root", str(root), *approval_args(args.approve_command)],
                                  cwd=root, env=env).returncode
        supplied = args.workflow_repo is not None or args.workflow_branch is not None
        if supplied and args.mode != "init":
            raise ValueError("Repository and branch flags are for fresh init. Existing deployments keep their workflow.")
        requested = {key: True for key in ("upstream", "downstream")
                     if getattr(args, f"enable_field_service_{key}")}
        if requested and args.mode != "init":
            parser.error("Field Service directions can only be enabled during init")
        install(root, args.mode, not interactive, field_service=requested,
                approve_command=args.approve_command, args=args)
    except ProjectPublicationCancelled:
        ui.error("Installation cancelled before publishing the project workflow.")
        status = 1
    except (EOFError, KeyboardInterrupt):
        ui.error("\nInstallation cancelled.")
        status = 1
    except InstallStageError as error:
        ui.error(f"Installation failed: {error}")
        status = error.status
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        ui.error(f"Installation failed: {error}")
        status = 1
    else:
        return 0
    if recovery_home is not None:
        report_init_recovery(root, recovery_home, args, interactive)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
