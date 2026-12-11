"""Change named worker presets and the project cron YAML."""

import argparse
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile

import yaml

from deployment import deployment_home, installation_lock
from profile_names import installed_profile_names, profile_name
from runtime_packages import PROFILE_DISTRIBUTIONS, info, read_file, write_atomic
from worker_settings import AGENTS, read_worker, resolve_worker, validate_worker, worker_path
from workprompts import edit_lock, registered_repository


def project_checkout(home):
    checkout = registered_repository(home)
    if checkout is None:
        raise ValueError("Initialize this Hermes Kanban deployment before running setup")
    return checkout


def save_workers(checkout, updates):
    with edit_lock(checkout):
        changes = []
        for profile, agent, model in updates:
            path = worker_path(checkout, profile)
            before = read_worker(checkout, profile)
            after = dict(before)
            if agent is not None and agent != before.get("agent", "codex"):
                after["agent"] = agent
                after.pop("model", None)
            if model == "":
                after.pop("model", None)
            elif model is not None:
                after["model"] = model
            validate_worker(after, path)
            if before != after:
                mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
                changes.append((path, yaml.safe_dump(after, sort_keys=False).encode(), mode))
        for path, content, mode in changes:
            write_atomic(path, content, mode)


def select_initial_workers(checkout, ask, yes_no):
    profiles = [name for name in ("developer", "reviewer") if info(worker_path(checkout, name)) is None]
    if not profiles or not ask("Customize the named workers (yes/no)", "no", yes_no):
        return
    updates = []
    for profile in profiles:
        label = f"{profile}/worker.yaml"
        agent = ask(f"Worker for {profile} (codex/copilot)", "codex",
                    lambda value: validate_worker({"agent": value}, label)["agent"])
        model = ask(f"Model ID for {profile} (blank uses the worker default)", "",
                    lambda value: validate_worker({"model": value}, label)["model"] if value else "")
        updates.append((profile, agent, model))
    save_workers(checkout, updates)


def cron_setup(checkout, system, action):
    from proxy_cron import CONFIG, effective_jobs, quota_settings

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
            effective_jobs(system, checkout, project_config=staged)
            quota_settings(system, checkout, project_config=staged)
            mode = stat.S_IMODE(path.stat().st_mode) if current is not None else 0o600
            write_atomic(path, after, mode)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--deployment-root", type=Path, default=Path.cwd(), help=argparse.SUPPRESS)
    actions = parser.add_subparsers(dest="action", required=True)
    worker = actions.add_parser("worker", help="show or change a profile's named worker")
    worker.add_argument("profile", type=profile_name)
    worker.add_argument("--agent", choices=AGENTS)
    models = worker.add_mutually_exclusive_group()
    models.add_argument("--model")
    models.add_argument("--default-model", action="store_true")
    cron = actions.add_parser("cron", help="show or edit the project cron YAML")
    cron.add_argument("operation", choices=("show", "edit"))
    args = parser.parse_args(argv)
    try:
        home = deployment_home(args.deployment_root)
        if os.environ.get("HERMES_KANBAN_TASK") or os.environ.get("HERMES_DELEGATED_CHILD_CONTEXT"):
            raise ValueError("Run setup from the project host outside worker turns")
        if args.action == "cron":
            cron_setup(project_checkout(home), Path(__file__).resolve().parent, args.operation)
        else:
            with installation_lock(args.deployment_root):
                checkout = project_checkout(home)
                if args.profile not in set(installed_profile_names(home)) | PROFILE_DISTRIBUTIONS.keys():
                    raise ValueError(f"Unknown Hermes profile {args.profile!r}")
                if args.agent is not None or args.model is not None or args.default_model:
                    if args.model == "":
                        raise ValueError("Use --default-model to clear the worker model override")
                    save_workers(checkout, [(args.profile, args.agent, "" if args.default_model else args.model)])
                agent, model, _ = resolve_worker(home, args.profile)
                print(f"{args.profile} uses {agent} with model {model}.")
    except (ValueError, OSError, KeyboardInterrupt) as error:
        print(f"Setup failed: {error or 'cancelled'}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
