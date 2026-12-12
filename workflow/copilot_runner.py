"""Run GitHub Copilot CLI with an isolated home and native shell sandbox."""

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from codex_session import WorkflowError, signal_group
from profile_github import INSTALLATION_TOKENS
from worker_contract import (WORKER_TIMEOUT, correct_result, reject_non_json_constant, remaining_worker_time,
                             result_schema, unique_fields)
from worker_sandbox import validate_policy


MIN_VERSION = (1, 0, 124)
LOGIN_TOKEN = "COPILOT_GITHUB_TOKEN"
MANAGED_SETTINGS = Path("/etc/github-copilot/managed-settings.json")
SANDBOX_ERROR = re.compile(
    r"sandbox[^\n]*(?:unavailable|unsupported|not supported|not enabled|failed to (?:start|initialize))",
    re.IGNORECASE,
)


def require_managed_sandbox():
    # The CLI consumes this root-controlled policy at startup. The workspace probe
    # and user settings alone cannot make Copilot refuse a failed sandbox.
    diagnostic = (
        f"Managed Copilot isolation requires an administrator policy at {MANAGED_SETTINGS} with "
        "sandbox.enabled and sandbox.failIfUnavailable set to true and sandbox.allowBypass set to false"
    )
    try:
        for path in reversed((MANAGED_SETTINGS, *MANAGED_SETTINGS.parents)):
            entry = path.lstat()
            regular = stat.S_ISREG if path == MANAGED_SETTINGS else stat.S_ISDIR
            if entry.st_uid != 0 or entry.st_mode & 0o022 or not regular(entry.st_mode):
                raise ValueError(f"Expected a root-owned policy path protected from group and other writes at {path}")
        settings = json.loads(MANAGED_SETTINGS.read_text(encoding="utf-8"), object_pairs_hook=unique_fields,
                              parse_constant=reject_non_json_constant)
    except (OSError, ValueError, WorkflowError) as error:
        raise WorkflowError(f"{diagnostic} ({error})") from error
    sandbox = settings.get("sandbox") if isinstance(settings, dict) else None
    if (not isinstance(sandbox, dict) or "overridable" in sandbox or sandbox.get("enabled") is not True
            or sandbox.get("failIfUnavailable") is not True or sandbox.get("allowBypass") is not False):
        raise WorkflowError(diagnostic)


def check_cli(env, token, *, managed=True):
    path = env.get("PATH", os.defpath)
    binary = shutil.which("copilot", path=path)
    if not binary:
        raise WorkflowError("Install GitHub Copilot CLI on the Hermes host and make copilot available on PATH")
    if not token.strip():
        raise WorkflowError(f"Configure {LOGIN_TOKEN} for the Hermes gateway with a Copilot-authorized token")
    try:
        if managed:
            bubblewrap = shutil.which("bwrap", path=path)
            if sys.platform != "linux" or not bubblewrap:
                raise WorkflowError("Managed Copilot isolation requires Linux with bubblewrap (bwrap) on PATH")
            probe = subprocess.run([bubblewrap, "--unshare-all", "--ro-bind", "/", "/", "--", "/bin/true"],
                                   env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
            if probe.returncode:
                raise WorkflowError(f"Managed Copilot isolation is unavailable: {probe.stderr.strip() or 'bwrap failed'}")
        version = subprocess.run([binary, "--no-auto-update", "--version"], env=env, stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired as error:
        raise WorkflowError("Timed out checking GitHub Copilot CLI or its sandbox prerequisites") from error
    match = re.search(r"GitHub Copilot CLI (\d+)\.(\d+)\.(\d+)", version.stdout)
    if version.returncode or not match or tuple(map(int, match.groups())) < MIN_VERSION:
        detail = f" (found {match[0]})" if match else f" (copilot --version exited {version.returncode})"
        raise WorkflowError(f"Managed Copilot isolation requires GitHub Copilot CLI 1.0.124 or later{detail}")
    return binary


def sandbox_settings(policy, workspace, cwd, private_paths, env):
    policy = validate_policy(policy)
    network = policy["network"]
    domain_rules = {} if network["direct"] else network["domains"]
    access = "readwritePaths" if policy["filesystem"] == "workspace" else "readonlyPaths"
    paths = {access: [str(workspace)], "deniedPaths": [str(path) for path in private_paths if path.exists()]}
    readonly = paths.setdefault("readonlyPaths", [])
    readonly.append(str(cwd))
    if env.get("GH_CONFIG_DIR"):
        readonly.extend((env["GH_CONFIG_DIR"], sys.executable))
    return {
        "disableAllHooks": True,
        "sandbox": {
            "enabled": True,
            "allowBypass": False,
            "allowDevToolAccess": False,
            "addCurrentWorkingDirectory": False,
            "auth": {"git": False, "gh": False},
            "sandboxExtensions": True,
            "sandboxLspServers": True,
            "sandboxMcpServers": True,
            "userPolicy": {
                "filesystem": paths,
                "network": {
                    "allowOutbound": network["enabled"],
                    "allowLocalNetwork": False,
                    "allowedHosts": [domain for domain, action in domain_rules.items() if action == "allow"],
                    "blockedHosts": [domain for domain, action in domain_rules.items() if action == "deny"],
                },
            },
        },
    }


def isolated_environment(environment, *, github):
    keys = {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
            "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_CEILING_DIRECTORIES"}
    if github:
        keys.update({"GH_CONFIG_DIR", "GH_HOST", "GH_TOKEN", INSTALLATION_TOKENS,
                     "GIT_EXEC_PATH", "HERMES_GIT_EXEC_PATH", "GIT_CONFIG_COUNT"})
    return {key: value for key, value in environment.items() if key in keys or
            github and key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}


def require_host_mode():
    try:
        settings = json.loads(MANAGED_SETTINGS.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError) as error:
        raise WorkflowError(f"Cannot read the Copilot device policy at {MANAGED_SETTINGS}: {error}") from error
    sandbox = settings.get("sandbox") if isinstance(settings, dict) else None
    if isinstance(sandbox, dict) and sandbox.get("enabled") is True:
        raise WorkflowError(f"Copilot device policy at {MANAGED_SETTINGS} requires sandboxing")


def final_copilot_message(raw):
    message = None
    try:
        for line in raw.splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event["type"] == "assistant.message" and not event["data"].get("toolRequests"):
                message = event["data"].get("content")
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise WorkflowError("GitHub Copilot CLI returned invalid JSON events") from error
    if not isinstance(message, str) or not message.strip():
        raise WorkflowError("GitHub Copilot CLI returned no final assistant message")
    return message


def run_copilot(workspace, instruction, model, run_dir, lease, *, policy, private_paths, environment, token, role, effort=None):
    managed = policy is not None
    if not managed:
        require_host_mode()
    with tempfile.TemporaryDirectory(prefix="copilot-", dir=run_dir) as directory:
        private = Path(directory)
        # Trust only the empty launch directory. Repository config inside the card workspace
        # must not supply hooks, MCP servers, or tool permissions to the CLI.
        cwd = private / "launch"
        cwd.mkdir(mode=0o700)
        config = private / "copilot"
        config.mkdir(mode=0o700)
        env = isolated_environment(environment, github=True) if managed else dict(environment)
        env["COPILOT_HOME"] = str(config)
        if managed:
            env.update(HOME=str(private), COPILOT_CACHE_HOME=str(private / "cache"),
                       GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GH_PROMPT_DISABLED="1")
            # Keep Git discovery in both the neutral launch directory and the card workspace.
            env["GIT_CEILING_DIRECTORIES"] = os.pathsep.join(map(str, (private, workspace.parent)))
        probe_env = {key: env[key] for key in ("PATH", "HOME", "COPILOT_HOME", "COPILOT_CACHE_HOME") if key in env}
        binary = check_cli(probe_env, token, managed=managed)
        if managed:
            require_managed_sandbox()
            settings = sandbox_settings(policy, workspace, cwd, private_paths, env)
        else:
            settings = {"disableAllHooks": True, "sandbox": {"enabled": False}}
        (config / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        env[LOGIN_TOKEN] = token
        prompt = (
            f"{instruction}\n\nUse the shell tool with {shlex.quote(str(workspace))} as your working directory "
            "for all card work. Read repository instructions there. End with exactly one JSON object "
            f"matching this schema, with no Markdown fences or surrounding prose:\n{json.dumps(result_schema(role))}"
        )
        command = [binary, "--model", model, "--silent", "--stream=off",
                   "--no-ask-user", "--no-auto-update", "--no-bash-env", "--no-color", "--no-custom-instructions",
                   "--disable-builtin-mcps", "--disable-mcp-server=computer-use", "--sync-session=off",
                   "--trust-folder", "--available-tools=bash", f"--secret-env-vars={LOGIN_TOKEN}"]
        if managed:
            command.extend(("--sandbox", "--disallow-temp-dir"))
        else:
            command.append("--output-format=json")
        if effort is not None:
            command.extend(("--reasoning-effort", effort))
        log = run_dir / "copilot.log"
        session_id = uuid4()
        deadline = time.monotonic() + WORKER_TIMEOUT

        def turn(message, *, correction=False):
            remaining_worker_time(deadline)
            options = ([f"--resume={session_id}", "--deny-tool=shell"] if correction
                       else [f"--session-id={session_id}", "--allow-tool=shell"])
            if not managed and not correction:
                options.extend(("--allow-all-paths", "--allow-all-urls"))
            turn_env = env if not correction else {
                **isolated_environment(env, github=False),
                **{key: env[key] for key in ("HOME", "COPILOT_HOME", "COPILOT_CACHE_HOME", LOGIN_TOKEN) if key in env},
            }
            with log.open("ab+" if correction else "wb+") as errors:
                errors.seek(0, os.SEEK_END)
                offset = errors.tell()
                with subprocess.Popen(
                    [*command, *options, "--prompt", message], cwd=cwd, env=turn_env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=errors, start_new_session=True, pass_fds=(lease.fileno(),),
                ) as process:
                    try:
                        raw, _ = process.communicate(timeout=remaining_worker_time(deadline))
                    except subprocess.TimeoutExpired as error:
                        raise WorkflowError(f"GitHub Copilot CLI timed out. See {log}") from error
                    finally:
                        # Close processes before allowing another dispatch to acquire the card lease.
                        signal_group(process.pid, signal.SIGKILL)
                        process.wait()
                errors.seek(offset)
                diagnostics = errors.read(65536).decode("utf-8", errors="replace")
            if SANDBOX_ERROR.search(diagnostics):
                raise WorkflowError(f"GitHub Copilot CLI could not establish managed isolation. See {log}")
            if process.returncode:
                if re.search(r"authenticat|not logged in|sign.in|401", diagnostics, re.IGNORECASE):
                    raise WorkflowError(f"GitHub Copilot CLI authentication failed. Check {LOGIN_TOKEN}. See {log}")
                raise WorkflowError(f"GitHub Copilot CLI exited with status {process.returncode}. See {log}")
            return raw if managed else final_copilot_message(raw.decode("utf-8", errors="replace"))

        return correct_result(turn(prompt), role, lambda prompt: turn(prompt, correction=True))
