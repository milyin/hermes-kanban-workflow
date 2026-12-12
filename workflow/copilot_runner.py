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

from codex_session import WorkflowError, signal_group
from profile_github import INSTALLATION_TOKENS
from worker_contract import unique_fields
from worker_sandbox import validate_policy


MIN_VERSION = (1, 0, 124)
LOGIN_TOKEN = "COPILOT_GITHUB_TOKEN"
MANAGED_SETTINGS = Path("/etc/github-copilot/managed-settings.json")
HOST_SETTINGS = MANAGED_SETTINGS.with_name("hermes-host-settings.json")
SANDBOX_ERROR = re.compile(
    r"sandbox[^\n]*(?:unavailable|unsupported|not supported|not enabled|failed to (?:start|initialize))",
    re.IGNORECASE,
)


def reject_non_json_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def require_managed_sandbox(policy_path=None):
    policy_path = MANAGED_SETTINGS if policy_path is None else policy_path
    # The CLI consumes this root-controlled policy at startup. The workspace probe
    # and user settings alone cannot make Copilot refuse a failed sandbox.
    diagnostic = (
        f"Managed Copilot isolation requires an administrator policy at {policy_path} with "
        "sandbox.enabled and sandbox.failIfUnavailable set to true and sandbox.allowBypass set to false"
    )
    try:
        for path in reversed((policy_path, *policy_path.parents)):
            entry = path.lstat()
            regular = stat.S_ISREG if path == policy_path else stat.S_ISDIR
            if entry.st_uid != 0 or entry.st_mode & 0o022 or not regular(entry.st_mode):
                raise ValueError(f"Expected a root-owned policy path protected from group and other writes at {path}")
        settings = json.loads(policy_path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields,
                              parse_constant=reject_non_json_constant)
    except (OSError, ValueError, WorkflowError) as error:
        raise WorkflowError(f"{diagnostic} ({error})") from error
    sandbox = settings.get("sandbox") if isinstance(settings, dict) else None
    if (not isinstance(sandbox, dict) or "overridable" in sandbox or sandbox.get("enabled") is not True
            or sandbox.get("failIfUnavailable") is not True or sandbox.get("allowBypass") is not False):
        raise WorkflowError(diagnostic)


def check_cli(env, token, *, host_mode=False):
    path = env.get("PATH", os.defpath)
    binary = shutil.which("copilot", path=path)
    if not binary:
        raise WorkflowError("Install GitHub Copilot CLI on the Hermes host and make copilot available on PATH")
    if not token.strip():
        raise WorkflowError(f"Configure {LOGIN_TOKEN} for the Hermes gateway with a Copilot-authorized token")
    bubblewrap = shutil.which("bwrap", path=path)
    if sys.platform != "linux" or (not host_mode and not bubblewrap):
        raise WorkflowError("Managed Copilot isolation requires Linux with bubblewrap (bwrap) on PATH")
    try:
        if not host_mode:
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


def host_copilot_token():
    from kanban import hermes_home

    path = hermes_home() / ".env"
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), encoding="utf-8") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise WorkflowError("Copilot host mode needs a private deployment .env owned by the gateway user")
        entries = [line.partition("=")[2].strip().strip("\"'") for line in file if line.startswith(LOGIN_TOKEN + "=")]
    if len(entries) != 1 or not entries[0] or any(char.isspace() for char in entries[0]):
        raise WorkflowError("Set exactly one Copilot credential in the deployment .env")
    return entries[0]


def host_copilot_command(command, env):
    for path in (HOST_SETTINGS, *HOST_SETTINGS.parents):
        info = path.lstat()
        check_kind = stat.S_ISREG if path == HOST_SETTINGS else stat.S_ISDIR
        if info.st_uid != 0 or info.st_mode & 0o022 or not check_kind(info.st_mode):
            raise WorkflowError("Copilot host policy must be root-owned and protected against modification")
    if json.loads(HOST_SETTINGS.read_text()) != {"sandbox": {"enabled": False}}:
        raise WorkflowError("Unexpected Copilot host policy")
    if os.getuid() == 0:
        raise WorkflowError("Do not run Copilot as root")
    return ["/usr/bin/sudo", "-n", "--preserve-env=" + ",".join(sorted(env)),
            "/usr/bin/unshare", "--mount", "--propagation", "private", "/bin/sh", "-eu", "-c",
            '/usr/bin/mount --bind "$1" "$2"; shift 2; exec /usr/bin/setpriv --reuid "$SUDO_UID" --regid "$SUDO_GID" --init-groups -- "$@"',
            "sh", str(HOST_SETTINGS), str(MANAGED_SETTINGS), *command]


def project_copilot_command(command, env, root, *, host_mode):
    directory = root / ("host" if host_mode else "sandbox")
    policy_path = directory / MANAGED_SETTINGS.name
    for path in (*reversed(policy_path.parents), policy_path, MANAGED_SETTINGS.parent):
        info = path.lstat()
        kind = stat.S_ISREG if path == policy_path else stat.S_ISDIR
        if info.st_uid != 0 or info.st_mode & 0o022 or not kind(info.st_mode):
            raise WorkflowError(f"Copilot policy path must be root-owned and protected: {path}")
    if set(directory.iterdir()) != {policy_path}:
        raise WorkflowError("Expected only the project policy in the Copilot policy directory")
    if host_mode:
        if json.loads(policy_path.read_text()) != {"sandbox": {"enabled": False}}:
            raise WorkflowError("Unexpected project Copilot host policy")
    else:
        require_managed_sandbox(policy_path)
    if os.getuid() == 0:
        raise WorkflowError("Do not run Copilot as root")
    return ["/usr/bin/sudo", "-n", "--preserve-env=" + ",".join(sorted(env)),
            "/usr/bin/unshare", "--mount", "--propagation", "private", "/bin/sh", "-eu", "-c",
            '/usr/bin/mount --bind "$1" "$2"; shift 2; '
            'exec /usr/bin/setpriv --reuid "$SUDO_UID" --regid "$SUDO_GID" --init-groups -- "$@"',
            "sh", str(directory), str(MANAGED_SETTINGS.parent), *command]


def run_copilot(workspace, instruction, model, run_dir, lease, *, policy, private_paths, environment, token, schema, fixture_token=False, host_mode=False, project_policy_root=None):
    if fixture_token and not host_mode:
        raise WorkflowError("Fixture credential access requires explicit Copilot host mode")
    with tempfile.TemporaryDirectory(prefix="copilot-", dir=run_dir) as directory:
        private = Path(directory)
        # Trust only the empty launch directory. Repository config inside the card workspace
        # must not supply hooks, MCP servers, or tool permissions to the CLI.
        cwd = private / "launch"
        cwd.mkdir(mode=0o700)
        env = isolated_environment(environment, github=True)
        env.update(HOME=str(private), COPILOT_HOME=str(private / "copilot"), COPILOT_CACHE_HOME=str(private / "cache"),
                   GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GH_PROMPT_DISABLED="1")
        # Keep Git discovery in both the neutral launch directory and the card workspace.
        env["GIT_CEILING_DIRECTORIES"] = os.pathsep.join(map(str, (private, workspace.parent)))
        probe_env = {key: env[key] for key in ("PATH", "HOME", "COPILOT_HOME", "COPILOT_CACHE_HOME") if key in env}
        config = Path(env["COPILOT_HOME"])
        config.mkdir(mode=0o700)
        if host_mode:
            token = token or host_copilot_token()
        binary = check_cli(probe_env, token, host_mode=True) if host_mode else check_cli(probe_env, token)
        settings = {"disableAllHooks": True} if host_mode else sandbox_settings(policy, workspace, cwd, private_paths, env)
        (config / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        env[LOGIN_TOKEN] = token
        prompt = (
            f"{instruction}\n\nUse the shell tool with {shlex.quote(str(workspace))} as your working directory "
            "for all card work. Read repository instructions there. End with exactly one JSON object "
            f"matching this schema, with no Markdown fences or surrounding prose:\n{json.dumps(schema)}"
        )
        command = [binary, "--prompt", prompt, "--model", model, "--silent", "--stream=off",
                   "--no-ask-user", "--no-auto-update", "--no-bash-env", "--no-color", "--no-custom-instructions",
                   "--disable-builtin-mcps", "--disable-mcp-server=computer-use", "--sync-session=off",
                   "--trust-folder", "--available-tools=bash",
                   "--allow-tool=shell"]
        if not fixture_token:
            command.append(f"--secret-env-vars={LOGIN_TOKEN}")
        if host_mode:
            command.extend(["--allow-all-paths", "--allow-all-urls"])
        else:
            command.extend(["--sandbox", "--disallow-temp-dir"])
        if project_policy_root is not None:
            command = project_copilot_command(command, env, project_policy_root, host_mode=host_mode)
        elif host_mode:
            command = host_copilot_command(command, env)
        else:
            require_managed_sandbox()
        log = run_dir / "copilot.log"
        with log.open("wb") as errors, subprocess.Popen(
            command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=errors, start_new_session=True, pass_fds=(lease.fileno(),),
        ) as process:
            try:
                raw, _ = process.communicate(timeout=780)
            except subprocess.TimeoutExpired as error:
                raise WorkflowError(f"GitHub Copilot CLI timed out. See {log}") from error
            finally:
                # Close processes before allowing another dispatch to acquire the card lease.
                signal_group(process.pid, signal.SIGKILL)
                process.wait()
        with log.open(encoding="utf-8", errors="replace") as errors:
            diagnostics = errors.read(65536)
        if SANDBOX_ERROR.search(diagnostics):
            raise WorkflowError(f"GitHub Copilot CLI could not establish managed isolation. See {log}")
        if process.returncode:
            if re.search(r"authenticat|not logged in|sign.in|401", diagnostics, re.IGNORECASE):
                raise WorkflowError(f"GitHub Copilot CLI authentication failed. Check {LOGIN_TOKEN}. See {log}")
            raise WorkflowError(f"GitHub Copilot CLI exited with status {process.returncode}. See {log}")
        return raw.decode("utf-8", errors="replace").strip()
