#!/usr/bin/env python3
"""Launch Codex for a Hermes Kanban card and manage its session."""
# Copyright (c) 2026

import argparse
import fcntl
import os
from pathlib import Path
import re
import shlex
import signal
import sys
import time

from websockets.exceptions import WebSocketException

from codex_session import LINK_REPORT_SCHEMA, Cancelled, RpcError, WorkflowError, app_server, read_report
from components import (check_component_stack, check_components, component_plans, intake_components,
                        prepare_components, save_verified_components)
from evidence_only import applies, approved_base, check_draft, load_request
from kanban import (CODEX_MODEL_FILE, PUBLICATION_EVIDENCE, SESSION_RESTART, SOURCE, card_dir,
                    cli as kanban_cli, collect_verified_prs, component_specs, emit, hermes_home, load, lock,
                    native_worktree_evidence, pending_session_restart, plain_repository_marker,
                    plain_repository_workspace, project_manifest, project_pin, project_workspace, read_card,
                    read_card_data, read_intake, read_running_card, references_db, reported_pr_links, save, saved_thread,
                    validate_intake, verified_reference_urls, verified_stack_base, workprompt_repository,
                    writeback_references)
from repository import git_evidence, github_repo, prepare_native_workspace, prepare_workspace, verify_pr_checkout
from worker_github import developer_environment
from worker_sandbox import DEFAULT_POLICY, POLICY_PATH, launch_configuration, validate_policy


NEXT_NETWORK_PROXY = "network-proxy.next.json"
DESCRIPTION_MODEL = re.compile(r"^model:[ \t]*(\S+)[ \t\r]*$", re.MULTILINE)
NETWORK_DENIAL = re.compile(
    r'''Network access to \\?["']([a-z0-9][a-z0-9.-]*)\\?["'] was blocked: domain is not on the allowlist''',
    re.IGNORECASE,
)
PROXY_DENIAL = re.compile(
    r'"status"\s*:\s*"blocked"\s*,\s*"host"\s*:\s*"([a-z0-9.-]+)"\s*,\s*"reason"\s*:\s*"not_allowed"',
    re.IGNORECASE,
)

HOST_CONNECTION_FAILURE = re.compile(
    r"""(?:could not resolve host:\s*|(?:could not|couldn't|cannot|failed to|unable to|error)\s+"""
    r"""(?:connect(?:ing)? to|reach)\s+)[`'"]?([a-z0-9][a-z0-9.-]*\.[a-z0-9-]+)\b""",
    re.IGNORECASE,
)
GITHUB_CONNECTION_FAILURE = re.compile(
    r"(?:could not|couldn't|cannot|failed to|unable to)\s+(?:reach|connect to|access)\s+GitHub\b(?![.-][a-z0-9])",
    re.IGNORECASE,
)


def codex_cli(*args):
    return shlex.join([sys.executable, str(SOURCE / "codex_runner.py"), *map(str, args)])


def codex_env(workspace=None, *, managed=False):
    env = {**os.environ, "CODEX_HOME": str(hermes_home() / "codex"), "GIT_TERMINAL_PROMPT": "0"}
    if managed or project_pin().is_file() or plain_repository_marker().is_file():
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
                    "HERMES_GITHUB_APP_CONFIG", "HERMES_GITHUB_APP_KEY"):
            env.pop(key, None)
    if workspace is not None:
        # A Hermes scratch directory can sit inside the configuration repository.
        env["GIT_CEILING_DIRECTORIES"] = str(workspace.parent)
    return env


def worker_sandbox_policy():
    from project_policy import read_project_setting, recorded_repository

    home = hermes_home()
    policy = read_project_setting(home, POLICY_PATH)
    if policy is not None:
        try:
            return validate_policy(policy)
        except ValueError as error:
            raise ValueError(f"{POLICY_PATH}: {error}") from error
    key = home / "kanban-workflow" / "credentials" / "github-app.pem"
    if recorded_repository(home) is not None or key.exists() or key.is_symlink():
        return DEFAULT_POLICY
    return None


def files_for_run(directory, run_id):
    run_dir = directory / "runs" / str(run_id)
    run_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    return run_dir


def evidence_for_run(args, directory, card, run_id):
    request = load_request(directory)
    if not request:
        return None
    previous = max((run for run in read_card_data(args)["runs"] if run["id"] < run_id),
                   key=lambda run: run["id"], default=None)
    if previous and applies(request, card["workspace_path"], previous["id"]):
        if not previous.get("ended_at") or previous["profile"] != card["assignee"]:
            raise WorkflowError("The evidence request is pinned to a different implementation run")
        if (request["board"], request["card"]) != (args.board, args.card):
            raise WorkflowError("The evidence request does not match the current board and card")
        return request
    return None


def operator_session_command(args):
    if project_pin().is_file() or plain_repository_marker().is_file():
        from project import WORKSPACE_ROOT_FILE

        home = hermes_home()
        launcher = home.parent / "session.sh"
        if ((home / WORKSPACE_ROOT_FILE).is_file()
                and not launcher.is_symlink() and launcher.is_file() and os.access(launcher, os.X_OK)):
            try:
                with launcher.open("rb") as script:
                    managed = script.read(256).splitlines()[3:4] == [b"# Hermes Kanban session launcher."]
            except OSError:
                managed = False
            if managed:
                return shlex.join(["./session.sh", args.card, "--board", args.board])
        return codex_cli("connect", args.card, "--board", args.board)
    board = () if args.board == "default" else ("--board", args.board)
    return shlex.join(["./workflow/session.sh", args.card, *board])


def codex_model(card, comments, default):
    if selection := DESCRIPTION_MODEL.search(card.get("body") or ""):
        return selection.group(1)
    from board_settings import board_settings

    authors = board_settings(workprompt_repository()).get("model_override_comment_authors", ())
    for comment in reversed(comments):
        if comment["author"] not in authors:
            continue
        body = comment["body"].strip()
        if not body.startswith("model:") or len(body.splitlines()) != 1:
            continue
        return body.removeprefix("model:").strip() or default
    return default


def take_network_proxy_override(path):
    mode = load(path, "inherit")
    if mode not in ("inherit", "on", "off"):
        raise WorkflowError("Invalid managed network proxy setting")
    path.unlink(missing_ok=True)
    return mode


def cmd_network_proxy(args):
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise WorkflowError("Set the next Codex launch policy from outside a dispatched worker")
    if args.mode == "on" and worker_sandbox_policy() is not None:
        raise WorkflowError("Edit the project Codex sandbox settings before relaunching the card")
    directory = card_dir(args)
    with lock(directory / "run.lock", blocking=False) as lease:
        if lease is None:
            raise WorkflowError("The card has a live or cleaning-up Codex session")
        card, _ = read_card(args)
        if card["status"] not in ("blocked", "triage", "todo", "ready"):
            raise WorkflowError("Set the network policy before dispatching a card run")
        path = directory / NEXT_NETWORK_PROXY
        if args.mode == "inherit":
            path.unlink(missing_ok=True)
        else:
            save(path, args.mode)
    emit({"card": args.card, "next_managed_network_proxy": args.mode})


def codex_workspace_context(work):
    if "reported_prs" in work:
        instruction = ["Work in the Hermes card workspace. Find and prepare any additional checkouts the task needs."]
        if work.get("workspace_mode") == "single-repository":
            instruction.append(f"Use the Hermes worktree on branch {work['push_branch']} for this repository. "
                               "Read AGENTS.md when present and leave the worktree clean.")
        if bases := work.get("project_pr_bases"):
            instruction.append(f"Use branch kanban/{work['card']} for project PRs. Approved PR bases are "
                               + ", ".join(f"{repo}: {' or '.join(branches)}" for repo, branches in bases.items()) + ".")
        if work["reported_prs"]:
            instruction.append("Previous PRs for this card are "
                               + ", ".join(item["pr_url"] for item in work["reported_prs"]) + ".")
        instruction.append("Use git and gh to publish the PRs called for by the task. Open new PRs as drafts. In pull_requests, report "
                           "the full URLs of the PRs for this card, including still-relevant siblings from earlier work. "
                           "Use an empty list for a result that stays local.")
        return "\n".join(instruction)

    instruction = ""
    if work.get("workspace_mode") == "single-repository":
        instruction += (f"Use this Hermes card worktree on branch {work['push_branch']}. Read the repository's "
                        "AGENTS.md when present. Keep the worktree on this branch, commit repository changes here, "
                        "and leave the worktree clean. Set verification_checkout to null.\n")
        if work["target"]:
            destination = work.get("verified_pr") or work["initial_pr"]
            if destination:
                instruction += f"Update {destination} from this branch.\n"
            else:
                instruction += f"Publish this branch to {work['target']} and open a PR into {work['base_branch']}.\n"
            instruction += "Return the PR URL.\n\n"
        else:
            instruction += "Keep the changes and verification local. Set pr_url to null.\n\n"
    elif "components" in work:
        instruction += "Use the prepared Git checkouts at these workspace-relative paths for component work.\n"
        for component in work["components"]:
            path = Path(component["cwd"]).relative_to(work["cwd"])
            if component.get("merged_pr"):
                instruction += (f"- {component['name']}: {path}, preserve the merged PR's exact tested head "
                                f"{component['verified_head_sha']} for integration evidence.\n")
                continue
            if component["mode"] == "read_only":
                instruction += f"- {component['name']}: {path}, read-only checkout.\n"
                continue
            destination = component.get("verified_pr") or component["initial_pr"] or component["target"]
            instruction += (f"- {component['name']}: {path}, PR {destination}, base {component['base_branch']}, "
                            f"base commit {component['base_sha']}, head branch {component['push_branch']}.\n")
        has_pr = any(component["mode"] == "pr" for component in work["components"])
        if has_pr or not work["components"]:
            instruction += "Find any other repositories needed for testing or investigation from the task.\n"
        if has_pr and work["host_publication"]:
            instruction += ("Include the specified base commit in each tested PR head and preserve existing published "
                            "commits when integrating a new base. Commit and push the tested changes, leave each checkout clean, "
                            "and open or update the draft PRs. If a PR's specified base changed, update the existing draft. "
                            "Report the PR URLs and test commands and results.\n")
        elif has_pr:
            instruction += "Publish each PR component on its specified head branch and leave the checkouts clean.\n"
        instruction += ("Set top-level pr_url and verification_checkout to null. For each PR component, add a "
                        "pull_requests entry with component name, known PR URL or null, and verification_checkout "
                        "relative to that component's prepared path, or null when you used its prepared checkout.\n\n")
    elif work.get("repository"):
        instruction += "Leave the task's Git checkout clean and publish any task commits for a PR.\n\n"
    else:
        instruction += "This card uses a standalone scratch directory. Verify the requested deliverable directly.\n\n"
    if "components" not in work:
        instruction += "Set pull_requests to an empty list for this card.\n"
    if work.get("target") and work.get("workspace_mode") != "single-repository":
        pr = work.get("verified_pr") or work["initial_pr"]
        target = f"GitHub target {work['target']}, base branch {work['base_branch']}."
        if pr:
            target += f" Update the existing PR {pr}, using its head branch {work['push_branch']}."
        else:
            target += f" Open a PR using head branch {work['push_branch']}."
        if work["push_repository"]:
            target += f" The existing PR head repository is {work['push_repository']}."
        instruction += target + (
            " Return the PR URL. If you verified and published from a nested Git checkout, set "
            "verification_checkout to its path relative to the primary checkout. Leave both checkouts clean. "
            "Otherwise set verification_checkout to null.\n\n"
        )
    return instruction.strip()


def codex_instruction(card, intake, workspace_context, thread, *, restarting=False):
    task = "Continue the task from this conversation." if thread else f"Implement the task {card['title']}."
    sections = [task + " Work and verify in the current workspace. The calling worker handles "
                "the Kanban card and review handoff. Report what changed, the PR URLs, and verification evidence. "
                "Use blocked if the task cannot be completed. List deliverable files relative to the workspace."]
    if not thread or thread.get("workspace_context") != workspace_context:
        sections.append(workspace_context)
    if restarting:
        sections.append("Continue from the existing checkout and saved evidence. Inspect the current candidate before "
                        "editing. If this task publishes a PR, verify tests on the exact commit you publish and use "
                        "the publication instructions for this checkout. Rerun tests if the saved evidence does not prove that head.")
    if intake["instruction"].strip():
        sections.append(intake["instruction"])
    return "\n\n".join(sections)


def wait_for_handoff(client, initial, directory, live):
    operator_attached = False
    while True:
        try:
            client.receive(0.25)
        except TimeoutError:
            pass
        if initial not in client.completed or client.active:
            continue
        with lock(directory / "join.lock"):
            with lock(directory / "operator.lock", blocking=False) as disconnected:
                if disconnected and client.settled():
                    current = load(directory / "live.json", live)
                    operator_attached = current.get("operator_attached", False)
                    save(directory / "live.json", {**current, "accepting": False})
                    break
    return operator_attached


def safe_artifacts(workspace, items):
    artifacts = []
    for item in items:
        try:
            candidate = (workspace / item).resolve(strict=True)
        except (OSError, ValueError, RuntimeError):
            continue
        if candidate.is_relative_to(workspace) and candidate.is_file():
            relative = candidate.relative_to(workspace)
            if not set(relative.parts).intersection({".git", ".codex", ".aws"}):
                artifacts.append(str(candidate))
    return list(dict.fromkeys(artifacts))


def finish(directory, work, thread_id, initial, report, operator_attached, conversation, *, publication_args=None,
           report_args=None):
    workspace = Path(work["cwd"])
    if not operator_attached:
        if initial["status"] != "completed" or not report:
            raise WorkflowError("Codex did not return a valid handoff. Inspect the saved session")
        if report["status"] != "ready":
            raise WorkflowError(report["summary"])

    evidence = {"workspace": work["cwd"], "codex_thread_id": thread_id}
    artifacts = safe_artifacts(workspace, report["artifacts"]) if report else []
    if report_args is not None:
        try:
            pulls = reported_pr_links(report_args, work, (report or {}).get("pull_requests", []))
            if not pulls and work.get("workspace_mode") == "single-repository":
                native_worktree_evidence(work, evidence)
                if evidence["local_changes"]:
                    raise WorkflowError("Uncommitted files remain in the Hermes worktree")
                work = {**work, "verified_head_sha": evidence["head_sha"]}
        except (WorkflowError, OSError, ValueError, RuntimeError) as exc:
            return {"status": "blocked", "reason": str(exc), "metadata": evidence, "artifacts": artifacts}
        evidence["pull_requests"] = pulls
        save(directory / "work.json", {**work, "reported_prs": pulls})
        return {
            "status": "needs_assessment" if operator_attached and not pulls else "ready",
            "summary": report["summary"] if report else None,
            "verification": report["verification"] if report else None,
            "metadata": evidence, "artifacts": artifacts,
            "conversation": conversation if operator_attached else None,
        }
    if "components" in work:
        declarations = {item["component"]: item for item in (report or {}).get("pull_requests", [])}
        if (report or {}).get("pr_url") or (report or {}).get("verification_checkout"):
            raise WorkflowError("Report multi-repository PRs in pull_requests by component name")
        checkouts = {name: {"verification_checkout": item.get("verification_checkout")}
                     for name, item in declarations.items()} if publication_args else declarations
        try:
            components = check_components(work, checkouts)
            evidence.update(title=work.get("title"), components=components)
            if publication_args:
                components = verify_codex_publication(publication_args, directory, work, report, components, declarations)
        except (WorkflowError, OSError, ValueError, RuntimeError) as exc:
            return {"status": "blocked", "reason": str(exc), "metadata": evidence, "artifacts": artifacts}
        evidence["components"] = components
        collect_verified_prs(evidence)
        requests = [item for item in components if item["mode"] == "pr"]
        save(directory / "work.json", save_verified_components(work, components))
        status = "needs_assessment" if operator_attached and not requests else "ready"
        return {"status": status, "summary": None if operator_attached else report["summary"],
                "verification": None if operator_attached else report["verification"],
                "metadata": evidence, "artifacts": artifacts, "conversation": conversation if operator_attached else None}
    plain = work.get("workspace_mode") == "single-repository"
    if plain:
        try:
            native_worktree_evidence(work, evidence)
        except WorkflowError as error:
            return {"status": "blocked", "reason": str(error), "metadata": evidence, "artifacts": artifacts}
    elif work["repository"]:
        evidence.update(git_evidence(workspace))
    if work["target"]:
        proposed = report.get("pr_url") if report and not operator_attached else None
        declared = (report or {}).get("verification_checkout") or (
            work.get("verification_checkout") if operator_attached else None
        )
        try:
            verify_pr_checkout(work, evidence, proposed, declared)
        except (WorkflowError, OSError, ValueError, RuntimeError) as exc:
            return {"status": "blocked", "reason": str(exc), "metadata": evidence, "artifacts": artifacts}
        relative = Path(evidence["verification_checkout"]).relative_to(workspace.resolve())
        work = {**work, "verified_pr": evidence["pr_url"],
                "verification_checkout": str(relative) if relative.parts else None}
        if not plain:
            save(directory / "work.json", work)
    elif work["repository"] or plain:
        if evidence["local_changes"]:
            raise WorkflowError("Uncommitted files remain in the card workspace: " + ", ".join(evidence["local_changes"][:12]))
        if not plain and evidence["unpushed_commits"] != 0:
            raise WorkflowError("The Git checkout contains unpushed commits or their remote state is unknown")
    if plain:
        save(directory / "work.json", {**work, "verified_head_sha": evidence["head_sha"]})

    return {
        "status": "needs_assessment" if operator_attached and not work["target"] else "ready",
        "summary": None if operator_attached else report["summary"],
        "verification": None if operator_attached else report["verification"],
        "metadata": evidence,
        "artifacts": artifacts,
        "conversation": conversation if operator_attached else None,
    }


def verify_codex_publication(args, directory, work, report, candidates, declarations):
    from github_app import app_callback
    from publication import publish_candidates

    if not report or report["status"] != "ready" or not report["verification"].strip():
        raise WorkflowError("Report the published draft PRs and exact-head test evidence")
    card, _ = read_running_card(args)
    if os.environ.get("HERMES_KANBAN_TASK"):
        references_db(args)
    path = directory / "runs" / str(args.run_id) / PUBLICATION_EVIDENCE
    manifest = project_manifest(args)
    if not manifest or Path(work["cwd"]) != Path(card["workspace_path"]).resolve():
        raise WorkflowError("The approved project or the card workspace changed")
    plans = component_plans(component_specs(read_intake(path.with_name("intake.json")), manifest), manifest)
    if plans != work["component_plans"]:
        raise WorkflowError("The approved project component policy changed since this run")

    def stack_verifier(component):
        check_component_stack(component, lambda *pos, **kw: verified_stack_base(args, *pos, **kw))

    submitted = []
    for item in candidates:
        url = declarations.get(item["name"], {}).get("pr_url")
        if url and item.get("pr_url") and url.rstrip("/").casefold() != item["pr_url"].rstrip("/").casefold():
            raise WorkflowError(f"Component {item['name']} reports a different pull request from its saved draft")
        submitted.append({**item, "pr_url": url or item.get("pr_url")})
    verified = check_components(work, {}, expected=submitted)
    pending = [item for item in verified if item["mode"] == "pr" and not item.get("already_merged")]
    evidence = {"summary": report["summary"], "verification": report["verification"],
                "artifacts": safe_artifacts(Path(work["cwd"]), report["artifacts"]),
                "metadata": {"workspace": work["cwd"], "title": work["title"], "components": verified}}
    save(path, evidence)
    with app_callback():
        if pending:
            publish_candidates(manifest, pending, args.card, work["title"], body=report["summary"],
                               verification=report["verification"], stack_verifier=stack_verifier, update_only=True)
    return verified


def cancel_run(_number, _frame):
    raise Cancelled("The Kanban run was stopped. Resume the saved Codex thread to continue")


def allowlist_block(log_path, error="", *, sandbox=None):
    denied = set(NETWORK_DENIAL.findall(error) + PROXY_DENIAL.findall(error))
    network_disabled = sandbox is not None and not sandbox["network"]["enabled"]
    if network_disabled:
        denied.update(HOST_CONNECTION_FAILURE.findall(error))
        if GITHUB_CONNECTION_FAILURE.search(error):
            denied.update(("github.com", "api.github.com"))
    if not denied:
        return None
    try:
        with log_path.open(errors="replace") as log:
            for line in log:
                denied.update(NETWORK_DENIAL.findall(line) + PROXY_DENIAL.findall(line))
    except FileNotFoundError:
        pass
    hosts = sorted({host.lower() for host in denied})
    if sandbox is not None:
        repository = workprompt_repository()
        config = repository / POLICY_PATH if repository else POLICY_PATH
        enable = "set network.enabled to true and network.mode to limited, then " if network_disabled else ""
        guidance = (f"To restore Codex network access, edit the allowlist in {config}. "
                    f"In that file, {enable}set {', '.join(hosts)} to allow under network.domains. "
                    "Save and commit the change, then unblock the card for a new run.")
    else:
        config = hermes_home() / "codex" / "config.toml"
        guidance = f"Please add {', '.join(hosts)} to the active Codex network allowlist in {config}, then unblock the card."
    return {
        "status": "blocked",
        "reason": f"{guidance}\n\n{error.strip()}",
        "allowlist_hosts": hosts,
    }


def run_codex(directory, run_id, work, instruction, model, log_path, lease, *, network_proxy="inherit", sandbox=None,
              publication_args=None, thread=None, restarting=False, evidence_paths=(), report_args=None):
    cwd = Path(work["cwd"])
    if thread and Path(thread["cwd"]).resolve() != cwd:
        raise WorkflowError("The saved Codex thread belongs to a different workspace")
    options = {"network_proxy": network_proxy}
    profile = None
    if sandbox:
        if network_proxy not in ("inherit", "off"):
            raise WorkflowError("Clear the pending card proxy override and use the project sandbox settings")
        profile, options["config_overrides"] = launch_configuration(
            sandbox, hermes_home(), cwd, evidence_paths=evidence_paths, direct_network=network_proxy == "off",
        )
        options["network_proxy"] = "inherit"
    repositories = sorted({item["target"] for item in work.get("components", [])
                           if publication_args and item["mode"] == "pr" and not item.get("merged_pr")})
    if work.get("use_github_app"):
        repositories = [work["target"]]
    if report_args is not None:
        repositories = work.get("allowed_pr_repositories") or []
    environment = codex_env(cwd, managed=bool(sandbox) or bool(repositories))
    with developer_environment(environment, repositories) as env, app_server(
        cwd, env, log_path, lease_fd=lease.fileno(), **options,
    ) as (client, endpoint):
        if thread:
            thread_id = client.resume_thread(thread["thread_id"], cwd, model, permissions=profile)
        else:
            thread_id = client.open_thread(cwd, model, permissions=profile)
        if profile and client.permission_profile != profile:
            raise WorkflowError("Codex did not report the configured sandbox profile for this thread")
        if evidence_paths:
            tools = client.request("mcpServerStatus/list", {"threadId": thread_id, "limit": 100, "detail": "toolsAndAuthOnly"})
            if tools.get("nextCursor") or any(server.get("tools") for server in tools["data"]):
                raise WorkflowError("The evidence-only session exposed external MCP tools")
        current = {"thread_id": thread_id, "cwd": str(cwd)}
        if profile:
            current["sandbox_profile"] = profile
        if not thread and not restarting:
            save(directory / "thread.json", {**current, "started": False})
        if report_args is not None:
            client.output_schema = LINK_REPORT_SCHEMA
        initial = client.start_turn(cwd, model, instruction)
        save(directory / "thread.json", {**current, "started": True, "run_id": run_id,
                                         "workspace_context": codex_workspace_context(work)})
        if restarting:
            (directory / SESSION_RESTART).unlink(missing_ok=True)
        live = {"run_id": run_id, "thread_id": thread_id, "socket": str(endpoint),
                "accepting": True, "managed_network_proxy": network_proxy}
        save(directory / "live.json", live)
        operator_attached = wait_for_handoff(client, initial, directory, live)
        initial_turn = client.completed[initial]
        failed = next((turn for turn in client.completed.values() if turn["status"] == "failed"), None)
        if failed:
            error = failed.get("error") or {"message": "A turn in the Codex session failed"}
            if failed is initial_turn:
                raise RpcError("turn/completed", error)
            raise WorkflowError(error.get("message", "A turn in the Codex session failed"))
        transcript = client.conversation(initial) if operator_attached else None
        if report_args is None:
            report = read_report(client.messages.get(initial))
        else:
            report = read_report(client.messages.get(initial), links_only=True)
    if (network_proxy != "off" and not operator_attached and not evidence_paths and initial_turn["status"] == "completed"
            and report and report["status"] == "blocked"):
        if denial := allowlist_block(log_path, report["summary"], sandbox=sandbox):
            return denial
    # A recovered command denial is not a blocker for a verified completed turn.
    return finish(
        directory, work, thread_id, initial_turn, report, operator_attached, transcript,
        publication_args=publication_args, report_args=report_args,
    )


def run_evidence(args, run_dir, request, card, instruction, model, log_path, lease, sandbox, *, network_proxy):
    if not instruction.strip():
        raise WorkflowError("Supply the test or diagnosis to run on the pinned draft")
    save(run_dir / "intake.json", {"instruction": instruction})
    manifest = project_manifest(args)
    if not manifest or approved_base(manifest, request["repository"]) != request["base"]:
        raise WorkflowError("The draft base no longer matches approved project policy")
    pins = intake_components(request["components"], "other")
    if not any(github_repo(pin["repository"]).lower() == request["repository"] and pin["revision"] == request["head"]
               for pin in pins):
        raise WorkflowError("The evidence plan must pin the requested draft's exact head")
    check_draft(request)
    workspace = hermes_home() / "kanban" / "evidence" / args.board / args.card / str(args.run_id)
    workspace.mkdir(parents=True, mode=0o700, exist_ok=True)
    evidence_directory = run_dir / "evidence"
    state = evidence_directory / "work.json"
    work = prepare_components(workspace, args.card, pins, load(state), manifest,
                              lambda value: save(state, value))
    work = {**work, "title": card["title"], "evidence_draft": {key: request[key] for key in ("url", "repository", "base", "head")}}
    save(state, work)
    details = ("Test the pinned draft commit and dependencies. Keep pinned checkouts unchanged. Use cached dependencies "
               "and write build output or logs in a separate directory under this workspace. Report the exact head, "
               "commands, and results. Return test receipts as artifacts.")
    instruction = codex_instruction(card, {"instruction": details + "\n\n" + instruction}, codex_workspace_context(work), None)
    try:
        result = run_codex(evidence_directory, args.run_id, work, instruction, model, log_path, lease,
                           network_proxy=network_proxy, sandbox=sandbox or DEFAULT_POLICY,
                           evidence_paths=[item["cwd"] for item in work["components"]])
    finally:
        (evidence_directory / "live.json").unlink(missing_ok=True)
    check_draft(request)
    if result["status"] == "ready":
        if not result.get("artifacts") or not (result.get("verification") or "").strip():
            raise WorkflowError("Evidence-only handoff requires test receipts and verification details")
        result["metadata"]["evidence_draft"] = work["evidence_draft"]
    return result


def prepare_reported_workspace(args, workspace, card, source, manifest, previous):
    from github_app import read_project_config

    work = {"cwd": str(workspace), "repository": None}
    repositories = None
    if source is not None:
        if card["workspace_kind"] != "worktree":
            raise WorkflowError("Choose a native worktree for this single-repository card")
        branch = card.get("branch_name") or f"wt/{args.card}"
        work = prepare_native_workspace(workspace, source, branch, {"deliverable": "other"}, None)
        repositories = set()
        if work["repository"]:
            try:
                repositories.add(github_repo(work["repository"]))
            except WorkflowError:
                pass
    elif manifest is not None:
        bases = {}
        for entry in [manifest["workspace"], *manifest.get("repositories", [])]:
            if entry.get("base_branch"):
                bases[github_repo(entry["url"])] = list(dict.fromkeys(
                    branch for branch in (entry["base_branch"], entry.get("final_branch")) if branch
                ))
        work["project_pr_bases"] = bases
        repositories = set(bases)

    config = read_project_config(hermes_home())
    if config is not None:
        authorized = set(config["repositories"])
        work["allowed_pr_repositories"] = sorted(authorized if repositories is None else authorized & repositories)

    previous = previous or {}
    reports = previous.get("reported_prs")
    if reports is None:
        reports = [
            {"pr_url": item["verified_pr"],
             **{key: item[key] for key in ("stack_parent", "stack_base", "stack_retargeted") if key in item}}
            for item in previous.get("components", [previous]) if item.get("verified_pr")
        ]
    return {**work, "card": args.card, "run_id": args.run_id, "reported_prs": reports}


def cmd_run(args):
    directory = card_dir(args)
    run_dir = files_for_run(directory, args.run_id)
    log_path = run_dir / "app-server.log"
    with lock(directory / "run.lock", blocking=False) as lease:
        if lease is None:
            raise WorkflowError("This card's launcher is already running or cleaning up its Codex session")
        if (saved := load(run_dir / "result.json")) is not None:
            emit(saved)
            return
        signal.signal(signal.SIGTERM, cancel_run)
        signal.signal(signal.SIGINT, cancel_run)
        fallback_from = None
        network_proxy = "inherit"
        sandbox = None
        thread = None
        try:
            card, comments = read_running_card(args)
            sandbox = worker_sandbox_policy()
            default_model = (hermes_home() / "kanban-workflow" / CODEX_MODEL_FILE).read_text().strip()
            model = codex_model(card, comments, default_model)
            intake_path = run_dir / "intake.json"
            direct = args.instruction_file is not None
            supplied = {"instruction": args.instruction_file.read_bytes().decode("utf-8")} if direct else load(intake_path)
            if not isinstance(supplied, dict) or not isinstance(supplied.get("instruction"), str):
                raise WorkflowError("Supply the task using --instruction-file")
            if request := evidence_for_run(args, directory, card, args.run_id):
                network_proxy = take_network_proxy_override(directory / NEXT_NETWORK_PROXY)
                result = run_evidence(args, run_dir, request, card, supplied["instruction"], model, log_path, lease,
                                      sandbox, network_proxy=network_proxy)
                result["managed_network_proxy"] = network_proxy
                save(run_dir / "result.json", result)
                emit(result)
                return
            kind = card["workspace_kind"]
            if kind not in ("scratch", "worktree"):
                raise WorkflowError("Choose a Hermes scratch or worktree workspace for this card")
            workspace = Path(card["workspace_path"]).resolve(strict=True)
            previous = load(directory / "work.json")
            thread = saved_thread(directory)
            source = plain_repository_workspace(args)
            manifest = project_manifest(args) if source is None else None
            restart = pending_session_restart(directory, thread)
            if restart and Path(thread["cwd"]).resolve() != workspace:
                raise WorkflowError("Session recovery requires the same checkout")
            saved_plan = None
            if not direct and (restart or (thread and set(supplied) == {"instruction"})):
                prior_run = restart["intake_run_id"] if restart else thread.get("run_id")
                if type(prior_run) is not int:
                    raise WorkflowError("The saved Codex session has no input plan. Supply the repository or deliverable details.")
                prior_path = directory / "runs" / str(prior_run) / "intake.json"
                saved_plan = read_intake(prior_path)
                if set(supplied) == {"instruction"}:
                    supplied = {**saved_plan, **supplied}
            intake = validate_intake(supplied)
            if (not thread or restart) and not intake["instruction"].strip():
                raise WorkflowError("Supply the relevant source excerpts to start a new Codex task")
            if manifest and not (
                workspace.is_relative_to(hermes_home() / "kanban")
                or workspace == project_workspace() / ".worktrees" / args.card
            ):
                raise WorkflowError("Use the project's isolated Hermes card workspace for component builds")
            specs = component_specs(intake, manifest) if not direct and source is None else None
            if not direct and restart and intake != {**saved_plan, "instruction": intake["instruction"]}:
                raise WorkflowError("Session recovery requires the saved intake plan")
            save(intake_path, intake)
            if direct:
                work = prepare_reported_workspace(args, workspace, card, source, manifest, previous)
            elif source is not None:
                if kind != "worktree":
                    raise WorkflowError("Choose a native worktree for this single-repository card")
                branch = card.get("branch_name") or f"wt/{args.card}"
                work = prepare_native_workspace(workspace, source, branch, intake, previous)
                if work["target"]:
                    from github_app import read_project_config

                    work["use_github_app"] = read_project_config(hermes_home()) is not None
            elif specs is None:
                if previous and "components" in previous:
                    raise WorkflowError("The saved session uses a component plan")
                work = prepare_workspace(workspace, kind, args.card, intake, previous)
            else:
                work = prepare_components(workspace, args.card, specs, previous, manifest,
                                          lambda state: save(directory / "work.json", state),
                                          lambda *pos, **kw: verified_stack_base(args, *pos, **kw))
                work = {**work, "title": card["title"], "run_id": args.run_id}
            save(directory / "work.json", work)
            if restart:
                thread = None
            instruction = codex_instruction(card, intake, codex_workspace_context(work), thread, restarting=bool(restart))
            network_proxy = take_network_proxy_override(directory / NEXT_NETWORK_PROXY)
            publication_args = args if manifest and any(item["mode"] == "pr" for item in work.get("components", [])) else None
            report_args = args if direct else None
            try:
                result = run_codex(directory, args.run_id, work, instruction, model, log_path, lease,
                                   network_proxy=network_proxy, sandbox=sandbox, publication_args=publication_args,
                                   thread=thread, restarting=bool(restart), report_args=report_args)
            except RpcError as exc:
                if model == default_model or not exc.model_rejected:
                    raise
                fallback_from = model
                result = run_codex(directory, args.run_id, work, instruction, default_model, log_path, lease,
                                   network_proxy=network_proxy, sandbox=sandbox, publication_args=publication_args,
                                   thread=thread, restarting=bool(restart), report_args=report_args)
        except (WorkflowError, OSError, ValueError, KeyError, WebSocketException) as exc:
            reason = str(exc)
            denial = (allowlist_block(log_path, reason, sandbox=sandbox)
                      if network_proxy != "off" and (NETWORK_DENIAL.search(reason) or PROXY_DENIAL.search(reason))
                      else None)
            result = denial or {"status": "blocked", "reason": reason}
            if (thread and not denial and isinstance(exc, RpcError)
                    and exc.method == "thread/resume" and not exc.model_rejected):
                result["session_recovery"] = {"kind": "resume_failed", "thread_id": thread["thread_id"]}
        finally:
            with lock(directory / "join.lock"):
                (directory / "live.json").unlink(missing_ok=True)

        if fallback_from is not None:
            result["model_fallback"] = {"requested": fallback_from, "used": default_model}
        result["managed_network_proxy"] = network_proxy
        result_path = run_dir / "result.json"
        if urls := verified_reference_urls(result):
            result["references_writeback"] = {
                "status": "pending", "urls": urls,
                "retry_command": kanban_cli("references", args.card, args.run_id, "--board", args.board),
            }
            # Terminal descendants can publish to GitHub. Hermes leaves
            # the card write to the active worker's native review handoff.
            if not os.environ.get("HERMES_DELEGATED_CHILD_CONTEXT"):
                save(result_path, result)
                result = writeback_references(args, result, initial=True)
        save(result_path, result)
        emit(result)


def cmd_session(args):
    directory = card_dir(args)
    result_path = files_for_run(directory, args.run_id) / "result.json"
    deadline = time.monotonic() + 15
    session = operator_session_command(args)
    while True:
        live = load(directory / "live.json", {})
        thread = load(directory / "thread.json", {})
        if live.get("run_id") == args.run_id and live.get("accepting") and Path(live["socket"]).is_socket():
            emit({"status": "active", "operator_command": session, "thread_id": live["thread_id"]})
            return
        if result_path.exists():
            command = session if thread and thread.get("started", True) else None
            emit({"status": "finished", "operator_command": command})
            return
        if time.monotonic() >= deadline:
            emit({"status": "starting"})
            return
        time.sleep(0.25)


def attach_live(directory):
    with (directory / "operator.lock").open("a") as lease:
        with lock(directory / "join.lock"):
            live = load(directory / "live.json", {})
            if not live.get("accepting") or not Path(live["socket"]).is_socket():
                return
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise WorkflowError("An operator is already attached to this card") from exc
            save(directory / "live.json", {**live, "operator_attached": True})
        # Replace this process so the operator lease follows the terminal client.
        os.set_inheritable(lease.fileno(), True)
        env = codex_env()
        os.execvpe("codex", ["codex", "--remote", f"unix://{live['socket']}", "resume", live["thread_id"]], env)


def resume_saved(directory, lease):
    thread = load(directory / "thread.json")
    if not thread or not thread.get("started", True):
        raise WorkflowError("This card has no saved Codex thread")
    workspace = Path(thread["cwd"])
    options = ["--no-daemon"]
    sandbox = worker_sandbox_policy()
    inspect_only = not workspace.is_dir()
    if inspect_only:
        print(f"Original workspace cleaned up: {workspace}. Opening the saved conversation read-only.", file=sys.stderr)
        workspace = directory / "inspection"
        workspace.mkdir(exist_ok=True, mode=0o700)
        if not sandbox:
            options.extend(["--sandbox", "read-only", "--ask-for-approval", "never"])
    if sandbox:
        _, overrides = launch_configuration(sandbox, hermes_home(), workspace, inspect_only=inspect_only,
                                            previous_profile=thread.get("sandbox_profile"))
        for override in overrides:
            options.extend(("-c", override))
    os.set_inheritable(lease.fileno(), True)
    os.execvpe("codex", ["codex", "resume", *options, "-C", str(workspace), thread["thread_id"]],
               codex_env(workspace, managed=bool(sandbox)))


def cmd_connect(args):
    directory = card_dir(args)
    deadline = time.monotonic() + 15
    while True:
        # A free run lock lets us resume exclusively, even if a dead worker left live.json.
        with lock(directory / "run.lock", blocking=False) as lease:
            if lease is not None:
                resume_saved(directory, lease)
                return
        attach_live(directory)
        if time.monotonic() >= deadline:
            raise WorkflowError("The card's Codex session is busy. Retry when the worker has finished starting or stopping, or the other operator has exited")
        time.sleep(0.25)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    proxy = subcommands.add_parser("network-proxy", help="set the next Codex launch's proxy policy")
    proxy.add_argument("card")
    proxy.add_argument("mode", choices=("on", "off", "inherit"))
    proxy.add_argument("--board", default=os.environ.get("HERMES_KANBAN_BOARD") or "default")
    proxy.set_defaults(handler=cmd_network_proxy)
    for name, handler in (("run", cmd_run), ("session", cmd_session), ("connect", cmd_connect)):
        sub = subcommands.add_parser(name)
        sub.add_argument("card")
        if name in ("run", "session"):
            sub.add_argument("run_id", type=int)
        if name == "run":
            sub.add_argument("--instruction-file", type=Path, help="UTF-8 Markdown file with the task instructions")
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
    sys.exit(main())
