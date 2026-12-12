"""Run GitHub Copilot CLI with an isolated home and native shell sandbox."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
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
from github_app import PROJECT_KEY, host_credential_location
from kanban import write_file
from profile_github import INSTALLATION_TOKENS
from worker_contract import (WORKER_TIMEOUT, correct_result, reject_non_json_constant, remaining_worker_time,
                             result_schema, unique_fields)
from worker_sandbox import validate_policy


MIN_VERSION = (1, 0, 124)
LOGIN_TOKEN = "COPILOT_GITHUB_TOKEN"
TOKEN_PATH = PROJECT_KEY.with_name("copilot-token")
MANAGED_SETTINGS = Path("/etc/github-copilot/managed-settings.json")
HOST_SETTINGS = MANAGED_SETTINGS.with_name("hermes-host-settings.json")
HOST_LAUNCH = """
/usr/bin/mount --bind "$1" "$2"
/usr/bin/mount -t tmpfs -o ro,nosuid,nodev,noexec,mode=0555 tmpfs /proc
shift 2
while [ "$1" != "--" ]; do
    if [ -d "$1" ]; then
        /usr/bin/mount -t tmpfs -o ro,nosuid,nodev,noexec,mode=0555 tmpfs "$1"
    else
        /usr/bin/mount --bind /dev/null "$1"
    fi
    shift
done
shift
exec /usr/bin/setpriv --reuid "$SUDO_UID" --regid "$SUDO_GID" --init-groups \
    --no-new-privs --inh-caps=-all --ambient-caps=-all --bounding-set=-all -- "$@"
"""
SANDBOX_ERROR = re.compile(
    r"sandbox[^\n]*(?:unavailable|unsupported|not supported|not enabled|failed to (?:start|initialize))",
    re.IGNORECASE,
)


def admin_settings(path):
    for entry in reversed((path, *path.parents)):
        metadata = entry.lstat()
        regular = stat.S_ISREG if entry == path else stat.S_ISDIR
        if metadata.st_uid != 0 or metadata.st_mode & 0o022 or not regular(metadata.st_mode):
            raise ValueError(f"Expected a root-owned policy path protected from group and other writes at {entry}")
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields,
                      parse_constant=reject_non_json_constant)


def require_managed_sandbox():
    # The CLI consumes this root-controlled policy at startup. The workspace probe
    # and user settings alone cannot make Copilot refuse a failed sandbox.
    diagnostic = (
        f"Managed Copilot isolation requires an administrator policy at {MANAGED_SETTINGS} with "
        "sandbox.enabled and sandbox.failIfUnavailable set to true and sandbox.allowBypass set to false"
    )
    try:
        settings = admin_settings(MANAGED_SETTINGS)
    except (OSError, ValueError, WorkflowError) as error:
        raise WorkflowError(f"{diagnostic} ({error})") from error
    sandbox = settings.get("sandbox") if isinstance(settings, dict) else None
    if (not isinstance(sandbox, dict) or "overridable" in sandbox or sandbox.get("enabled") is not True
            or sandbox.get("failIfUnavailable") is not True or sandbox.get("allowBypass") is not False):
        raise WorkflowError(diagnostic)


def copilot_token(home, environment):
    path = home / TOKEN_PATH
    try:
        path.lstat()
    except FileNotFoundError:
        return environment.get(LOGIN_TOKEN, "")
    diagnostic = f"Provision a regular, single-link Copilot credential at {path}, owned by the gateway user with mode 0600"
    try:
        path = host_credential_location(home, TOKEN_PATH.name, "Copilot credential")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, encoding="utf-8") as file:
            entry = os.fstat(file.fileno())
            if (not stat.S_ISREG(entry.st_mode) or entry.st_uid != os.getuid()
                    or stat.S_IMODE(entry.st_mode) != 0o600 or entry.st_nlink != 1):
                raise WorkflowError(diagnostic)
            contents = file.read(4097)
    except (OSError, UnicodeError) as error:
        raise WorkflowError(diagnostic) from error
    token = contents.strip()
    if len(contents) > 4096 or not token or any(not 33 <= ord(char) <= 126 for char in token):
        raise WorkflowError(f"{diagnostic}. The file must contain one Copilot-authorized token.")
    return token


def host_copilot_command(command, env, private_paths=()):
    if sys.platform != "linux" or os.getuid() == 0:
        raise WorkflowError("Copilot host mode requires a non-root gateway user on Linux")
    try:
        # Validate the target even when its policy settings differ at another site.
        admin_settings(MANAGED_SETTINGS)
        settings = admin_settings(HOST_SETTINGS)
        if (not isinstance(settings, dict) or set(settings) != {"sandbox"}
                or not isinstance(settings["sandbox"], dict) or set(settings["sandbox"]) != {"enabled"}
                or settings["sandbox"]["enabled"] is not False):
            raise ValueError("Expected sandbox.enabled set to false in the alternate policy")
    except (OSError, ValueError, WorkflowError) as error:
        raise WorkflowError(f"Copilot host mode requires the administrator's alternate policy at {HOST_SETTINGS}: {error}") from error
    # Hide deployment secrets and state before running tools with host-user permissions.
    hidden = []
    for path in sorted({path.resolve() for path in private_paths if path.exists()}):
        if not any(path.is_relative_to(parent) for parent in hidden):
            hidden.append(path)
    return ["/usr/bin/sudo", "-n", "--preserve-env=" + ",".join(sorted(env)),
            "/usr/bin/unshare", "--mount", "--propagation", "private", "/bin/sh", "-eu", "-c",
            HOST_LAUNCH, "sh", str(HOST_SETTINGS), str(MANAGED_SETTINGS), *map(str, hidden), "--", *command]


def check_cli(env, token, *, native_sandbox, network_enabled):
    if not token.strip():
        raise WorkflowError(
            f"Configure {LOGIN_TOKEN} for the Hermes gateway or provision {TOKEN_PATH} in the Hermes runtime. "
            "Interactive Copilot login is isolated from managed turns."
        )
    path = env.get("PATH", os.defpath)
    binary = shutil.which("copilot", path=path)
    if not binary:
        raise WorkflowError("Install GitHub Copilot CLI on the Hermes host and make copilot available on PATH")
    try:
        version = subprocess.run([binary, "--no-auto-update", "--version"], env=env, stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, timeout=15)
        match = re.search(r"GitHub Copilot CLI (\d+)\.(\d+)\.(\d+)", version.stdout)
        if version.returncode or not match or tuple(map(int, match.groups())) < MIN_VERSION:
            detail = f" (found {match[0]})" if match else f" (copilot --version exited {version.returncode})"
            raise WorkflowError(f"Managed Copilot isolation requires GitHub Copilot CLI 1.0.124 or later{detail}")
        if not native_sandbox:
            return binary
        bubblewrap = shutil.which("bwrap", path=path)
        if sys.platform != "linux" or not bubblewrap:
            raise WorkflowError("Managed Copilot isolation requires Linux with bubblewrap (bwrap) on PATH")
        probe = subprocess.run([bubblewrap, "--unshare-all", "--ro-bind", "/", "/", "--", "/bin/true"],
                               env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        if probe.returncode:
            raise WorkflowError(f"Managed Copilot isolation is unavailable: {probe.stderr.strip() or 'bwrap failed'}")
    except subprocess.TimeoutExpired as error:
        raise WorkflowError("Timed out checking GitHub Copilot CLI or its sandbox prerequisites") from error
    require_managed_sandbox()
    if network_enabled:
        dependencies = ("slirp4netns", "unshare", "nsenter", "iptables", "ip6tables",
                        "iptables-restore", "ip6tables-restore")
        missing = [command for command in dependencies if not shutil.which(command, path=path)]
        if not os.access("/dev/net/tun", os.R_OK | os.W_OK):
            missing.append("read/write access to /dev/net/tun")
        if missing:
            raise WorkflowError("Copilot sandbox outbound networking requires " + ", ".join(missing))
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


def copilot_host_response(raw):
    """Read the assistant's final message from the CLI's JSON events."""
    content = None
    try:
        for line in raw.decode("utf-8").splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event["type"] == "assistant.message":
                data = event["data"]
                if not data.get("toolRequests"):
                    content = data.get("content")
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise WorkflowError("GitHub Copilot CLI returned invalid host-mode event output") from error
    if not isinstance(content, str) or not content.strip():
        raise WorkflowError("GitHub Copilot CLI returned no final host-mode assistant message")
    return content.strip()


def require_unsafe_host_mode():
    try:
        settings = json.loads(MANAGED_SETTINGS.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError) as error:
        raise WorkflowError(f"Cannot read the Copilot device policy at {MANAGED_SETTINGS}: {error}") from error
    sandbox = settings.get("sandbox") if isinstance(settings, dict) else None
    if isinstance(sandbox, dict) and sandbox.get("enabled") is True:
        raise WorkflowError(f"Copilot device policy at {MANAGED_SETTINGS} requires sandboxing")


def redact(text, environment):
    secrets = [environment.get(key) for key in
               (LOGIN_TOKEN, "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")]
    if alternate := environment.get(INSTALLATION_TOKENS):
        secrets.extend(json.loads(alternate).values())
    for secret in sorted(filter(None, secrets), key=len, reverse=True):
        text = text.replace(json.dumps(secret, ensure_ascii=False)[1:-1], "[redacted]").replace(secret, "[redacted]")
    return text


def session_events(config, session_id):
    return config / "session-state" / str(session_id) / "events.jsonl"


def read_history(path, session_id):
    try:
        if path.resolve(strict=True) != path or not path.is_file():
            return None
        history = path.read_text(encoding="utf-8")
        events = [json.loads(line) for line in history.rstrip("\n").split("\n")]
        start = events[0]
        if (start["type"] == "session.start" and start["data"]["sessionId"] == str(session_id)
                and any(event["type"] == "user.message" for event in events)):
            return history
    except (OSError, ValueError, IndexError, KeyError, TypeError):
        pass
    return None


def retain_history(config, session_id, destination, env):
    history = read_history(session_events(config, session_id), session_id)
    if history is not None:
        write_file(destination, redact(history, env))


@contextmanager
def copilot_launch(workspace, run_dir, *, policy, private_paths, environment, token, host_mode, interactive=False):
    unsafe = policy is None
    native_sandbox = not unsafe and not host_mode
    if unsafe:
        require_unsafe_host_mode()
    # Hermes can put both the run directory and TMPDIR under masked deployment paths.
    # Use Linux's system temporary directory for the host-mode CLI home.
    with tempfile.TemporaryDirectory(prefix="copilot-", dir="/tmp" if host_mode else run_dir) as directory:
        private = Path(directory).resolve()
        # Trust only the empty launch directory. Repository config inside the card workspace
        # must not supply hooks, MCP servers, or tool permissions to the CLI.
        cwd = private / "launch"
        cwd.mkdir(mode=0o700)
        env = dict(environment) if unsafe else isolated_environment(environment, github=True)
        if "TERM" in environment:
            env["TERM"] = environment["TERM"]
        env["COPILOT_HOME"] = str(private / "copilot")
        if not unsafe or interactive:
            env.update(HOME=str(private), COPILOT_CACHE_HOME=str(private / "cache"),
                       GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GH_PROMPT_DISABLED="1")
            # Keep Git discovery in both the neutral launch directory and the card workspace.
            env["GIT_CEILING_DIRECTORIES"] = os.pathsep.join(map(str, (private, workspace.parent)))
        # Even the version probe can initialize COPILOT_HOME.
        config = Path(env["COPILOT_HOME"])
        config.mkdir(mode=0o700)
        probe_env = {key: env[key] for key in ("PATH", "HOME", "COPILOT_HOME", "COPILOT_CACHE_HOME") if key in env}
        binary = check_cli(probe_env, token, native_sandbox=native_sandbox,
                           network_enabled=native_sandbox and policy["network"]["enabled"])
        settings = {"disableAllHooks": True}
        if native_sandbox:
            settings = sandbox_settings(policy, workspace, cwd, private_paths, env)
        elif unsafe:
            settings["sandbox"] = {"enabled": False}
        # CLI folder trust and session-selection flags cannot be combined. Remember
        # trust only in this dispatch's private home so it applies to resume too.
        (config / "config.json").write_text(json.dumps({
            "trustedFolders": [str(cwd)], "remoteExport": False, "memory": False,
        }), encoding="utf-8")
        (config / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        env[LOGIN_TOKEN] = token
        yield cwd, config, env, binary, native_sandbox


def copilot_command(binary, model, effort, native_sandbox):
    command = [binary, "--model", model, "--no-auto-update", "--no-bash-env", "--no-color",
               "--no-custom-instructions", "--disable-builtin-mcps", "--disable-mcp-server=computer-use",
               "--sync-session=off", "--log-level=none", "--available-tools=bash",
               f"--secret-env-vars={LOGIN_TOKEN}"]
    if native_sandbox:
        require_managed_sandbox()
        command.extend(("--sandbox", "--disallow-temp-dir"))
    if effort is not None:
        command.extend(("--reasoning-effort", effort))
    return command


def run_copilot(workspace, instruction, model, run_dir, lease, *, policy, private_paths, environment, token,
                role, host_mode=False, effort=None, session_id=None, history=None):
    return _run_copilot(workspace, instruction, model, run_dir, lease, policy=policy, private_paths=private_paths,
                        environment=environment, token=token, schema=result_schema(role), timeout=WORKER_TIMEOUT,
                        host_mode=host_mode, role=role, effort=effort, session_id=session_id or uuid4(), history=history)


def _run_copilot(workspace, instruction, model, run_dir, lease, *, policy, private_paths, environment, token,
                 schema, timeout, host_mode, role=None, effort=None, session_id=None, history=None):
    with copilot_launch(workspace, run_dir, policy=policy, private_paths=private_paths, environment=environment,
                        token=token, host_mode=host_mode) as (cwd, config, env, binary, native_sandbox):
        prompt = (
            f"Your final response must conform to this JSON schema:\n{json.dumps(schema)}\n\n"
            f"{instruction}\n\nUse the shell tool with {shlex.quote(str(workspace))} as your working directory "
            "for all card work. Read repository instructions there. Return exactly one JSON object with the result, "
            "with no Markdown fences or surrounding prose."
        )
        command = copilot_command(binary, model, effort, native_sandbox)
        command.extend(("--silent", "--stream=off", "--no-ask-user"))
        if not native_sandbox:
            command.append("--output-format=json")
        log = run_dir / "copilot.log"
        deadline = time.monotonic() + timeout

        def turn(message, *, correction=False):
            turn_env = env
            options = ["--allow-tool=shell"]
            if correction:
                options = [f"--resume={session_id}", "--deny-tool=shell"]
                turn_env = {
                    **isolated_environment(env, github=False),
                    **{key: env[key] for key in ("HOME", "COPILOT_HOME", "COPILOT_CACHE_HOME", LOGIN_TOKEN) if key in env},
                }
            elif session_id:
                options.append(f"--session-id={session_id}")
            if not native_sandbox and not correction:
                options.extend(("--allow-all-paths", "--allow-all-urls"))
            launch = [*command, *options, "--prompt", message]
            remaining_worker_time(deadline)
            if host_mode:
                launch = host_copilot_command(launch, turn_env, private_paths)
            with subprocess.Popen(
                launch, cwd=cwd, env=turn_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, start_new_session=True, pass_fds=(lease.fileno(),),
            ) as process:
                try:
                    raw, errors = process.communicate(timeout=remaining_worker_time(deadline))
                except subprocess.TimeoutExpired as error:
                    raise WorkflowError("GitHub Copilot CLI timed out. Check access to the Copilot service.") from error
                finally:
                    # Close processes before allowing another dispatch to acquire the card lease.
                    signal_group(process.pid, signal.SIGKILL)
                    process.wait()
            raw = redact(raw.decode("utf-8", errors="surrogateescape"), env).strip()
            raw_bytes = raw.encode("utf-8", errors="surrogateescape")
            diagnostics = redact(errors.decode("utf-8", errors="replace"), env)
            with log.open("a" if correction else "w", encoding="utf-8") as file:
                file.write(diagnostics)
            combined = diagnostics + "\n" + raw
            if SANDBOX_ERROR.search(diagnostics) or process.returncode and SANDBOX_ERROR.search(combined):
                raise WorkflowError(f"GitHub Copilot CLI could not establish managed isolation. See {log}")
            if process.returncode:
                if host_mode and re.search(r"(?m)^(sudo|unshare|mount|setpriv):", diagnostics):
                    raise WorkflowError("Copilot host launch failed. Check noninteractive sudo, the private mount namespace "
                                        f"and privilege drop. See {log}")
                if re.search(r"authenticat|not logged in|sign.in|401", combined, re.IGNORECASE):
                    raise WorkflowError(f"GitHub Copilot CLI authentication failed. Check {LOGIN_TOKEN}. See {log}")
                raise WorkflowError(f"GitHub Copilot CLI exited with status {process.returncode}. See {log}")
            if not native_sandbox:
                return redact(copilot_host_response(raw_bytes), env)
            return raw_bytes

        try:
            raw = turn(prompt)
            return correct_result(raw, role, lambda message: turn(message, correction=True)) if role else raw
        finally:
            if history is not None:
                retain_history(config, session_id, history, env)


def resume_copilot(workspace, model, run_dir, lease, *, policy, private_paths, environment, token, host_mode,
                   effort, session_id, history, on_join):
    saved = read_history(history, session_id)
    if saved is None:
        raise WorkflowError("The saved Copilot conversation is missing or invalid")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise WorkflowError("Copilot takeover requires an interactive terminal")
    with copilot_launch(workspace, run_dir, policy=policy, private_paths=private_paths, environment=environment,
                        token=token, host_mode=host_mode, interactive=True) as (cwd, config, env, binary, native_sandbox):
        write_file(session_events(config, session_id), saved)
        command = copilot_command(binary, model, effort, native_sandbox)
        command.extend((f"--resume={session_id}", "--mode=interactive", "--allow-tool=shell"))
        if host_mode:
            command = host_copilot_command(command, env, private_paths)

        def disconnected(number, _frame):
            raise InterruptedError(number)

        with terminal_signal_handlers(disconnected):
            on_join()
            print(f"Copilot workspace {workspace}. Use it as the shell working directory. "
                  "Record decisions in the linked issue or PR and requeue the card after exit.", flush=True)
            with subprocess.Popen(command, cwd=cwd, env=env, pass_fds=(lease.fileno(),)) as process:
                try:
                    status = process.wait()
                except InterruptedError as error:
                    stop_terminal(process)
                    status = 128 + error.args[0]
                except KeyboardInterrupt:
                    stop_terminal(process)
                    status = 130
                finally:
                    retain_history(config, session_id, history, env)
        if status and status < 128:
            raise WorkflowError(f"Interactive Copilot exited with status {status}")
        return status if status >= 0 else 128 - status


@contextmanager
def terminal_signal_handlers(handler):
    previous = {number: signal.signal(number, handler) for number in (signal.SIGHUP, signal.SIGTERM)}
    try:
        yield
    finally:
        for number, original in previous.items():
            signal.signal(number, original)


def stop_terminal(process):
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def preflight_copilot(model, *, policy, private_paths, environment, token, host_mode=False):
    """Check a model request and a native shell invocation with the managed runner."""
    with tempfile.TemporaryDirectory(prefix="hermes-copilot-check-") as directory:
        run_dir = Path(directory).resolve()
        workspace = run_dir / "workspace"
        workspace.mkdir()
        challenge = secrets.token_hex(16)
        (workspace / "challenge").write_text(challenge, encoding="utf-8")
        instruction = (
            'Use the shell tool to run exactly this command: '
            'test -z "${COPILOT_GITHUB_TOKEN+x}" && '
            + ('test "$(id -u)" -ne 0 && test ! -e /proc/self/environ && ' if host_mode else '')
            + 'cat challenge\n'
            'Return the command output as the value of "challenge" in your JSON response.'
        )
        schema = {"type": "object", "properties": {"challenge": {"type": "string"}},
                  "required": ["challenge"], "additionalProperties": False}
        # Preflight uses synthetic input and the model credential only.
        with tempfile.TemporaryFile(dir=run_dir) as lease:
            try:
                raw = _run_copilot(workspace, instruction, model, run_dir, lease, policy=policy,
                                   private_paths=private_paths, environment=isolated_environment(environment, github=False),
                                   token=token, schema=schema, timeout=90, host_mode=host_mode)
            except WorkflowError as error:
                # Setup removes its temporary diagnostics, so avoid references to that log.
                message = str(error).removesuffix(f" See {run_dir / 'copilot.log'}")
                if message.startswith("GitHub Copilot CLI exited"):
                    message += " Check Copilot service connectivity, model access and sandbox dependencies."
                raise WorkflowError(message) from error
        try:
            if json.loads(raw, object_pairs_hook=unique_fields) == {"challenge": challenge}:
                return
        except (ValueError, WorkflowError):
            pass
        raise WorkflowError("Managed Copilot did not complete the shell isolation check. Check model access, "
                            "sandbox policy and dependencies, and COPILOT_GITHUB_TOKEN.")
