"""Change named worker presets and the project cron YAML."""

import argparse
import getpass
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
import warnings

import yaml

import install_ui as ui

from deployment import deployment_home, environment, installation_lock
from model_choices import effort_summary, identifier, validate_effort, worker_catalog
from profile_names import installed_profile_names, profile_name
from runtime_packages import info, profile_distributions, read_file, write_atomic
from worker_settings import (AGENTS, LEGACY_COPILOT_MODE, read_worker, resolve_worker, validate_worker,
                             worker_launch, worker_path)
from workprompts import edit_lock, registered_repository


def project_checkout(home):
    checkout = registered_repository(home)
    if checkout is None:
        raise ValueError("Initialize this Hermes Kanban deployment before running setup")
    return checkout


def check_copilot(home, checkout, model, *, effort=None):
    from codex_session import WorkflowError
    from copilot_runner import copilot_token, preflight_copilot
    from host_admission import HostResourcePressure
    from project_policy import read_yaml
    from worker_sandbox import DEFAULT_POLICY, POLICY_PATH, PRIVATE_PATHS

    policy = read_yaml(checkout / POLICY_PATH)
    env = environment(home.parent, home=home)
    try:
        preflight_copilot(model, policy=DEFAULT_POLICY if policy is None else policy,
                         private_paths=[home / name for name in PRIVATE_PATHS],
                         environment=env, token=copilot_token(home, env), effort=effort)
    except HostResourcePressure as error:
        raise ValueError(json.dumps(error.result)) from error
    except WorkflowError as error:
        raise ValueError(str(error)) from error


def show_copilot_setup():
    print("Copilot preflight passed. Dispatch reads the worker preset each time.")
    print("The deployment credential file is read on each turn. If gateway PATH or environment variables changed, "
          "restart the running gateway after active turns finish.")


def explain_copilot_check():
    from copilot_runner import LOGIN_TOKEN, MIN_VERSION, TOKEN_PATH

    version = ".".join(map(str, MIN_VERSION))
    print(f"Managed Copilot requires GitHub Copilot CLI {version} or later on the gateway's PATH "
          "and administrator-managed policy. The native sandbox requires Linux user namespaces and bubblewrap.")
    print("Copilot uses a separate login from Hermes, Codex, and GitHub App publication. "
          "Interactive Copilot sign-in only applies to your terminal.")
    print("In https://github.com/settings/personal-access-tokens/new, generate a fine-grained token "
          "from your own Copilot-enabled account. Select your account as resource owner and add "
          "Copilot Requests under Account permissions.")
    print(f"Paste the generated token when guided setup asks, or use your secret manager to write the raw value "
          f"to .hermes-local/{TOKEN_PATH} (owner-only directory 0700, file 0600). "
          f"You can also inject the value as {LOGIN_TOKEN} into setup and the worker gateway.")


def prompt_copilot_token(home):
    from copilot_runner import WorkflowError, copilot_token, TOKEN_PATH
    from github_app import host_credential_location

    if not sys.stdin.isatty():
        return
    try:
        if copilot_token(home, environment(home.parent, home=home)):
            return
    except WorkflowError as error:
        raise ValueError(str(error)) from error
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = getpass.getpass("GitHub Copilot token (hidden, Enter to skip): ").strip()
    except getpass.GetPassWarning:
        ui.error("Hidden input is unavailable. Use the credential file or gateway environment.")
        return
    if not token:
        return
    if len(token) >= 4096 or any(not 33 <= ord(char) <= 126 for char in token):
        raise ValueError("Enter one Copilot-authorized token on a single line.")
    path = host_credential_location(home, TOKEN_PATH.name, "Copilot credential", create_directory=True)
    # Stage a private file and publish it without replacing a credential provisioned during setup.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        staged = Path(output.name)
        try:
            output.write(token.encode("ascii") + b"\n")
            output.close()
            staged.chmod(0o600)
            os.link(staged, path)
        except FileExistsError:
            pass
        finally:
            staged.unlink(missing_ok=True)


def explain_legacy_worker(profile):
    ui.write(f"{profile} has a retired Copilot setting. Managed dispatch uses the native sandbox. "
             f"Run ./setup.sh worker {profile} --agent copilot to check the sandbox and update the preset.")


class WorkerPreflightError(ValueError):
    def __init__(self, error, fingerprints):
        super().__init__(f"{error}\nWorker preset changes are still unsaved.")
        self.fingerprints = fingerprints


def pick_identifier(label, default, options, validate):
    if options:
        ui.write("  " + "  ".join(f"#{index} {value}{note}" for index, (value, note) in enumerate(options, 1)))
        ui.write("  Type #N for a choice or enter a value manually (=# for a literal #).")

    def selection(answer):
        if answer == "-":
            answer = ""
        elif answer.startswith("="):
            answer = answer[1:]
        elif options and answer.startswith("#") and answer[1:].isascii() and answer[1:].isdigit():
            index = int(answer[1:]) if len(answer) < 8 else 0
            if not 1 <= index <= len(options):
                raise ValueError("Choose a displayed number or enter an identifier.")
            answer = options[index - 1][0]
        return validate(answer)

    return ui.ask(label, default, selection, strip=False)


def describe_catalog(catalog):
    notes = {
        "unavailable": "The tool catalog is unavailable. You can enter values manually.",
        "partial": "The tool did not report all capability data. You can enter values manually.",
        "stale": "The tool catalog is stale. You can enter values manually.",
    }
    if catalog["status"] in notes:
        ui.write("  " + notes[catalog["status"]])


def model_options(catalog):
    return [(entry["id"], " (recommended)" if entry.get("recommended") else "") for entry in catalog["models"]]


def choose_worker_pair(home, profile, agent, default, settings=None):
    settings = settings or {}
    catalog = worker_catalog(home, agent, environment(home.parent, home=home))
    describe_catalog(catalog)
    if settings.get("model"):
        ui.write("Enter - to clear the worker model override.")
    model = pick_identifier(f"Model for the {profile} card worker (blank inherits {default})",
                            settings.get("model", ""), model_options(catalog),
                            lambda value: identifier(value) if value else "")
    effective_model = model or default
    matching = next((entry for entry in catalog["models"] if entry["id"] == effective_model), {})
    fusion = agent == "copilot" and effective_model.lower() == "fusion"
    auto = agent == "copilot" and effective_model.lower() == "auto"
    if fusion:
        ui.write("  Fusion effort selects a routing tier, which chooses the model for the request.")
        options = catalog["fusion_tiers"]
    elif auto:
        ui.write("  Auto routes to a model. The routed model determines its reasoning effort.")
        if catalog.get("auto_default_route") and catalog["status"] != "stale":
            ui.write(f"  Copilot advertises {catalog['auto_default_route']} as its default Auto preference.")
        options = []
    else:
        options = matching.get("efforts", catalog["effort_syntax"])
        if matching.get("default_effort"):
            ui.write(f"  {effective_model} advertises {matching['default_effort']} as its default effort.")
        elif "efforts" not in matching and options:
            ui.write("  These are CLI levels. Model-specific support is unavailable.")
    if settings.get("effort"):
        ui.write("Enter - to clear the effort override.")
    label = "Fusion routing tier" if fusion else "Reasoning effort"

    def check(value):
        validate_effort(agent, effective_model, value or None, catalog)
        return value

    effort = pick_identifier(f"{label} for the {profile} card worker (blank uses default)",
                             settings.get("effort", ""), [(value, "") for value in options], check)
    return model, effort


def proposed_worker(before, agent, model, effort):
    after = dict(before)
    after.pop(LEGACY_COPILOT_MODE, None)
    if agent is not None and agent != before.get("agent", "codex"):
        after["agent"] = agent
        for key in ("model", "effort", "unsafe"):
            after.pop(key, None)
    for key, value in (("model", model), ("effort", effort)):
        if value == "":
            after.pop(key, None)
        elif value is not None:
            after[key] = value
    return after


def validated_worker_choice(home, settings, *, codex_default=None):
    agent, model, _ = worker_launch(home, settings, codex_default=codex_default)
    effort = settings.get("effort")
    validate_effort(agent, model, effort)
    if effort is not None:
        validate_effort(agent, model, effort, worker_catalog(home, agent, environment(home.parent, home=home)))
    return agent, model, effort


def save_workers(home, checkout, updates, *, check_only=False, new_only=False, expected=None,
                 explain=True, prompt_token=False, codex_default=None):
    with edit_lock(checkout):
        changes = []
        copilot_models = {}
        fingerprints = {}
        eligible = set(installed_profile_names(home)) | profile_distributions(home).keys()
        for profile, agent, model, effort in updates:
            if profile not in eligible:
                raise ValueError(f"Unknown Hermes profile {profile!r}")
            path = worker_path(checkout, profile)
            details = info(path)
            if new_only and details is not None:
                raise ValueError(f"{path} was created during setup. Rerun init to review the saved settings.")
            original = None if details is None else read_file(path)[0]
            before = read_worker(checkout, profile)
            after = proposed_worker(before, agent, model, effort)
            validate_worker(after, path)
            if expected is not None:
                fingerprint = None if original is None else sha256(original).hexdigest()
                if profile in expected and expected[profile] != fingerprint and before != after:
                    raise ValueError(f"{path} changed since the pending worker choices were entered. "
                                     "Restore the earlier preset or discard the pending choices before rerunning init.")
                fingerprints[profile] = fingerprint
            if after.get("agent") == "copilot" or after.get("effort") is not None:
                selected_agent, selected_model, selected_effort = validated_worker_choice(
                    home, after, codex_default=codex_default)
                if selected_agent == "copilot":
                    copilot_models[selected_model, selected_effort] = None
            if check_only and after.get("agent") != "copilot":
                raise ValueError(f"{profile} does not use Copilot. Set --agent copilot to enable it.")
            if before != after and not check_only:
                mode = stat.S_IMODE(details.st_mode) if details else 0o600
                changes.append((path, original, yaml.safe_dump(after, sort_keys=False).encode(), mode))
        if copilot_models:
            if explain:
                explain_copilot_check()
            if prompt_token:
                try:
                    prompt_copilot_token(home)
                except (OSError, ValueError, RuntimeError) as error:
                    raise WorkerPreflightError(error, fingerprints) from error
            print("Running the managed Copilot preflight with the selected model, effort and worker policy.", flush=True)
        for model, effort in copilot_models:
            try:
                options = {} if effort is None else {"effort": effort}
                check_copilot(home, checkout, model, **options)
            except ValueError as error:
                if check_only:
                    raise
                raise WorkerPreflightError(error, fingerprints) from error
        for path, original, _, _ in changes:
            current = None if info(path) is None else read_file(path)[0]
            if current != original:
                raise ValueError(f"{path} changed during setup. Rerun setup to review the current settings.")
        written = []
        try:
            for path, original, content, mode in changes:
                write_atomic(path, content, mode)
                written.append((path, original, mode))
        except (OSError, KeyboardInterrupt):
            for path, original, mode in reversed(written):
                if original is None:
                    path.unlink(missing_ok=True)
                else:
                    write_atomic(path, original, mode)
            raise
    if copilot_models:
        show_copilot_setup()


def cron_setup(checkout, system, action):
    from proxy_cron import CONFIG, validate_config

    path = checkout / CONFIG
    with edit_lock(checkout):
        before = read_file(path)[0] if info(path) is not None else None
        if action == "show":
            sys.stdout.buffer.write(before if before is not None else (system / CONFIG).read_bytes())
            return
    editor = shlex.split(os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi")
    if not editor:
        raise ValueError("Set VISUAL or EDITOR to an editor command")
    with tempfile.TemporaryDirectory(prefix="hermes-cron-edit-") as directory:
        staged = Path(directory) / CONFIG
        initial = before if before is not None else b"{}\n"
        staged.write_bytes(initial)
        result = subprocess.run([*editor, str(staged)])
        if result.returncode:
            raise ValueError(f"Cron edit cancelled (editor exited {result.returncode})")
        with edit_lock(checkout):
            # Validate the staged YAML with the real project root for inherited prompts.
            if info(staged) is None:
                raise ValueError("Cron edit cancelled (the editor removed the temporary file)")
            after = read_file(staged)[0]
            if after == initial:
                return
            current = read_file(path)[0] if info(path) is not None else None
            if current != before:
                raise ValueError("Project cron.yaml changed during the edit. Reopen it and retry.")
            validate_config(system, checkout, staged)
            mode = stat.S_IMODE(path.stat().st_mode) if current is not None else 0o600
            write_atomic(path, after, mode)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--deployment-root", type=Path, default=Path.cwd(), help=argparse.SUPPRESS)
    actions = parser.add_subparsers(dest="action", required=True)
    worker = actions.add_parser("worker", help="show or change a profile's named worker")
    worker.add_argument("profile", type=profile_name)
    worker.add_argument("--agent", choices=AGENTS)
    worker.add_argument("--check", action="store_true", help="preflight the selected Copilot worker without saving")
    models = worker.add_mutually_exclusive_group()
    models.add_argument("--model")
    models.add_argument("--default-model", action="store_true")
    models.add_argument("--choose", action="store_true", help="choose the model and effort interactively")
    efforts = worker.add_mutually_exclusive_group()
    efforts.add_argument("--effort", help="request a reasoning level or a Fusion routing tier")
    efforts.add_argument("--default-effort", action="store_true", help="clear the worker effort override")
    cron = actions.add_parser("cron", help="show or edit the project cron YAML")
    cron.add_argument("operation", choices=("show", "edit"))
    service = actions.add_parser("service", help="control the project gateway and check native cron readiness")
    service.add_argument("operation", choices=("enable", "disable", "restart", "status", "run"))
    args = parser.parse_args(argv)
    try:
        home = deployment_home(args.deployment_root)
        if os.environ.get("HERMES_KANBAN_TASK") or os.environ.get("HERMES_DELEGATED_CHILD_CONTEXT"):
            raise ValueError("Run setup from the project host outside worker turns")
        if args.action == "cron":
            cron_setup(project_checkout(home), Path(__file__).resolve().parent, args.operation)
        elif args.action == "service":
            from project_service import control, run_gateway

            project_checkout(home)
            if args.operation == "run":
                return run_gateway(home.parent, home)
            if args.operation == "status":
                return control(home.parent, home, args.operation)
            with installation_lock(home.parent):
                return control(home.parent, home, args.operation)
        else:
            with installation_lock(args.deployment_root):
                checkout = project_checkout(home)
                if args.choose and (args.effort is not None or args.default_effort):
                    raise ValueError("Use --choose or select effort on the command line")
                if (args.agent is not None or args.model is not None or args.default_model or args.check
                        or args.effort is not None or args.default_effort or args.choose):
                    if args.model == "":
                        raise ValueError("Use --default-model to clear the worker model override")
                    model = "" if args.default_model else args.model
                    if args.effort == "":
                        raise ValueError("Use --default-effort to clear the worker effort override")
                    effort = "" if args.default_effort else args.effort
                    if args.choose:
                        if not sys.stdin.isatty():
                            raise ValueError("Use --model and --effort for unattended setup")
                        before = read_worker(checkout, args.profile)
                        selected = proposed_worker(before, args.agent, None, None)
                        agent = selected.get("agent", "codex")
                        _, default, _ = worker_launch(home, {"agent": agent})
                        model, effort = choose_worker_pair(home, args.profile, agent, default, selected)
                    save_workers(home, checkout, [(args.profile, args.agent, model, effort)],
                                 check_only=args.check)
                    if args.check:
                        return 0
                elif args.profile not in set(installed_profile_names(home)) | profile_distributions(home).keys():
                    raise ValueError(f"Unknown Hermes profile {args.profile!r}")
                agent, model, _ = resolve_worker(home, args.profile)
                settings = read_worker(checkout, args.profile)
                if LEGACY_COPILOT_MODE in settings:
                    explain_legacy_worker(args.profile)
                effort = settings.get("effort")
                print(f"{args.profile} uses {agent} with model {model} and {effort_summary(agent, model, effort)}.")
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError, EOFError, KeyboardInterrupt) as error:
        print(f"Setup failed: {error or 'cancelled'}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
