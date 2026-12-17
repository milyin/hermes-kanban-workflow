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
import sqlite3
import subprocess
import sys
import time

from websockets.exceptions import WebSocketException

from codex_session import (LINK_REPORT_SCHEMA, PUBLICATION_INSTRUCTIONS, Cancelled, RpcError, WorkflowError,
                           app_server, read_report)
from components import (check_component_stack, check_components, intake_components,
                        prepare_components, save_verified_components)
from evidence_only import applies, approved_base, check_draft, load_request
from host_admission import HostResourcePressure, admit_startup
from kanban import (CODEX_MODEL_FILE, SESSION_RESTART, SOURCE, card_dir, cli as kanban_cli,
                    collect_verified_prs, component_specs, defer_worker_start, emit, hermes_home, load, lock,
                    pending_session_restart, project_manifest, read_card,
                    read_card_data, read_intake, read_running_card, reported_pr_links, save, saved_thread,
                    validate_intake, verified_reference_urls, verified_stack_base, workprompt_repository,
                    writeback_references)
from model_choices import catalog_result, fingerprint, model_entry, stdio_rpc
from repository import git_evidence, github_repo, prepare_workspace, verify_pr_checkout
from profile_github import codex_environment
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


def codex_env(workspace=None, *, managed=False, named_worker=False):
    env = {**os.environ, "CODEX_HOME": str(hermes_home() / "codex"), "GIT_TERMINAL_PROMPT": "0"}
    env.pop("COPILOT_GITHUB_TOKEN", None)
    if managed or workprompt_repository() is not None:
        for key in ("GH_TOKEN", "GH_REPO", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
                    "HERMES_GITHUB_APP_CONFIG", "HERMES_GITHUB_APP_KEY"):
            env.pop(key, None)
    if workspace is not None:
        # A Hermes scratch directory can sit inside the configuration repository.
        env["GIT_CEILING_DIRECTORIES"] = str(workspace.parent)
    if named_worker:
        env = {key: value for key, value in env.items()
               if not key.startswith("HERMES_KANBAN_") and key != "HERMES_DELEGATED_CHILD_CONTEXT"}
    return env


def codex_catalog_context(home, environment):
    env = {**environment, "CODEX_HOME": str(home / "codex")}
    for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
                "COPILOT_GITHUB_TOKEN", "HERMES_GITHUB_APP_CONFIG", "HERMES_GITHUB_APP_KEY"):
        env.pop(key, None)
    root = home / "codex"
    config = [fingerprint(root / name) for name in ("config.toml", "auth.json")]
    # The key is hashed by the cache before writing. Never read or persist auth file contents here.
    provider_env = sorted((key, value) for key, value in env.items()
                          if key.startswith(("OPENAI_", "AZURE_")) or
                          key.endswith(("_API_KEY", "_TOKEN", "_BASE_URL")))
    return [str(root), config, provider_env], env


def codex_catalog(binary, env, cwd):
    models = []
    with stdio_rpc([binary, "app-server", "--listen", "stdio://"], env, cwd) as rpc:
        rpc("initialize", {"clientInfo": {"name": "hermes_workflow", "version": "1"}})
        rpc("initialized", {}, notify=True)
        cursor = None
        for _ in range(20):
            page = rpc("model/list", {"limit": 100, "cursor": cursor})
            for entry in page["data"]:
                supported = entry.get("supportedReasoningEfforts")
                models.append(model_entry(entry["model"], efforts=None if supported is None else
                                          [level.get("reasoningEffort") or level["effort"] for level in supported],
                                          default=entry.get("defaultReasoningEffort"), recommended=entry.get("isDefault")))
            cursor = page.get("nextCursor")
            if not cursor:
                return catalog_result(models, partial=not models or any("efforts" not in entry for entry in models))
    raise ValueError("Codex model catalog exceeded the page limit")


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
    launcher = hermes_home().parent / "session.sh"
    if not launcher.is_symlink() and launcher.is_file() and os.access(launcher, os.X_OK):
        try:
            with launcher.open("rb") as script:
                managed = script.read(256).splitlines()[3:4] == [b"# Hermes Kanban session launcher."]
        except OSError:
            managed = False
        if managed:
            return shlex.join(["./session.sh", args.card, "--board", args.board])
    return codex_cli("connect", args.card, "--board", args.board)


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
    if args.mode != "inherit" and worker_sandbox_policy() is not None:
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
        instruction = [
            "Work inside this card's scratch directory. Reuse any existing checkouts and edits. "
            "Clone only the repositories the task needs inside this directory, and read their AGENTS.md files."
        ]
        if entries := work.get("project_repositories"):
            instruction.append("Project repositories and PR bases:\n" + "\n".join(
                f"- {entry['url']}: {entry['base_branch']}"
                + (f" (final base {entry['final_branch']})" if entry['final_branch'] != entry['base_branch'] else "")
                + (f". Clone from {entry['source_url']}." if entry['source_url'] != entry['url'] else "")
                + (f" Use checkout path {entry['path']}." if entry.get("path") else "")
                for entry in entries
            ))
            instruction.append("For stacked PRs use head branch kanban/" + work["card"] + ".")
        if work["reported_prs"]:
            instruction.append("Previous PRs for this card are "
                               + ", ".join(item["pr_url"] for item in work["reported_prs"]) + ".")
        instruction.append("Use HTTPS GitHub remotes and gh directly to publish the PRs called for by the task. "
                           "Open new PRs as drafts and confirm each draft has the tested commit. "
                           "Put test commands and results under '## Verification' in every open draft description. "
                           "Return the same text without the heading in the verification field. "
                           "If publishing fails, report blocked with the failing command and exact error. In pull_requests, report "
                           "the full URLs of the PRs for this card, including still-relevant siblings from earlier work. "
                           "Use an empty list for non-PR work and list the deliverable files to preserve before scratch cleanup.")
        return "\n".join(instruction)

    instruction = ""
    if "components" in work:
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
        if has_pr:
            instruction += ("Include the specified base commit in each tested PR head and preserve existing published "
                            "commits when integrating a new base. Push the tested commits, leave each checkout clean, "
                            "and use gh to open or update the draft PRs. If a PR's specified base changed, update the existing draft. "
                            "Confirm the drafts have the tested commits. Put test commands and results under '## Verification' "
                            "in each open draft description and return the same text without the heading in the verification field. "
                            "Report the PR URLs. "
                            "If publishing fails, report blocked with the failing command and exact error.\n")
        instruction += ("Set top-level pr_url and verification_checkout to null. For each PR component, add a "
                        "pull_requests entry with component name, known PR URL or null, and verification_checkout "
                        "relative to that component's prepared path, or null when you used its prepared checkout.\n\n")
    elif work.get("repository"):
        instruction += "Leave the task's Git checkout clean and publish any task commits for a PR.\n\n"
    else:
        instruction += "This card uses a standalone scratch directory. Verify the requested deliverable directly.\n\n"
    if "components" not in work:
        instruction += "Set pull_requests to an empty list for this card.\n"
    if work.get("target"):
        pr = work.get("verified_pr") or work["initial_pr"]
        target = f"GitHub target {work['target']}, base branch {work['base_branch']}."
        if pr:
            target += f" Update the existing draft PR {pr}, using its head branch {work['push_branch']}."
        else:
            target += f" Open a draft PR using head branch {work['push_branch']}."
        if work["push_repository"]:
            target += f" The existing PR head repository is {work['push_repository']}."
        instruction += target + (
            " Put test commands and results under '## Verification' in the draft description and return the same "
            "text without the heading in the verification field. Return the PR URL. "
            "If you verified and published from a nested Git checkout, set "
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


def codex_progress(event, progress, thread_id, turn_id):
    if not isinstance(event, dict):
        return
    params = event.get("params") or {}
    if params.get("threadId") != thread_id or params.get("turnId") != turn_id:
        return
    item = params.get("item") or {}
    item_id, kind = item.get("id"), item.get("type")
    method = event.get("method")
    command = [item.get("cwd"), item.get("command")] if item.get("command") else None
    if method == "item/started" and kind == "commandExecution" and command:
        progress.start_command(item_id, command)
    elif method == "item/completed":
        if kind == "agentMessage":
            text = " ".join((item.get("text") or "").split())
            progress.complete(item_id, "assistant_message", text)
        elif kind == "commandExecution":
            progress.complete(item_id, "command_completed" if item.get("status") == "completed" else None, command)
        elif kind == "fileChange" and item.get("status") == "completed":
            progress.complete(item_id, "file_change", item.get("changes"))
        elif kind in ("mcpToolCall", "dynamicToolCall") and item.get("status") == "completed":
            progress.complete(item_id, "tool_completed", [item.get("server"), item.get("tool"), item.get("arguments")])
        else:
            progress.complete(item_id)


def wait_for_handoff(client, initial, directory, live, *, budget=None, progress=None):
    operator_attached = False
    if progress is not None and isinstance(items := getattr(client, "turn_start_items", None), list):
        for event in items:
            codex_progress(event, progress, live["thread_id"], initial)

    while True:
        try:
            event = client.receive(budget.remaining(0.25) if budget else 0.25)
        except TimeoutError:
            event = None
        if budget:
            budget.remaining()
        if progress is not None:
            codex_progress(event, progress, live["thread_id"], initial)
            progress.sample()
        if initial not in client.completed or client.active:
            continue
        with lock(directory / "join.lock"):
            with lock(directory / "operator.lock", blocking=False) as disconnected:
                if disconnected and client.settled(timeout=budget.remaining(45) if budget else 45):
                    if budget:
                        budget.remaining()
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


def finish(directory, work, thread_id, initial, report, operator_attached, conversation, *, component_card=None,
           report_args=None):
    workspace = Path(work["cwd"])
    if not operator_attached and (initial["status"] != "completed" or not report):
        raise WorkflowError("Codex did not return a valid handoff. Inspect the saved session")
    if report and report["status"] != "ready":
        raise WorkflowError(report["summary"])
    evidence = {"workspace": work["cwd"], "codex_thread_id": thread_id}
    artifacts = safe_artifacts(workspace, report["artifacts"]) if report else []
    if report_args is not None:
        try:
            if report and report.get("pull_requests") and not report["verification"].strip():
                raise WorkflowError("Codex did not report verification for the published PRs")
            pulls = reported_pr_links(report_args, work, (report or {}).get("pull_requests", []),
                                      (report or {}).get("verification", ""))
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
        try:
            for component in work["components"]:
                if component["mode"] == "pr" and not component.get("merged_pr"):
                    if not declarations.get(component["name"], {}).get("pr_url"):
                        raise WorkflowError(f"Codex did not report a published PR URL for {component['name']}")
                    if not report["verification"].strip():
                        raise WorkflowError(f"Codex did not report verification for {component['name']}")
                if component_card:
                    check_component_stack(component, lambda *pos, **kw: verified_stack_base(component_card, *pos, **kw))
            components = check_components(work, declarations, (report or {}).get("verification", ""))
            evidence.update(title=work.get("title"), components=components)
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
    if work["repository"]:
        evidence.update(git_evidence(workspace))
    if work["target"]:
        proposed = report.get("pr_url") if report and not operator_attached else None
        declared = (report or {}).get("verification_checkout") or (
            work.get("verification_checkout") if operator_attached else None
        )
        try:
            verify_pr_checkout(work, evidence, proposed, declared, verification=(report or {}).get("verification", ""))
        except (WorkflowError, OSError, ValueError, RuntimeError) as exc:
            return {"status": "blocked", "reason": str(exc), "metadata": evidence, "artifacts": artifacts}
        relative = Path(evidence["verification_checkout"]).relative_to(workspace.resolve())
        work = {**work, "verified_pr": evidence["pr_url"],
                "verification_checkout": str(relative) if relative.parts else None}
        save(directory / "work.json", work)
    elif work["repository"]:
        if evidence["local_changes"]:
            raise WorkflowError("Uncommitted files remain in the card workspace: " + ", ".join(evidence["local_changes"][:12]))
        if evidence["unpushed_commits"] != 0:
            raise WorkflowError("The Git checkout contains unpushed commits or their remote state is unknown")

    return {
        "status": "needs_assessment" if operator_attached and not work["target"] else "ready",
        "summary": None if operator_attached else report["summary"],
        "verification": None if operator_attached else report["verification"],
        "metadata": evidence,
        "artifacts": artifacts,
        "conversation": conversation if operator_attached else None,
    }


def cancel_run(_number, _frame):
    raise Cancelled("The Kanban run was stopped. Resume the saved Codex thread to continue")


def allowlist_block(log_path, error="", *, sandbox=None):
    if sandbox is not None and sandbox["network"]["direct"]:
        return None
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
        enable = "set network.enabled to true, then " if network_disabled else ""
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


def saved_app_work(thread, work):
    # Older saved work used allowed_pr_repositories to indicate that App authentication was required.
    return bool((thread or {}).get("github_app_required") or "allowed_pr_repositories" in work
                or work.get("use_github_app") is True or (work.get("host_publication") is True
                and any(item.get("mode") == "pr" for item in work.get("components", []))))


def run_codex(directory, run_id, work, instruction, model, log_path, lease, *, network_proxy="inherit", sandbox=None,
              component_card=None, thread=None, restarting=False, evidence_paths=(), report_args=None):
    from github_app import configured

    cwd = Path(work["cwd"])
    home = hermes_home()
    if thread and Path(thread["cwd"]).resolve() != cwd:
        raise WorkflowError("The saved Codex thread belongs to a different workspace")
    options = {"network_proxy": network_proxy}
    profile = None
    if sandbox:
        if network_proxy != "inherit":
            raise WorkflowError("Clear the pending card proxy override and use the project sandbox settings")
        profile, options["config_overrides"] = launch_configuration(sandbox, home, cwd, evidence_paths=evidence_paths)
    pr_work = any(item["mode"] == "pr" and not item.get("merged_pr") for item in work.get("components", []))
    require_app = (saved_app_work(thread, work) or bool(component_card and pr_work)
                   or bool((report_args is not None or work.get("target") or pr_work) and configured(home)))
    environment = codex_env(cwd, managed=bool(sandbox) or require_app)
    worker = os.environ.get("HERMES_PROFILE") or os.environ.get("HERMES_PROFILE_NAME") or "default"
    with codex_environment(environment, home, require_app=require_app) as env, admit_startup() as launched, app_server(
        cwd, env, log_path, lease_fd=lease.fileno(), **options,
    ) as (client, endpoint):
        if thread:
            thread_id = client.resume_thread(thread["thread_id"], cwd, model, permissions=profile,
                                             developer_instructions=PUBLICATION_INSTRUCTIONS)
        else:
            thread_id = client.open_thread(cwd, model, permissions=profile,
                                           developer_instructions=PUBLICATION_INSTRUCTIONS)
        if profile and client.permission_profile != profile:
            raise WorkflowError("Codex did not report the configured sandbox profile for this thread")
        if evidence_paths:
            tools = client.request("mcpServerStatus/list", {"threadId": thread_id, "limit": 100, "detail": "toolsAndAuthOnly"})
            if tools.get("nextCursor") or any(server.get("tools") for server in tools["data"]):
                raise WorkflowError("The evidence-only session exposed external MCP tools")
        current = {"thread_id": thread_id, "cwd": str(cwd)}
        if require_app:
            current["github_app_required"] = True
        if profile:
            current["sandbox_profile"] = profile
        if not thread and not restarting:
            save(directory / "thread.json", {**current, "started": False})
        if report_args is not None:
            client.output_schema = LINK_REPORT_SCHEMA
        initial = client.start_turn(cwd, model, instruction, signing_profile=worker)
        save(directory / "thread.json", {**current, "started": True, "run_id": run_id,
                                         "workspace_context": codex_workspace_context(work)})
        if restarting:
            (directory / SESSION_RESTART).unlink(missing_ok=True)
        live = {"run_id": run_id, "thread_id": thread_id, "socket": str(endpoint),
                "accepting": True, "managed_network_proxy": network_proxy}
        save(directory / "live.json", live)
        launched()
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
    if (not operator_attached and not evidence_paths and initial_turn["status"] == "completed"
            and report and report["status"] == "blocked"):
        if denial := allowlist_block(log_path, report["summary"], sandbox=sandbox):
            return denial
    # A recovered command denial is not a blocker for a verified completed turn.
    return finish(
        directory, work, thread_id, initial_turn, report, operator_attached, transcript,
        component_card=component_card, report_args=report_args,
    )


def run_evidence(args, run_dir, request, card, instruction, model, log_path, lease, sandbox):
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
    workspace = card_scratch_workspace(args, card) / ".hermes-evidence" / str(args.run_id)
    if workspace.resolve() != workspace:
        raise WorkflowError("The evidence directory must remain inside this scratch card")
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
                           sandbox=sandbox or DEFAULT_POLICY, evidence_paths=[item["cwd"] for item in work["components"]])
    finally:
        (evidence_directory / "live.json").unlink(missing_ok=True)
    check_draft(request)
    if result["status"] == "ready":
        if not result.get("artifacts") or not (result.get("verification") or "").strip():
            raise WorkflowError("Evidence-only handoff requires test receipts and verification details")
        result["metadata"]["evidence_draft"] = work["evidence_draft"]
    return result


def prepare_reported_workspace(args, workspace, manifest, previous):
    from github_app import read_project_config

    work = {"cwd": str(workspace), "repository": None}
    if manifest is not None:
        work["project_repositories"] = manifest["repositories"]
        bases = {}
        for entry in manifest["repositories"]:
            if entry.get("base_branch"):
                bases[github_repo(entry["url"])] = list(dict.fromkeys(
                    branch for branch in (entry["base_branch"], entry.get("final_branch")) if branch
                ))
        work["project_pr_bases"] = bases

    if read_project_config(hermes_home()) is not None:
        work["use_github_app"] = True

    previous = previous or {}
    reports = previous.get("reported_prs")
    if reports is None:
        reports = [
            {"pr_url": item["verified_pr"],
             **({"head_sha": item["verified_head_sha"], "base_branch": item["base_branch"]}
                if item.get("verified_head_sha") and item.get("base_branch") else {}),
             **{key: item[key] for key in ("stack_parent", "stack_base", "stack_retargeted") if key in item}}
            for item in previous.get("components", [previous]) if item.get("verified_pr")
        ]
    return {**work, "card": args.card, "run_id": args.run_id, "reported_prs": reports}


def card_scratch_workspace(args, card, *, allow_missing=False):
    if card["workspace_kind"] != "scratch":
        raise WorkflowError("This workflow uses Hermes scratch directories. Create a scratch card.")
    home = hermes_home()
    configured = os.environ.get("HERMES_KANBAN_WORKSPACES_ROOT")
    if configured:
        root = Path(configured).expanduser()
    elif args.board == "default":
        root = home / "kanban" / "workspaces"
    else:
        root = home / "kanban" / "boards" / args.board / "workspaces"
    expected = root.resolve() / args.card
    recorded = card.get("workspace_path")
    if not recorded and not allow_missing:
        raise WorkflowError("The dispatcher has not prepared the card workspace")
    workspace = Path(recorded).expanduser() if recorded else expected
    if (not workspace.is_absolute() or expected.is_symlink() or workspace.resolve() != expected
            or (not expected.is_dir() and (not allow_missing or expected.exists()))):
        raise WorkflowError("The card workspace must be its Hermes-managed scratch directory")
    return expected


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
                result = run_evidence(args, run_dir, request, card, supplied["instruction"], model, log_path, lease, sandbox)
                save(run_dir / "result.json", result)
                emit(result)
                return
            workspace = card_scratch_workspace(args, card)
            previous = load(directory / "work.json")
            thread = saved_thread(directory)
            manifest = project_manifest(args)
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
            specs = component_specs(intake, manifest) if not direct else None
            if not direct and restart and intake != {**saved_plan, "instruction": intake["instruction"]}:
                raise WorkflowError("Session recovery requires the saved intake plan")
            save(intake_path, intake)
            if direct:
                work = prepare_reported_workspace(args, workspace, manifest, previous)
            elif specs is None:
                if previous and "components" in previous:
                    raise WorkflowError("The saved session uses a component plan")
                work = prepare_workspace(workspace, args.card, intake, previous)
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
            component_card = args if manifest and "components" in work else None
            report_args = args if direct else None
            try:
                result = run_codex(directory, args.run_id, work, instruction, model, log_path, lease,
                                   network_proxy=network_proxy, sandbox=sandbox, component_card=component_card,
                                   thread=thread, restarting=bool(restart), report_args=report_args)
            except RpcError as exc:
                if model == default_model or not exc.model_rejected:
                    raise
                fallback_from = model
                result = run_codex(directory, args.run_id, work, instruction, default_model, log_path, lease,
                                   network_proxy=network_proxy, sandbox=sandbox, component_card=component_card,
                                   thread=thread, restarting=bool(restart), report_args=report_args)
        except HostResourcePressure as error:
            if network_proxy != "inherit":
                save(directory / NEXT_NETWORK_PROXY, network_proxy)
            result = error.result
            if not os.environ.get("HERMES_DELEGATED_CHILD_CONTEXT"):
                defer_worker_start(args, card["assignee"], "ready", result)
        except (WorkflowError, OSError, ValueError, KeyError, WebSocketException) as exc:
            reason = str(exc)
            denial = (allowlist_block(log_path, reason, sandbox=sandbox)
                      if NETWORK_DENIAL.search(reason) or PROXY_DENIAL.search(reason) else None)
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


def attach_live(directory, *, named_worker=False):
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
        if named_worker:
            permissions = live.get("codex_permissions", "set by the running worker (see the Codex session)")
            print(f"Live Codex permissions: {permissions}. Saved settings apply on the next launch.",
                  file=sys.stderr, flush=True)
        env = codex_env()
        os.execvpe("codex", ["codex", "--remote", f"unix://{live['socket']}", "resume", live["thread_id"]], env)


def resume_saved(directory, lease):
    thread = load(directory / "thread.json")
    if not thread or not thread.get("started", True):
        raise WorkflowError("This card has no saved Codex thread")
    home = hermes_home()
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
        _, overrides = launch_configuration(sandbox, home, workspace, inspect_only=inspect_only,
                                            previous_profile=thread.get("sandbox_profile"))
        for override in overrides:
            options.extend(("-c", override))
    work = load(directory / "work.json", {})
    require_app = saved_app_work(thread, work)
    environment = codex_env(workspace, managed=bool(sandbox) or require_app)
    with codex_environment(environment, home, require_app=require_app) as env:
        # Keep the credentials and card lock valid until the interactive client exits.
        command = ["codex", "resume", *options, "-C", str(workspace), thread["thread_id"]]
        with admit_startup() as launched, subprocess.Popen(command, env=env, pass_fds=(lease.fileno(),)) as process:
            launched()
            code = process.wait()
    return code if code >= 0 else 128 - code


def cmd_connect(args):
    directory = card_dir(args)
    deadline = time.monotonic() + 15
    while True:
        # A free run lock lets us resume exclusively, even if a dead worker left live.json.
        with lock(directory / "run.lock", blocking=False) as lease:
            if lease is not None:
                return resume_saved(directory, lease)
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
    for name, handler in (("session", cmd_session), ("connect", cmd_connect)):
        sub = subcommands.add_parser(name)
        sub.add_argument("card")
        if name == "session":
            sub.add_argument("run_id", type=int)
        sub.add_argument("--board", default=os.environ.get("HERMES_KANBAN_BOARD") or "default")
        sub.set_defaults(handler=handler)
    args = parser.parse_args()
    try:
        return args.handler(args) or 0
    except HostResourcePressure as error:
        emit(error.result)
        return os.EX_TEMPFAIL
    except (WorkflowError, ValueError, OSError, KeyError, sqlite3.Error, WebSocketException) as exc:
        emit({"status": "blocked", "reason": str(exc)})
        return 1


if __name__ == "__main__":
    sys.exit(main())
