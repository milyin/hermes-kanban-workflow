#!/usr/bin/env python3
"""Install the workflow and verify Hermes Kanban card handoffs."""

import argparse
from contextlib import closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import sys
import tempfile
import time

from websockets.exceptions import WebSocketException

from codex_session import WorkflowError
from comment_text import plain_comment
from components import (COMMIT, check_component_stack, check_components, intake_components, project_final)
from evidence_only import check_draft, load_request
from references import reference_url, write_references
from repository import (PR_PATTERN, branch_tip, command, git_evidence, github_repo, head_repository, read_pr,
                        verify_draft, verify_pr_checkout)


SOURCE = Path(__file__).resolve().parent
CODEX_MODEL_FILE = "default-codex-model"
SESSION_RESTART = "session-restart.json"
CARD_PATTERN = re.compile(r"t_[0-9a-f]+")
BOARD_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]*")
def hermes_home():
    if SOURCE.name == "code" and SOURCE.parent.name == "kanban-workflow":
        return SOURCE.parent.parent
    if SOURCE.name == "kanban-workflow":
        return SOURCE.parent
    configured = os.environ.get("HERMES_KANBAN_HOME") or os.environ.get("HERMES_HOME")
    home = Path(configured) if configured else SOURCE.parent / ".hermes-local"
    return home.expanduser().resolve()


def write_file(path, contents, *, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            os.fchmod(output.fileno(), mode)
            output.write(contents.encode())
            output.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def save(path, value):
    write_file(path, json.dumps(value) + "\n")


def load(path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def emit(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)


@contextmanager
def lock(path, *, blocking=True):
    with path.open("a") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield None
        else:
            yield file


def cli(*args):
    return shlex.join([sys.executable, str(SOURCE / "kanban.py"), *map(str, args)])


def managed_skill_locked(profile_home, skill):
    sidecar = profile_home / "skills" / ".usage.json"
    try:
        records = json.loads(sidecar.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as error:
        raise WorkflowError(f"Could not read the skill lock records in {sidecar}") from error
    if not isinstance(records, dict):
        raise WorkflowError(f"Expected an object in the skill lock records at {sidecar}")
    record = records.get(skill)
    return isinstance(record, dict) and bool(record.get("locked"))


def lock_managed_skills(pending, env):
    if not pending:
        return
    try:
        command(["hermes", "-p", "default", "curator", "lock", "--help"], env=env)
    except WorkflowError as error:
        if not re.search(r"""invalid choice: ['"](?:curator|lock)['"]""", str(error)):
            raise
        print("Installed the managed skills. This Hermes version lacks curator lock; "
              "upgrade Hermes and rerun the installer to protect them from agent edits.", file=sys.stderr)
        return
    for profile, profile_home, skill in pending:
        command(["hermes", "-p", profile, "curator", "lock", skill], env=env)
        if not managed_skill_locked(profile_home, skill):
            raise WorkflowError(f"Hermes did not confirm the lock for {skill} in profile {profile}")


def cmd_install(args):
    if not args.refresh and (not args.codex_model or len(args.codex_model.split()) != 1):
        raise WorkflowError("Enter a single Codex model ID")
    for executable in ("hermes", "codex", "git"):
        if not shutil.which(executable):
            raise WorkflowError(f"Install {executable} before installing the workflow")
    home = hermes_home()
    installer_modules = SOURCE.parent / "scripts"
    if not (installer_modules / "runtime_packages.py").is_file():
        raise WorkflowError("Run install.sh from the workflow template checkout")
    sys.path.insert(0, str(installer_modules))
    try:
        from profile_names import LOCAL_SOUL, installed_profile_names, profile_directory
        from project_policy import read_yaml
        from runtime_packages import (DASHBOARD_PLUGIN, DASHBOARD_ROOT, SKILL_ROOTS, check_parents, deploy, distribution_yaml,
                                      info, prepare, profile_distributions, read_file, write_atomic)
    finally:
        sys.path.pop(0)
    distributions = profile_distributions(home)
    models = dict(getattr(args, "profile_model", None) or ())
    if unknown := models.keys() - distributions.keys():
        raise WorkflowError(f"No shipped distribution for {', '.join(sorted(unknown))}")
    packages = prepare(SOURCE.parent, home)
    destination = home / "kanban-workflow"
    env = {**os.environ, "HERMES_HOME": str(home)}
    if not args.refresh:
        codex_config = home / "codex" / "config.toml"
        if not codex_config.exists():
            write_file(codex_config, 'default_permissions = ":workspace"\n')
        if not (destination / CODEX_MODEL_FILE).exists():
            write_file(destination / CODEX_MODEL_FILE, args.codex_model.strip() + "\n")
    existing = set(installed_profile_names(home))
    for profile in distributions:
        directory = destination / "profiles" / profile
        write_file(directory / "distribution.yaml", distribution_yaml(profile))
        live = profile_directory(home, profile) / "SOUL.md"
        check_parents(home, live)
        marker = live.with_name(LOCAL_SOUL)
        if info(marker) is not None:
            read_file(marker)
            content, _ = read_file(live)
        else:
            content = (SOURCE / f"{profile}.md").read_bytes()
        write_atomic(directory / "SOUL.md", content, 0o600)
        command(["hermes", "profile", "install", str(directory), "--force", "--yes"], env=env)

    deploy(packages)
    if (DASHBOARD_ROOT / "dashboard/manifest.json").as_posix() in packages.sources:
        dashboard_plugins = (read_yaml(home / "config.yaml") or {}).get("plugins") or {}
        if all(DASHBOARD_PLUGIN not in (dashboard_plugins.get(key) or ()) for key in ("enabled", "disabled")):
            command(["hermes", "-p", "default", "plugins", "enable", DASHBOARD_PLUGIN], env=env)
    needs_lock = []
    configured_workprompts = (destination / "workprompts-root").is_file()
    plugin_id = "hermes-kanban-role"
    plugin_sources = {"plugin.yaml": (SOURCE / "role-plugin.yaml").read_text(),
                      "__init__.py": (SOURCE / "role_plugin.py").read_text(),
                      "comment_text.py": (SOURCE / "comment_text.py").read_text()}
    retired_native_toolsets = {"hermes_kanban_role", "hermes_kanban_planning"}
    retired_toolsets = {"hermes_workprompt", *retired_native_toolsets}
    # Hermes can register a distribution that owns only SOUL.md without creating config.yaml.
    installed = sorted(set(installed_profile_names(home)) | distributions.keys())
    github_shell = str(destination / "code/github-shell.sh")
    provider = getattr(args, "provider", None)
    for profile in installed:
        profile_home = profile_directory(home, profile)
        profile_cli = ["hermes", "-p", profile]
        profile_config = [*profile_cli, "config", "set"]
        distribution = distributions.get(profile)
        settings = read_yaml(profile_home / "config.yaml") or {}
        terminal = settings.get("terminal") or {}
        init_files = terminal.get("shell_init_files")
        if not isinstance(init_files, list):
            init_files = []
        if github_shell not in init_files:
            if not init_files and terminal.get("auto_source_bashrc", True):
                init_files = ["~/.profile", "~/.bash_profile", "~/.bashrc"]
            command([*profile_config, "terminal.shell_init_files", json.dumps([*init_files, github_shell])], env=env)
        model = settings.get("model")
        if distribution is not None and provider and (model is None or isinstance(model, dict)):
            current_model = model or {}
            current_provider = current_model.get("provider")
            if not current_provider:
                command([*profile_config, "model.provider", provider], env=env)
            if not current_model.get("default") and (not current_provider or current_provider == provider):
                command([*profile_config, "model.default", models.get(profile, distribution.model)], env=env)

        skill = SKILL_ROOTS.get(profile)
        if (skill and (skill / "SKILL.md").as_posix() in packages.sources
                and not managed_skill_locked(profile_home, skill.name)):
            needs_lock.append((profile, profile_home, skill.name))
        if profile not in existing and distribution is not None:
            for extra in distribution.extra_skills:
                command([*profile_cli, "skills", "install", extra, "--yes"], env=env)
            if configured_workprompts:
                for key in ("memory.memory_enabled", "memory.user_profile_enabled"):
                    command([*profile_config, key, "false"], env=env)
        plugins = settings.get("plugins") or {}
        plugin = profile_home / "plugins" / plugin_id
        check_parents(home, plugin / "plugin.yaml")
        if plugin.is_dir():
            for name, content in plugin_sources.items():
                write_file(plugin / name, content)
        else:
            plugin.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=plugin.parent) as stage:
                staged = Path(stage) / plugin_id
                for name, content in plugin_sources.items():
                    write_file(staged / name, content)
                staged.rename(plugin)
        if plugin_id in (plugins.get("disabled") or ()):
            continue
        if plugin_id not in (plugins.get("enabled") or ()):
            command([*profile_cli, "plugins", "enable", plugin_id], env=env)
            settings = read_yaml(profile_home / "config.yaml") or {}
        for platform, current in (settings.get("platform_toolsets") or {}).items():
            if not isinstance(current, list) or not current or any(not isinstance(toolset, str) for toolset in current):
                continue
            retired = retired_toolsets.intersection(current)
            if not retired and not configured_workprompts:
                continue
            native = ["kanban", "terminal", "file"] if retired & retired_native_toolsets else []
            enabled = list(dict.fromkeys([
                *(name for name in current if name not in retired),
                *native, "skills", "hermes_kanban_memory",
            ]))
            if enabled != current:
                command([*profile_config, f"platform_toolsets.{platform}", json.dumps(enabled)], env=env)
    if configured_workprompts:
        runner = home / "scripts" / "hermes-kanban-proxy.sh"
        invocation = shlex.join([sys.executable, str(destination / "code" / "proxy_cron.py")])
        write_file(runner, f'#!/usr/bin/env bash\nset -euo pipefail\nexec {invocation} "$@"\n', mode=0o700)
    lock_managed_skills(needs_lock, env)
    print(f"Installed Hermes Kanban tooling for {', '.join(installed)} in {home}")


def card_dir(args, *, create=True):
    if not CARD_PATTERN.fullmatch(args.card) or not BOARD_PATTERN.fullmatch(args.board):
        raise WorkflowError("Invalid Kanban card ID or board name")
    directory = hermes_home() / "kanban-workflow" / "cards" / args.board / args.card
    if create:
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    return directory


def hermes_env():
    home = str(hermes_home())
    return {**os.environ, "HERMES_HOME": home, "HERMES_KANBAN_HOME": home}


def read_card_data(args, card_id=None):
    env = hermes_env()
    return json.loads(command(["hermes", "kanban", "--board", args.board, "show", "--json", "--",
                               card_id or args.card], env=env))


def read_card(args):
    show = read_card_data(args)
    return show["task"], show["comments"]


def references_db(args):
    worker = os.environ.get("HERMES_KANBAN_TASK")
    if worker:
        if (worker != args.card or os.environ.get("HERMES_KANBAN_BOARD") != args.board
                or os.environ.get("HERMES_KANBAN_RUN_ID") != str(args.run_id)):
            raise WorkflowError("The References update does not match the dispatched board, card and run")
        if pin := os.environ.get("HERMES_KANBAN_DB"):
            return Path(pin).expanduser()
        raise WorkflowError("The dispatcher did not pin the worker to a Kanban database")
    boards = json.loads(command(["hermes", "kanban", "--board", args.board, "boards", "list", "--json"],
                                env=hermes_env()))
    for board in boards:
        if board["slug"] == args.board and not board.get("archived"):
            return Path(board["db_path"]).expanduser()
    raise WorkflowError("The selected Kanban board is unavailable")


@contextmanager
def board_write(database):
    """Serialize a workflow transition with Hermes claims on the same board."""
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True, timeout=5)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        yield db


def defer_worker_start(args, profile, lane, result):
    """Release this claim through Hermes' infrastructure retry cooldown."""
    if os.environ.get("HERMES_DELEGATED_CHILD_CONTEXT"):
        raise WorkflowError("Releasing a worker claim requires the card launcher or project host")
    now = int(time.time())
    metadata = json.dumps({**result, "infrastructure": True, "retry_status": lane})
    with board_write(references_db(args)) as db:
        updated = db.execute(
            "UPDATE tasks SET status = ?, current_run_id = NULL, claim_lock = NULL, claim_expires = NULL, "
            "worker_pid = NULL, worker_started_at = NULL "
            "WHERE id = ? AND current_run_id = ? AND status = 'running' AND assignee = ?",
            (lane, args.card, args.run_id, profile),
        )
        if updated.rowcount != 1 or db.execute(
            "UPDATE task_runs SET status = 'spawn_failed', outcome = 'spawn_failed', ended_at = ?, "
            "error = ?, metadata = ?, claim_expires = NULL "
            "WHERE id = ? AND task_id = ? AND profile = ? AND status = 'running' AND ended_at IS NULL",
            (now, result["status"], metadata, args.run_id, args.card, profile),
        ).rowcount != 1:
            raise WorkflowError("The card claim changed before the host pressure deferral")
        db.execute(
            "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, ?, ?, ?, ?)",
            (args.card, args.run_id, result["status"], metadata, now),
        )


def board_event(db, card, kind, payload):
    db.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
               (card, kind, json.dumps(payload), int(time.time())))


def board_comment(db, card, actor, message):
    message = plain_comment(message)
    db.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
               (card, actor, message, int(time.time())))
    board_event(db, card, "commented", {"author": actor, "len": len(message)})


def verified_reference_urls(result):
    if result["status"] != "ready":
        return []
    evidence = result.get("metadata", {})
    requests = evidence.get("pull_requests", [evidence])
    return list(dict.fromkeys(
        reference_url(pr["pr_url"]) for pr in requests
        if pr.get("pr_url") and (
            {"head_sha", "published_head_sha"}.isdisjoint(pr)
            or pr.get("head_sha") and pr["head_sha"] == pr.get("published_head_sha")
        )
    ))


def writeback_references(args, result, *, initial):
    urls = verified_reference_urls(result)
    if not urls:
        return result
    try:
        if os.environ.get("HERMES_DELEGATED_CHILD_CONTEXT"):
            raise WorkflowError("References writeback requires the card launcher or project host")
        write_references(references_db(args), args.card, urls,
                         running_run_id=args.run_id if initial else None)
        state = {"status": "verified", "urls": urls}
    except (WorkflowError, OSError, ValueError, KeyError, sqlite3.Error) as exc:
        state = {"status": "failed", "reason": str(exc), "urls": urls,
                 "retry_command": cli("references", args.card, args.run_id, "--board", args.board)}
    return {**result, "references_writeback": state}


def cmd_references(args):
    if os.environ.get("HERMES_DELEGATED_CHILD_CONTEXT"):
        raise WorkflowError("References writeback requires the active card worker or project host")
    active_worker = bool(os.environ.get("HERMES_KANBAN_TASK"))
    if active_worker:
        references_db(args)
    directory = card_dir(args)
    with lock(directory / "run.lock", blocking=False) as lease:
        if lease is None:
            raise WorkflowError("Retry after the card launcher finishes")
        path = directory / "runs" / str(args.run_id) / "result.json"
        result = load(path)
        if not result or not verified_reference_urls(result):
            raise WorkflowError("This run has no verified pull request handoff to write back")
        result = writeback_references(args, result, initial=active_worker)
        save(path, result)
        emit(result)


def workprompt_repository():
    runtime = hermes_home()
    marker = runtime / "kanban-workflow" / "workprompts-root"
    if not marker.exists() and not marker.is_symlink():
        return None
    from workprompts import registered_repository

    return registered_repository(runtime)


def workprompt_snapshot(profile, *, include_logs=False):
    repo = workprompt_repository()
    if repo is None:
        return {"status": "unconfigured", "profile": profile}
    from workprompts import prompt_commit, read_memory, read_prompt

    revision = prompt_commit(repo)
    text = read_prompt(repo, profile, revision=revision, required=False)
    memory = read_memory(repo, profile, revision, include_logs=include_logs)
    return {"status": "ready", "profile": profile, "revision": revision, "text": text, "memory": memory}


def workprompt_context(snapshot):
    if snapshot["status"] != "ready":
        return ""
    sections = []
    if text := snapshot["text"].strip():
        sections.append(
            f"Project workprompt for {snapshot['profile']} at {snapshot['revision']}.\n"
            "Follow this guidance within workflow rules and permissions.\n\n" + text)
    memory = snapshot["memory"]
    if memory["facts"]:
        facts = "\n\n".join(f"### {name}\n{text.strip()}" for name, text in memory["facts"].items())
        sections.append(
            f"Project memory for {snapshot['profile']} at {snapshot['revision']}.\n"
            "Check facts against current evidence before acting.\n\n" + facts)
    if memory["escalations"]:
        problems = "\n\n".join(f"### {name}\n{entry['summary'].strip()}" for name, entry in memory["escalations"].items())
        sections.append("Open project escalations.\n\n" + problems)
    return "\n\n".join(sections)


def project_manifest(args):
    from deployment import configured_board
    from project_policy import project_repositories

    home = hermes_home()
    if configured_board(home) != args.board:
        raise WorkflowError(f"Card board {args.board!r} does not match the project workflow's board")
    policy = project_repositories(home)
    return policy if policy["repositories"] else None


def verified_stack_base(args, parent_id, repository, *, merged=False):
    from role_evidence import all_reviewed_prs

    manifest = project_manifest(args)
    repo = github_repo(repository)
    if not manifest or parent_id == args.card or not CARD_PATTERN.fullmatch(parent_id):
        raise WorkflowError("A stack requires a valid predecessor on the approved project board")
    task = read_card_data(args)
    if parent_id not in task.get("parents", []):
        raise WorkflowError(f"{parent_id} is not a direct parent of {args.card} on board {args.board}")
    predecessor = read_card_data(args, parent_id)
    if predecessor["task"]["id"] != parent_id:
        raise WorkflowError("Hermes returned a different predecessor card")
    if merged and predecessor["task"]["status"] not in ("done", "archived"):
        raise WorkflowError("The merged predecessor must still have a completed independent review")
    approved = all_reviewed_prs(predecessor, allow_stacked=True, require_done=not merged)
    matches = [(url, head) for url, head in approved.values()
               if PR_PATTERN.fullmatch(url)[1].lower() == repo]
    if len(matches) != 1:
        raise WorkflowError(f"Predecessor {parent_id} has no unique internally approved PR for {repo}")
    url, head = matches[0]
    pr = read_pr(url, repo)
    branch = f"kanban/{parent_id}"
    if (reference_url(pr["url"]) != reference_url(url) or head_repository(pr).lower() != repo
            or pr["headRefName"] != branch or pr["headRefOid"] != head
            or pr["state"] != ("MERGED" if merged else "OPEN")):
        raise WorkflowError(f"Predecessor {parent_id} is not {'merged' if merged else 'open'} at its approved "
                            f"head {head} on {repo}:{branch}")
    proof = dict(card=parent_id, pr_url=reference_url(url), head_sha=head, branch=branch)
    if merged:
        merge = (pr.get("mergeCommit") or {}).get("oid") or ""
        if not COMMIT.fullmatch(merge) or pr["baseRefName"] != project_final(manifest, repo):
            raise WorkflowError(f"Predecessor {parent_id} has no verified merge into the approved final branch")
        proof["merge_sha"] = merge
    return proof


def component_specs(intake, manifest):
    if "components" in intake:
        return intake["components"]
    if not manifest:
        return None
    if intake["deliverable"] == "pr":
        return intake_components([{
            "name": "primary", "repository": intake["repository"], "mode": "pr",
            "branch": intake["branch"], "pr": intake["pr"],
        }], intake["deliverable"])
    if intake["repository"] or intake["branch"] or intake["pr"]:
        raise WorkflowError("Specify read-only project dependencies as components pinned to exact commits")
    return []


def read_running_card(args):
    show = read_card_data(args)
    card = show["task"]
    if card["id"] != args.card or card["status"] != "running" or not card["assignee"]:
        raise WorkflowError("The card must have an active implementation run")
    running = [run for run in show["runs"] if run.get("status") == "running" and run["profile"] == card["assignee"]]
    if len(running) != 1 or not card.get("workspace_path"):
        raise WorkflowError("The dispatcher has not prepared this card's run")
    run_id = running[0]["id"]
    if args.run_id != run_id or card.get("current_run_id") not in (None, run_id):
        raise WorkflowError("The card now belongs to a different Kanban run")
    if any(event["kind"] == "claimed" and event["run_id"] == run_id
           and (event["payload"] or {}).get("source_status") == "review" for event in show["events"]):
        raise WorkflowError("The active card run is a review")
    if os.environ.get("HERMES_KANBAN_TASK") and (
        os.environ["HERMES_KANBAN_TASK"], os.environ.get("HERMES_KANBAN_BOARD"),
        os.environ.get("HERMES_KANBAN_RUN_ID"),
    ) != (args.card, args.board, str(run_id)):
        raise WorkflowError("The launcher does not match the dispatched board, card and run")
    return {**card, "current_run_id": run_id}, show["comments"]


def saved_thread(directory):
    thread = load(directory / "thread.json", {})
    return thread if thread.get("started", True) and thread.get("thread_id") else None


def pending_session_restart(directory, thread):
    restart = load(directory / SESSION_RESTART, {})
    return restart if thread and restart.get("thread_id") == thread["thread_id"] else None


def read_intake(path):
    return validate_intake(load(path))


def validate_intake(value):
    if not isinstance(value, dict) or not isinstance(value.get("instruction"), str):
        raise WorkflowError("Supply an instruction string in the input JSON")
    instruction = value["instruction"]
    deliverable = value.get("deliverable")
    if isinstance(deliverable, str):
        deliverable = deliverable.strip()
    if "deliverable" in value and deliverable not in ("pr", "other"):
        raise WorkflowError("Use pr or other for the deliverable")

    if "components" in value:
        if value.keys() - {"instruction", "deliverable", "components"}:
            raise WorkflowError("Specify repository and PR details in the component entries")
        components = intake_components(value["components"], deliverable)
        deliverable = "pr" if any(item["mode"] == "pr" for item in components) else "other"
        return dict(instruction=instruction, deliverable=deliverable, components=components)

    checkout_fields = {"repository", "branch", "pr"}
    if value.keys() - checkout_fields - {"instruction", "deliverable"}:
        raise WorkflowError("Use repository, branch, or pr to specify checkout details")
    checkout = {key: value.get(key) for key in checkout_fields}
    if not all(item is None or isinstance(item, str) for item in checkout.values()):
        raise WorkflowError("Checkout details must be strings or null")
    checkout = {key: (item or "").strip() or None for key, item in checkout.items()}
    deliverable = deliverable or ("pr" if checkout["pr"] else "other")
    return dict(instruction=instruction, deliverable=deliverable, **checkout)


def require_reported_ancestor(repository, url, before, head, description, *, env=None):
    if not COMMIT.fullmatch(before or "") or not COMMIT.fullmatch(head or ""):
        raise WorkflowError(f"{url} is missing the commit needed to verify the {description}")
    if before != head and command(
        ["gh", "api", f"repos/{repository}/compare/{before}...{head}", "--jq", ".status"],
        **({"env": env} if env is not None else {}),
    ) != "ahead":
        raise WorkflowError(f"{url} does not include the {description} {before}")


def reported_pr_links(args, work, urls, verification, *, env=None, verify_checkout=None):
    previous = {reference_url(item["pr_url"]): item for item in work["reported_prs"]}
    project_bases = work.get("project_pr_bases")
    urls = dict.fromkeys(reference_url(link) for link in urls)
    if project_bases is not None:
        for url, saved in previous.items():
            if saved.get("stack_parent") and not saved.get("stack_retargeted") and url not in urls:
                raise WorkflowError(f"Retargeting must use the existing child pull request {url}")
    pulls = []
    for url in urls:
        repository = PR_PATTERN.fullmatch(url)[1]
        if project_bases is not None and repository not in project_bases:
            raise WorkflowError(f"{repository} is outside the project's approved PR repositories")

        pr = read_pr(url, repository, **({"env": env} if env is not None else {}))
        head = pr["headRefOid"]
        if reference_url(pr["url"]) != url or not COMMIT.fullmatch(head or ""):
            raise WorkflowError(f"GitHub did not return the expected pull request and head for {url}")
        saved = previous.get(url, {})
        merged = (pr["state"] == "MERGED" and saved.get("head_sha") == head
                  and saved.get("base_branch") == pr["baseRefName"])
        if not merged:
            verify_draft(pr, verification)
        link = {"pr_url": url, "head_sha": head, "base_branch": pr["baseRefName"]}
        if project_bases is not None:
            base = pr["baseRefName"]
            base_sha = pr.get("baseRefOid")
            required_head = None
            if base not in project_bases[repository]:
                parent = base.removeprefix("kanban/")
                if not base.startswith("kanban/") or not CARD_PATTERN.fullmatch(parent):
                    raise WorkflowError(f"{url} targets a branch outside the approved project bases")
                if saved.get("stack_parent") and (saved["stack_parent"] != parent or saved.get("stack_retargeted")):
                    raise WorkflowError(f"{url} cannot change its saved stack to {base}")
                proof = verified_stack_base(args, parent, repository)
                required_head = proof["head_sha"]
                link.update(target=repository, stack_parent=parent, stack_base=proof)
            elif saved.get("stack_parent"):
                final = project_final(project_manifest(args), repository)
                if base != final:
                    raise WorkflowError(f"{url} must retarget to the approved final branch {final}")
                parent = saved["stack_parent"]
                proof = verified_stack_base(args, parent, repository, merged=True)
                if any(proof.get(key) != value for key, value in saved["stack_base"].items()):
                    raise WorkflowError(f"The merged predecessor no longer matches the original stack for {url}")
                required_head = proof["merge_sha"]
                link.update(target=repository, stack_parent=parent, stack_base=proof, stack_retargeted=True)
            if required_head:
                branch = f"kanban/{args.card}"
                if pr["headRefName"] != branch or head_repository(pr).lower() != repository:
                    raise WorkflowError(f"{url} must use the stacked card branch {branch} in {repository}")
                if link.get("stack_retargeted") and not merged:
                    if branch_tip(repository, branch, env=env) != head:
                        raise WorkflowError(f"{url} head differs from the live branch {branch}")
                    base_sha = branch_tip(repository, base, env=env)
                    require_reported_ancestor(repository, url, required_head, base_sha,
                                              f"verified predecessor commit on {base}", env=env)
                else:
                    require_reported_ancestor(repository, url, required_head, head, "verified predecessor commit", env=env)
                require_reported_ancestor(repository, url, base_sha, head, "approved base", env=env)
                if saved.get("head_sha"):
                    require_reported_ancestor(repository, url, saved["head_sha"], head, "previously verified head", env=env)
        if verify_checkout is not None and not merged:
            link["checkout_source"] = verify_checkout(pr, saved)
        pulls.append(link)
    return pulls


def collect_verified_prs(evidence):
    pulls = [item for item in evidence["components"]
             if item.get("pr_url") and item["head_sha"] == item.get("published_head_sha")]
    evidence["pull_requests"] = pulls
    if len(pulls) == 1:
        for key in ("pr_url", "head_sha", "published_head_sha", "base_branch", "checks", "head_repository",
                    "mergeable", "verification_checkout", "unpushed_commits", "local_changes"):
            evidence[key] = pulls[0][key]


def cmd_inspect(args):
    directory = card_dir(args)
    work = load(directory / "work.json")
    if load_request(directory):
        from roles import implementation_handoff

        if handoff := implementation_handoff(read_card_data(args)):
            run = directory / "runs" / str(handoff["id"])
            receipt = load(run / "result.json", {})
            if receipt.get("metadata", {}).get("evidence_draft"):
                work = load(run / "evidence" / "work.json")
    if not work:
        raise WorkflowError("The card workspace has not been prepared")
    if work.get("reported_prs"):
        emit({"workspace": work["cwd"], "repository": work["repository"], "pull_requests": work["reported_prs"]})
        return
    workspace = Path(work["cwd"])
    if not workspace.is_dir():
        raise WorkflowError(f"The card workspace is unavailable: {workspace}")
    evidence = {"workspace": str(workspace), "repository": work["repository"]}
    if "components" in work:
        declarations = {item["name"]: {"verification_checkout": item.get("verification_checkout")}
                        for item in work["components"] if item.get("verification_checkout")}
        try:
            if draft := work.get("evidence_draft"):
                evidence["evidence_draft"] = draft
                check_draft(draft)
            for component in work["components"]:
                check_component_stack(component, lambda *pos, **kw: verified_stack_base(args, *pos, **kw))
            evidence["components"] = check_components(work, declarations)
            collect_verified_prs(evidence)
        except (WorkflowError, OSError, ValueError, RuntimeError) as exc:
            evidence["pr_problem"] = str(exc)
        emit(evidence)
        return
    if work["repository"]:
        evidence.update(git_evidence(workspace))
    if work.get("target"):
        try:
            verify_pr_checkout(work, evidence, declared_checkout=work.get("verification_checkout"))
        except (WorkflowError, OSError, ValueError, RuntimeError) as exc:
            evidence["pr_problem"] = str(exc)
    emit(evidence)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    install = subcommands.add_parser("install", help="install or update the native Hermes profiles")
    install.add_argument("--provider")
    install.add_argument("--profile-model", action="append", nargs=2, metavar=("PROFILE", "MODEL"))
    install.add_argument("--codex-model", help="default Codex model for workflow jobs")
    install.add_argument("--refresh", action="store_true", help="refresh managed files and preserve model settings")
    install.set_defaults(handler=cmd_install)
    for name, handler in (("inspect", cmd_inspect), ("references", cmd_references)):
        sub = subcommands.add_parser(name)
        sub.add_argument("card")
        if name == "references":
            sub.add_argument("run_id", type=int)
        sub.add_argument("--board", default=os.environ.get("HERMES_KANBAN_BOARD") or "default")
        sub.set_defaults(handler=handler)
    args = parser.parse_args()
    try:
        args.handler(args)
    except (WorkflowError, ValueError, OSError, KeyError, WebSocketException) as exc:
        emit({"status": "blocked", "reason": str(exc)})
        return 1
    return 0


if __name__ == "__main__":
    # Older cards can contain a command pointing to this script.
    if len(sys.argv) > 1 and sys.argv[1] in ("run", "session", "connect", "network-proxy"):
        os.execv(sys.executable, [sys.executable, str(SOURCE / "codex_runner.py"), *sys.argv[1:]])
    sys.exit(main())
