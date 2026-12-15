"""Change named worker presets and the project cron YAML."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile

import yaml

from deployment import deployment_home, environment, installation_lock
from profile_names import installed_profile_names, profile_name
from runtime_packages import info, profile_distributions, read_file, write_atomic
from worker_settings import AGENTS, read_worker, resolve_worker, validate_worker, worker_launch, worker_path
from workprompts import edit_lock, registered_repository


def project_checkout(home):
    checkout = registered_repository(home)
    if checkout is None:
        raise ValueError("Initialize this Hermes Kanban deployment before running setup")
    return checkout


def check_copilot(home, checkout, model, *, host_mode=False, require_policy_binding=False):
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
                         environment=env, token=copilot_token(home, env), host_mode=host_mode,
                         require_policy_binding=require_policy_binding)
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
    print(f"Provide a Copilot-authorized token in .hermes-local/{TOKEN_PATH} (mode 0600) or set {LOGIN_TOKEN} "
          "for setup and the gateway. See Set up managed Copilot in doc/PROJECT.md.")


class WorkerPreflightError(ValueError):
    def __init__(self, error, fingerprints):
        super().__init__(f"{error}\nWorker preset changes are still unsaved.")
        self.fingerprints = fingerprints


def save_workers(home, checkout, updates, *, check_only=False, new_only=False, expected=None,
                 explain=True, require_local_host=False):
    with edit_lock(checkout):
        changes = []
        copilot_models = set()
        fingerprints = {}
        eligible = set(installed_profile_names(home)) | profile_distributions(home).keys()
        for profile, agent, model, host_mode in updates:
            if profile not in eligible:
                raise ValueError(f"Unknown Hermes profile {profile!r}")
            path = worker_path(checkout, profile)
            if new_only and info(path) is not None:
                raise ValueError(f"{path} was created during setup. Rerun init to review the saved settings.")
            before = read_worker(checkout, profile)
            after = dict(before)
            if agent is not None and agent != before.get("agent", "codex"):
                after["agent"] = agent
                after.pop("model", None)
                after.pop("host_mode", None)
                after.pop("effort", None)
                after.pop("unsafe", None)
            if host_mode is not None:
                after["host_mode"] = host_mode
            if model == "":
                after.pop("model", None)
            elif model is not None:
                after["model"] = model
            validate_worker(after, path)
            if expected is not None:
                fingerprint = None if info(path) is None else sha256(read_file(path)[0]).hexdigest()
                if profile in expected and expected[profile] != fingerprint and before != after:
                    raise ValueError(f"{path} changed since the pending worker choices were entered. "
                                     "Restore the earlier preset or discard the pending choices before rerunning init.")
                fingerprints[profile] = fingerprint
            if after.get("agent") == "copilot":
                _, effective_model, _, use_host = worker_launch(home, after)
                copilot_models.add((effective_model, use_host, require_local_host and host_mode is True))
            elif check_only:
                raise ValueError(f"{profile} does not use Copilot. Set --agent copilot to enable it.")
            if before != after and not check_only:
                mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
                changes.append((path, yaml.safe_dump(after, sort_keys=False).encode(), mode))
        if copilot_models:
            if explain:
                explain_copilot_check()
            print("Running the managed Copilot preflight with the selected model and worker policy.", flush=True)
        for model, use_host, require_policy_binding in sorted(copilot_models):
            try:
                check_copilot(home, checkout, model, host_mode=use_host, require_policy_binding=require_policy_binding)
            except ValueError as error:
                if check_only:
                    raise
                raise WorkerPreflightError(error, fingerprints) from error
        for path, content, mode in changes:
            write_atomic(path, content, mode)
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
    modes = worker.add_mutually_exclusive_group()
    modes.add_argument("--host-mode", dest="host_mode", action="store_true", default=None,
                       help="opt this Copilot worker into host-user execution")
    modes.add_argument("--sandboxed", dest="host_mode", action="store_false",
                       help="require the native Copilot sandbox for this worker")
    models = worker.add_mutually_exclusive_group()
    models.add_argument("--model")
    models.add_argument("--default-model", action="store_true")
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
                if (args.agent is not None or args.model is not None or args.default_model or args.check
                        or args.host_mode is not None):
                    if args.model == "":
                        raise ValueError("Use --default-model to clear the worker model override")
                    model = "" if args.default_model else args.model
                    save_workers(home, checkout, [(args.profile, args.agent, model, args.host_mode)],
                                 check_only=args.check)
                    if args.check:
                        return 0
                elif args.profile not in set(installed_profile_names(home)) | profile_distributions(home).keys():
                    raise ValueError(f"Unknown Hermes profile {args.profile!r}")
                agent, model, _, host_mode = resolve_worker(home, args.profile)
                mode = " in host mode" if host_mode else ""
                print(f"{args.profile} uses {agent} with model {model}{mode}.")
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        print(f"Setup failed: {error or 'cancelled'}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
