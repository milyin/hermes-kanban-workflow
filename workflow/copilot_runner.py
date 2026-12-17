"""Run GitHub Copilot CLI with an isolated home and native shell sandbox."""

from collections import deque
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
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
import unicodedata
from uuid import UUID, uuid4

from codex_session import Cancelled, WorkflowError, signal_group
from github_app import PROJECT_KEY, host_credential_location
from host_admission import HostResourcePressure, admit_startup
from kanban import save, write_file
from model_choices import (COPILOT_EFFORTS, FUSION_ROUTING, FUSION_TIERS, catalog_result, fingerprint,
                           identifier, model_entry, stdio_rpc, validate_effort)
from profile_github import INSTALLATION_TOKENS
from worker_progress import ProcessActivity, TurnProgress
from worker_contract import (WorkerBudget, WorkerDeadline, correct_result, reject_non_json_constant,
                             result_schema, unique_fields, worker_limits)
from worker_sandbox import validate_policy


MIN_VERSION = (1, 0, 124)
LOGIN_TOKEN = "COPILOT_GITHUB_TOKEN"
TOKEN_PATH = PROJECT_KEY.with_name("copilot-token")
POLICY_BINDING = Path("kanban-workflow/copilot-policy-root")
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
SANDBOX_POLICY_LAUNCH = (
    '/usr/bin/mount --bind "$1" "$2"; shift 2; '
    'exec /usr/bin/setpriv --reuid "$SUDO_UID" --regid "$SUDO_GID" --init-groups '
    '--no-new-privs --inh-caps=-all --ambient-caps=-all --bounding-set=-all -- "$@"'
)
SANDBOX_ERROR = re.compile(
    r"sandbox[^\n]*(?:unavailable|unsupported|not supported|not enabled|failed to (?:start|initialize))",
    re.IGNORECASE,
)


# The workflow runs in its own virtualenv, separate from the Hermes agent's redactor.
CREDENTIAL_TOKEN = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}"
    r"|gl(?:pat|oas|dt|rt|cbt|ptt|soat)-[A-Za-z0-9_-]{10,}"
    r"|(?:sk-|sk_(?:live|test)_|xox[baprs]-|pypi-|npm_|hf_)[A-Za-z0-9_-]{10,}"
    r"|AIza[A-Za-z0-9_-]{30,}|(?:AKIA|ASIA)[A-Z0-9]{16}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
)
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")
AUTH_VALUE = re.compile(
    r"\b((?:bearer[ \t]+|authorization[ \"']*:[ \t]*[\"']?basic[ \t]+))[A-Za-z0-9._~+/=-]{8,}",
    re.IGNORECASE,
)
URL_USERINFO = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^/@\s\"'<>]+@", re.IGNORECASE)
CREDENTIAL_NAME = (
    r"(?:[a-z0-9]+[_-])*"
    r"(?:(?:(?:access|refresh|oauth|auth|id|session)[_-]?)?token|(?:api|access|secret|private)[_-]?key"
    r"|(?:client[_-]?)?secret|password|passwd|passphrase|credential)"
)
CREDENTIAL_FIELD = re.compile(rf"(?:{CREDENTIAL_NAME}|(?:proxy[_-]?)?authorization)", re.IGNORECASE)
CAMEL_CASE_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
CREDENTIAL_VALUES = re.compile(
    rf"""((?:\b{CREDENTIAL_NAME}[ "']*[:=][ \t]*|(?<![\w-])--{CREDENTIAL_NAME}(?:[ \t]*=[ \t]*|[ \t]+)))"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|(?!-{1,2}[A-Za-z])[^\s,;&#"'<>()\[\]{}]+)""",
    re.IGNORECASE,
)


def require_admin_path(path, *, directory=False):
    for entry in (*reversed(path.parents), path):
        metadata = entry.lstat()
        regular = stat.S_ISREG if entry == path and not directory else stat.S_ISDIR
        if metadata.st_uid != 0 or metadata.st_mode & 0o022 or not regular(metadata.st_mode):
            raise ValueError(f"Expected a root-owned policy path protected from group and other writes at {entry}")


def admin_settings(path):
    require_admin_path(path)
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields,
                      parse_constant=reject_non_json_constant)


def require_managed_sandbox(path=None):
    path = MANAGED_SETTINGS if path is None else path
    # The CLI consumes this root-controlled policy at startup. The workspace probe
    # and user settings alone cannot make Copilot refuse a failed sandbox.
    diagnostic = (
        f"Managed Copilot isolation requires an administrator policy at {path} with "
        "sandbox.enabled and sandbox.failIfUnavailable set to true and sandbox.allowBypass set to false"
    )
    try:
        settings = admin_settings(path)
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


def project_policy_directory(host_mode, *, home=None, required=False):
    from kanban import hermes_home

    binding = (hermes_home() if home is None else home) / POLICY_BINDING
    try:
        binding.lstat()
    except FileNotFoundError as error:
        if required:
            raise WorkflowError(f"Configure the deployment Copilot policy binding at {binding} for host mode") from error
        return None
    except OSError as error:
        raise WorkflowError(f"Cannot inspect Copilot policy binding at {binding}: {error}") from error
    try:
        parent = binding.parent.lstat()
        if (parent.st_uid not in (0, os.getuid()) or parent.st_mode & 0o022
                or not stat.S_ISDIR(parent.st_mode)):
            raise ValueError("The binding directory must be protected and owned by root or the gateway user")
        descriptor = os.open(binding, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, encoding="utf-8") as file:
            metadata = os.fstat(file.fileno())
            if (metadata.st_uid not in (0, os.getuid()) or metadata.st_mode & 0o022
                    or not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1):
                raise ValueError("The binding must be a protected regular file owned by root or the gateway user")
            contents = file.read(4097)
        root = Path(contents.strip())
        if len(contents) > 4096 or not root.is_absolute() or root.resolve() != root:
            raise ValueError("Copilot policy root must be a canonical absolute path")
        directory = root / ("host" if host_mode else "sandbox")
        require_admin_path(directory, directory=True)
        require_admin_path(MANAGED_SETTINGS.parent, directory=True)
        if set(directory.iterdir()) != {directory / MANAGED_SETTINGS.name}:
            raise ValueError("Expected only managed-settings.json in the selected policy directory")
    except (OSError, ValueError, RuntimeError) as error:
        raise WorkflowError(f"Invalid deployment Copilot policy binding at {binding}: {error}") from error
    return directory


def host_copilot_command(command, env, private_paths=(), *, policy_directory=None):
    if sys.platform != "linux" or os.getuid() == 0:
        raise WorkflowError("Copilot host mode requires a non-root gateway user on Linux")
    policy_path = HOST_SETTINGS if policy_directory is None else policy_directory / MANAGED_SETTINGS.name
    try:
        # Validate the target even when its policy settings differ at another site.
        if policy_directory is None:
            admin_settings(MANAGED_SETTINGS)
        settings = admin_settings(policy_path)
        if (not isinstance(settings, dict) or set(settings) != {"sandbox"}
                or not isinstance(settings["sandbox"], dict) or set(settings["sandbox"]) != {"enabled"}
                or settings["sandbox"]["enabled"] is not False):
            raise ValueError("Expected sandbox.enabled set to false in the alternate policy")
    except (OSError, ValueError, WorkflowError) as error:
        raise WorkflowError(f"Copilot host mode requires the administrator's alternate policy at {policy_path}: {error}") from error
    # Hide deployment secrets and state before running tools with host-user permissions.
    hidden = []
    for path in sorted({path.resolve() for path in private_paths if path.exists()}):
        if not any(path.is_relative_to(parent) for parent in hidden):
            hidden.append(path)
    source, target = ((HOST_SETTINGS, MANAGED_SETTINGS) if policy_directory is None
                      else (policy_directory, MANAGED_SETTINGS.parent))
    return ["/usr/bin/sudo", "-n", "--preserve-env=" + ",".join(sorted(env)),
            "/usr/bin/unshare", "--mount", "--propagation", "private", "/bin/sh", "-eu", "-c",
            HOST_LAUNCH, "sh", str(source), str(target), *map(str, hidden), "--", *command]


def sandbox_policy_command(command, env, directory):
    if sys.platform != "linux" or os.getuid() == 0:
        raise WorkflowError("Deployment-selected Copilot sandbox policy requires a non-root gateway user on Linux")
    return ["/usr/bin/sudo", "-n", "--preserve-env=" + ",".join(sorted(env)),
            "/usr/bin/unshare", "--mount", "--propagation", "private", "/bin/sh", "-eu", "-c",
            SANDBOX_POLICY_LAUNCH,
            "sh", str(directory), str(MANAGED_SETTINGS.parent), *command]


def require_copilot_token(token):
    if not token.strip():
        raise WorkflowError(
            f"Configure {LOGIN_TOKEN} for the Hermes gateway or provision {TOKEN_PATH} in the Hermes runtime. "
            "Interactive Copilot login is isolated from managed turns."
        )


def check_cli(env, token, *, native_sandbox, network_enabled, sandbox_policy_path=None, budget=None):
    require_copilot_token(token)
    path = env.get("PATH", os.defpath)
    binary = shutil.which("copilot", path=path)
    if not binary:
        raise WorkflowError("Install GitHub Copilot CLI on the Hermes host and make copilot available on PATH")
    try:
        version = subprocess.run([binary, "--no-auto-update", "--version"], env=env, stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, timeout=budget.remaining(15) if budget else 15)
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
                               env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               timeout=budget.remaining(15) if budget else 15)
        if probe.returncode:
            diagnostic = redact(probe.stderr, (token,)).strip() or "bwrap failed"
            raise WorkflowError(f"Managed Copilot isolation is unavailable: {diagnostic}")
    except subprocess.TimeoutExpired as error:
        if budget:
            budget.remaining()
            raise WorkerDeadline("startup", "Timed out checking GitHub Copilot CLI or its sandbox prerequisites.") from error
        raise WorkflowError("Timed out checking GitHub Copilot CLI or its sandbox prerequisites") from error
    require_managed_sandbox(sandbox_policy_path)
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


def credential_values(environment):
    secrets = [environment.get(key) for key in
               (LOGIN_TOKEN, "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")]
    if alternate := environment.get(INSTALLATION_TOKENS):
        secrets.extend(json.loads(alternate).values())
    return sorted(filter(None, secrets), key=len, reverse=True)


def redact_tokens(text, secrets):
    for secret in secrets:
        text = text.replace(json.dumps(secret, ensure_ascii=False)[1:-1], "[redacted]").replace(secret, "[redacted]")
    return CREDENTIAL_TOKEN.sub("[redacted]", text)


def redact(text, secrets):
    text = redact_tokens(text, secrets)
    text = PRIVATE_KEY.sub("[redacted]", text)
    text = AUTH_VALUE.sub(r"\1[redacted]", text)
    text = URL_USERINFO.sub(r"\1[redacted]@", text)

    def redact_value(match):
        value = match[0][len(match[1]):]
        quote = value[0] if value.startswith(('"', "'")) else ""
        return match[1] + quote + "[redacted]" + quote

    return CREDENTIAL_VALUES.sub(redact_value, text)


def copilot_display_text(text, secrets):
    plain = "".join(char for char in text if char in "\n\t" or not unicodedata.category(char).startswith("C"))
    return redact(plain, secrets)


def redact_json_values(value, secrets):
    if isinstance(value, str):
        return redact(value, secrets)
    if isinstance(value, dict):
        return {key: "[redacted]" if isinstance(item, str) and item
                and CREDENTIAL_FIELD.fullmatch(CAMEL_CASE_BOUNDARY.sub("_", key))
                else redact_json_values(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_json_values(item, secrets) for item in value]
    return value


def redact_result(raw, secrets):
    try:
        result = json.loads(raw, object_pairs_hook=unique_fields, parse_constant=reject_non_json_constant)
    except (ValueError, RecursionError, WorkflowError):
        return raw
    filtered = redact_json_values(result, secrets)
    if filtered == result:
        return raw
    serialized = json.dumps(filtered)
    return serialized.encode("utf-8") if isinstance(raw, bytes) else serialized


def session_events(config, session_id):
    return config / "session-state" / str(session_id) / "events.jsonl"


def read_history(path, session_id):
    try:
        if path.resolve(strict=True) != path or not path.is_file():
            return None
        with path.open(encoding="utf-8") as file:
            events = [json.loads(line, parse_constant=reject_non_json_constant) for line in file]
        start = events[0]
        if (start["type"] == "session.start" and start["data"]["sessionId"] == str(session_id)
                and any(event["type"] == "user.message" for event in events)):
            return events
    except (OSError, ValueError, IndexError, KeyError, TypeError, RecursionError, WorkflowError):
        pass
    return None


def write_history(path, events):
    write_file(path, "".join(json.dumps(event, allow_nan=False) + "\n" for event in events))


def retain_history(config, session_id, destination, env):
    history = read_history(session_events(config, session_id), session_id)
    if history is not None:
        write_history(destination, redact_json_values(history, credential_values(env)))


COPILOT_SHELL_TOOLS = {"shell", "bash", "powershell", "local_shell"}
COPILOT_VIEW = "worker-copilot-view.json"
COPILOT_VIEW_LIMIT = 64


class CopilotObservation:
    """Keep a small, display-only view beside this run's result."""

    def __init__(self, run_dir, secrets, prompt, instruction):
        self.path = run_dir / COPILOT_VIEW
        self.secrets = secrets
        self.prompt = prompt
        self.instruction = instruction
        self.phase = "starting"
        self.events = deque(maxlen=COPILOT_VIEW_LIMIT)
        self.tools = {}
        self.sequence = 0
        self.dirty = True
        self.flush()

    def observe(self, kind, data, timestamp):
        if kind == "user.message":
            self.phase = "running"
            self.dirty = True
            return
        if kind == "assistant.message":
            content = data.get("content")
            if not isinstance(content, str) or not content.strip():
                return
            content = content.replace(self.prompt, "[redacted]")
            if self.instruction:
                content = content.replace(self.instruction, "[redacted]")
            text = copilot_display_text(content, self.secrets)
            text = f"Copilot: {text[:4096]}" + ("…" if len(text) > 4096 else "")
        elif kind in {"tool.execution_start", "tool.execution_complete"}:
            call = data.get("toolCallId")
            if not isinstance(call, str) or not call:
                return
            if kind == "tool.execution_start":
                name = data.get("toolName")
                tool = "shell" if isinstance(name, str) and name in COPILOT_SHELL_TOOLS else "tool"
                if len(self.tools) >= COPILOT_VIEW_LIMIT and call not in self.tools:
                    self.tools.pop(next(iter(self.tools)))
                self.tools[call] = tool
                text = f"Tool started ({tool})"
            else:
                tool = self.tools.pop(call, "tool")
                outcome = "failed" if data.get("success") is False else "completed"
                text = f"Tool {outcome} ({tool})"
        else:
            return
        try:
            at = datetime.fromisoformat(timestamp)
            if at.utcoffset() is None:
                raise ValueError("Missing timezone")
            at = at.astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError):
            at = datetime.now(timezone.utc)
        self.sequence += 1
        self.events.append({"sequence": self.sequence, "at": at.isoformat(timespec="seconds"), "text": text})
        self.phase = "running"
        self.dirty = True

    def finish(self):
        self.phase = "finishing"
        self.tools.clear()
        self.dirty = True
        self.flush()

    def flush(self):
        if self.dirty:
            try:
                save(self.path, {"phase": self.phase, "events": list(self.events),
                                 "waiting": next(reversed(self.tools.values()), None)})
            except OSError:
                # The optional view must never prevent a worker from handing off.
                return
            self.dirty = False


def copilot_events(path, offset, budget, progress, observation=None, *, correction=False):
    """Observe complete session records. CLI stdout varies with sandbox mode."""
    try:
        if path.resolve(strict=True) != path:
            return offset
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return offset
    with os.fdopen(descriptor, "rb") as file:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return offset
        file.seek(offset)
        for _ in range(256):
            if budget is not None:
                budget.remaining()
            line = file.readline()
            if not line.endswith(b"\n"):
                break
            offset = file.tell()
            try:
                event = json.loads(line)
                if event.get("checkpoint") is True or event.get("agentId"):
                    continue
                kind, data = event["type"], event["data"]
                if observation is not None and (not correction or kind == "user.message"):
                    observation.observe(kind, data, event.get("timestamp"))
                if budget is None:
                    continue
                if kind == "user.message" and budget.phase[0] == "startup":
                    progress.activity.refresh_baseline(event.get("timestamp"))
                    budget.started()
                elif kind == "assistant.message":
                    content = " ".join((data.get("content") or "").split())
                    progress.complete(event.get("id") or data.get("messageId"), "assistant_message", content)
                elif kind == "tool.execution_start":
                    evidence = [data.get("toolName"), data.get("arguments")]
                    if data.get("toolName") in COPILOT_SHELL_TOOLS:
                        progress.start_command(data.get("toolCallId"), evidence)
                    elif isinstance(data.get("toolCallId"), str):
                        progress.tool_calls.setdefault(data["toolCallId"], evidence)
                elif kind == "tool.execution_complete":
                    item_id = data.get("toolCallId")
                    evidence = progress.tool_calls.pop(item_id, None)
                    category = None
                    if data.get("success") is True:
                        category = "tool_completed" if evidence else "command_completed"
                    progress.complete(item_id, category, evidence)
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                continue
        return offset


def stop_copilot(process):
    # Give the CLI time to save its session before reaping the owned group.
    with terminal_signal_handlers(signal.SIG_IGN):
        if process.poll() is None and signal_group(process.pid, signal.SIGTERM):
            try:
                process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                pass
        signal_group(process.pid, signal.SIGKILL)


def copilot_session_path(session_id, host_mode, session_root):
    root = Path("/tmp") if host_mode else session_root.resolve()
    return root / f"copilot-{session_id.hex}"


def discard_copilot_session(session_id, host_mode, session_root):
    private = copilot_session_path(UUID(session_id), host_mode, session_root)
    try:
        info = private.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise WorkflowError("The obsolete Copilot session directory is not private")
    shutil.rmtree(private)


def prepare_copilot_home(private, workspace, policy, private_paths, environment, token, native_sandbox,
                         policy_directory, *, retained=False, interactive=False):
    unsafe = policy is None
    # Trust only the empty launch directory. Repository config inside the card workspace
    # must not supply hooks, MCP servers, or tool permissions to the CLI.
    cwd = private / "launch"
    if not retained:
        cwd.mkdir(mode=0o700)
    env = dict(environment) if unsafe else isolated_environment(environment, github=True)
    env["COPILOT_HOME"] = str(private / "copilot")
    if interactive:
        env["TERM"] = environment.get("TERM", "dumb")
    if not unsafe or interactive:
        env.update(HOME=str(private), COPILOT_CACHE_HOME=str(private / "cache"),
                   GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GH_PROMPT_DISABLED="1")
        # Keep Git discovery in both the neutral launch directory and the card workspace.
        env["GIT_CEILING_DIRECTORIES"] = os.pathsep.join(map(str, (private, workspace.parent)))
    # Even the version probe can initialize COPILOT_HOME.
    config = Path(env["COPILOT_HOME"])
    if retained:
        for path in (private, cwd, config):
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise WorkflowError("The saved Copilot correction requires its original private session")
    else:
        config.mkdir(mode=0o700)
    probe_env = {key: env[key] for key in ("PATH", "HOME", "COPILOT_HOME", "COPILOT_CACHE_HOME") if key in env}
    sandbox_policy_path = policy_directory / MANAGED_SETTINGS.name if (
        native_sandbox and policy_directory is not None) else None
    settings = {"disableAllHooks": True}
    if native_sandbox:
        settings = sandbox_settings(policy, workspace, cwd, private_paths, env)
    elif unsafe:
        settings["sandbox"] = {"enabled": False}
    # CLI folder trust and session-selection flags cannot be combined. Remember
    # trust only in this dispatch's private home so it applies to resume too.
    save(config / "config.json", {"trustedFolders": [str(cwd)], "remoteExport": False, "memory": False})
    save(config / "settings.json", settings)
    env[LOGIN_TOKEN] = token
    return cwd, config, env, probe_env, sandbox_policy_path


def copilot_catalog_context(home, environment):
    token = copilot_token(home, environment)
    policy = fingerprint(MANAGED_SETTINGS)
    return [str(home), token, policy], {**isolated_environment(environment, github=False), LOGIN_TOKEN: token}


def copilot_catalog(binary, env, cwd):
    token = env[LOGIN_TOKEN]
    if not token:
        raise ValueError("Managed Copilot credentials are unavailable")
    command = [binary, "--headless", "--stdio", "--no-auto-update", "--no-auto-login",
               "--auth-token-env", LOGIN_TOKEN]
    with stdio_rpc(command, env, cwd, framed=True) as rpc:
        data = rpc("models.list", {})
    models = []
    for entry in data["models"]:
        model = entry["id"]
        if model.lower() in ("auto", "fusion"):
            continue
        supported = entry.get("supportedReasoningEfforts")
        if entry.get("capabilities", {}).get("supports", {}).get("reasoningEffort") is False:
            supported = []
        models.append(model_entry(model, efforts=supported, default=entry.get("defaultReasoningEffort")))
    routing = data.get("auto") or {}
    tiers = routing.get("tiers")
    result = catalog_result(models, syntax=COPILOT_EFFORTS,
                            partial=tiers is None or any("efforts" not in entry for entry in models))
    if routing.get("defaultTier"):
        result["auto_default_route"] = identifier(routing["defaultTier"], "Auto routing preference")
    if tiers is not None:
        result["fusion_tiers"] = []
        result["disabled_fusion_tiers"] = []
        for tier in tiers:
            name = tier.get("fusionTier")
            if name not in FUSION_TIERS:
                continue
            status = tier.get("status", {})
            if status.get("enabled") is False:
                result["disabled_fusion_tiers"].append(name)
            elif status.get("enabled") is True and status.get("pickerVisible") is not False:
                result["fusion_tiers"].append(name)
    return result


def copilot_command(model, effort, native_sandbox):
    command = ["--model", model, "--no-auto-update", "--no-bash-env", "--no-color",
               "--no-custom-instructions", "--disable-builtin-mcps", "--disable-mcp-server=computer-use",
               "--sync-session=off", "--log-level=none", "--available-tools=bash",
               f"--secret-env-vars={LOGIN_TOKEN}"]
    if native_sandbox:
        command.extend(("--sandbox", "--disallow-temp-dir"))
    try:
        validate_effort("copilot", model, effort)
    except ValueError as error:
        raise WorkflowError(str(error)) from error
    if effort is not None:
        option = "--fusion-tier" if model.lower() == "fusion" else "--reasoning-effort"
        command.extend((option, effort))
    return command


def policy_command(command, env, host_mode, private_paths, policy_directory):
    if host_mode:
        options = {"policy_directory": policy_directory} if policy_directory is not None else {}
        return host_copilot_command(command, env, private_paths, **options)
    if policy_directory is not None:
        return sandbox_policy_command(command, env, policy_directory)
    return command


def run_copilot(workspace, instruction, model, run_dir, lease, *, policy, private_paths, environment, token,
                role, host_mode=False, effort=None, on_launch=None, continuation=None, save_correction=None,
                save_corrected_response=None, session_root=None, session_id=None, history=None,
                budget=None, resume_saved=False):
    return _run_copilot(workspace, instruction, model, run_dir, lease, policy=policy, private_paths=private_paths,
                        environment=environment, token=token, schema=result_schema(role),
                        host_mode=host_mode, role=role, effort=effort, on_launch=on_launch,
                        continuation=continuation, save_correction=save_correction,
                        save_corrected_response=save_corrected_response, session_root=session_root,
                        session_id=session_id, history=history, resume_saved=resume_saved,
                        budget=budget or WorkerBudget(*worker_limits()))


def _run_copilot(workspace, instruction, model, run_dir, lease, *, policy, private_paths, environment, token,
                 schema, budget, host_mode, role=None, effort=None, on_launch=None, wait_for_startup=False,
                 continuation=None, save_correction=None, save_corrected_response=None, session_root=None,
                 session_id=None, history=None, resume_saved=False, policy_home=None, require_policy_binding=False,
                 verify_selection=False):
    unsafe = policy is None
    native_sandbox = not unsafe and not host_mode
    policy_directory = None if unsafe else project_policy_directory(
        host_mode, home=policy_home, required=require_policy_binding)
    if unsafe:
        require_unsafe_host_mode()
    # Hermes can put both the run directory and TMPDIR under masked deployment paths.
    # Use Linux's system temporary directory for the host-mode CLI home.
    session_id = UUID(continuation["session_id"]) if continuation is not None else session_id or uuid4()
    private = copilot_session_path(session_id, host_mode, session_root or run_dir)
    retained = continuation is not None and not resume_saved
    with ExitStack() as cleanup:
        if not retained:
            private.mkdir(mode=0o700)

        def remove_session():
            if not retained:
                shutil.rmtree(private)

        cleanup.callback(remove_session)
        cwd, config, env, probe_env, sandbox_policy_path = prepare_copilot_home(
            private, workspace, policy, private_paths, environment, token, native_sandbox, policy_directory,
            retained=retained)
        events = session_events(config, session_id)
        if resume_saved:
            if (saved := read_history(history, session_id)) is None:
                raise WorkflowError("The timed-out Copilot session has no valid saved conversation")
            events.parent.mkdir(parents=True, mode=0o700)
            write_history(events, saved)
        binary = None
        secrets_to_redact = credential_values(env)
        prompt = (
            f"Return only one JSON object matching this schema:\n{json.dumps(schema)}\n\n"
            f"{instruction}\n\nUse {shlex.quote(str(workspace))} as the shell working directory "
            "for card work. Read repository instructions there."
        )
        observation = CopilotObservation(run_dir, secrets_to_redact, prompt, instruction) if role else None
        command = copilot_command(model, effort, native_sandbox)
        command.extend(("--silent", "--stream=off", "--no-ask-user"))
        if not native_sandbox:
            command.append("--output-format=json")
        log = run_dir / "copilot.log"

        def write_diagnostics(errors, *, correction):
            diagnostics = redact(errors.decode("utf-8", errors="replace"), secrets_to_redact)
            with log.open("a" if correction else "w", encoding="utf-8") as file:
                file.write(diagnostics)
            return diagnostics

        def turn(message, *, correction=False):
            nonlocal binary, on_launch
            turn_env = env
            options = ["--allow-tool=shell"]
            if correction:
                options = [f"--resume={session_id}", "--deny-tool=shell"]
                turn_env = {
                    **isolated_environment(env, github=False),
                    **{key: env[key] for key in ("HOME", "COPILOT_HOME", "COPILOT_CACHE_HOME", LOGIN_TOKEN) if key in env},
                }
            elif role or verify_selection:
                options.append(f"--resume={session_id}" if resume_saved else f"--session-id={session_id}")
            if not native_sandbox and not correction:
                options.extend(("--allow-all-paths", "--allow-all-urls"))
            budget.starting()
            offset = events.stat().st_size if events.exists() else 0
            with ExitStack() as running:
                # The CLI version probe also starts the provider binary.
                with admit_startup(wait_until=time.monotonic() + budget.remaining()
                                   if correction or wait_for_startup else None):
                    budget.remaining()
                    if binary is None:
                        binary = check_cli(probe_env, token, native_sandbox=native_sandbox,
                                           network_enabled=native_sandbox and policy["network"]["enabled"],
                                           sandbox_policy_path=sandbox_policy_path, budget=budget)
                    elif native_sandbox:
                        require_managed_sandbox(sandbox_policy_path)
                    launch = policy_command([binary, *command, *options, "--prompt", message],
                                            turn_env, host_mode, private_paths, policy_directory)
                    process = running.enter_context(subprocess.Popen(
                        launch, cwd=cwd, env=turn_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE, start_new_session=True, pass_fds=(lease.fileno(),),
                    ))
                    running.callback(stop_copilot, process)
                wrapped = launch[0] == "/usr/bin/sudo"
                progress = TurnProgress(budget, ProcessActivity(process.pid, skip_depth=int(wrapped)))
                if on_launch is not None:
                    on_launch()
                    on_launch = None
                errors = b""
                try:
                    while True:
                        try:
                            raw, errors = process.communicate(timeout=budget.remaining(1))
                        except subprocess.TimeoutExpired as pending:
                            errors = pending.stderr or b""
                            offset = copilot_events(events, offset, budget, progress, observation, correction=correction)
                            if observation is not None:
                                observation.flush()
                            progress.sample()
                        else:
                            budget.remaining()
                            break
                except WorkerDeadline:
                    write_diagnostics(errors, correction=correction)
                    raise
            if observation is not None:
                # A short turn can write its entire journal before the first live poll.
                copilot_events(events, offset, None, None, observation, correction=correction)
                observation.finish()
            raw = raw.strip()
            diagnostics = write_diagnostics(errors, correction=correction)
            combined = diagnostics + "\n" + raw.decode("utf-8", errors="replace")
            if SANDBOX_ERROR.search(diagnostics) or process.returncode and SANDBOX_ERROR.search(combined):
                raise WorkflowError(f"GitHub Copilot CLI could not establish managed isolation. See {log}")
            if process.returncode:
                if (host_mode or policy_directory is not None) and re.search(
                        r"(?m)^(sudo|unshare|mount|setpriv):", diagnostics):
                    raise WorkflowError("Copilot mount launch failed. Check noninteractive sudo, the private mount namespace "
                                        f"and privilege drop. See {log}")
                if re.search(r"authenticat|not logged in|sign.in|401", combined, re.IGNORECASE):
                    raise WorkflowError(f"GitHub Copilot CLI authentication failed. Check {LOGIN_TOKEN}. See {log}")
                raise WorkflowError(f"GitHub Copilot CLI exited with status {process.returncode}. See {log}")
            if verify_selection:
                verify_copilot_selection(read_history(events, session_id), model, effort)
            output = raw if native_sandbox else copilot_host_response(raw)
            return redact_result(output, secrets_to_redact)

        def preserve_correction(pending):
            nonlocal retained
            if save_correction is not None:
                retain_history(config, session_id, events, env)
                save_correction({"session_id": str(session_id), "pending": pending})
                retained = True

        try:
            raw = turn(prompt) if continuation is None else None
            if not role:
                return raw
            result = correct_result(raw, role, lambda message: turn(message, correction=True),
                                    pending=continuation["pending"] if continuation is not None else None,
                                    on_deferred=preserve_correction, on_corrected=save_corrected_response)
            retained = False
            return result
        except (WorkerDeadline, Cancelled):
            retained = False
            raise
        finally:
            if history is not None and not retained:
                retain_history(config, session_id, history, env)


def resume_copilot(workspace, model, run_dir, lease, *, policy, private_paths, environment, token, host_mode,
                   effort, session_id, history, on_join):
    saved = read_history(history, session_id)
    if saved is None:
        raise WorkflowError("The saved Copilot conversation is missing or invalid")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise WorkflowError("Copilot takeover requires an interactive terminal")
    unsafe = policy is None
    native_sandbox = not unsafe and not host_mode
    policy_directory = None if unsafe else project_policy_directory(host_mode)
    if unsafe:
        require_unsafe_host_mode()
    with tempfile.TemporaryDirectory(prefix="copilot-operator-", dir="/tmp" if host_mode else run_dir) as temporary:
        cwd, config, env, probe_env, sandbox_policy_path = prepare_copilot_home(
            Path(temporary).resolve(), workspace, policy, private_paths, environment, token,
            native_sandbox, policy_directory, interactive=True)
        write_history(session_events(config, session_id), saved)

        def disconnected(number, _frame):
            raise InterruptedError(number)

        with terminal_signal_handlers(disconnected):
            with ExitStack() as running:
                try:
                    with admit_startup(wait_until=time.monotonic() + 15):
                        binary = check_cli(probe_env, token, native_sandbox=native_sandbox,
                                           network_enabled=native_sandbox and policy["network"]["enabled"],
                                           sandbox_policy_path=sandbox_policy_path)
                        command = [binary, *copilot_command(model, effort, native_sandbox),
                                   f"--resume={session_id}", "--mode=interactive", "--allow-tool=shell"]
                        command = policy_command(command, env, host_mode, private_paths, policy_directory)
                        on_join()
                        print(f"Copilot workspace {workspace}. Use it as the shell working directory. "
                              "Record decisions in the linked issue or PR and requeue the card after exit.", flush=True)
                        process = running.enter_context(
                            subprocess.Popen(command, cwd=cwd, env=env, pass_fds=(lease.fileno(),)))
                except HostResourcePressure as error:
                    raise WorkflowError(f"Copilot takeover deferred by host resource pressure: {error}") from error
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


def verify_copilot_selection(history, model, effort):
    """Check the CLI's session-start receipt for an explicitly requested effort or tier."""
    data = history[0]["data"] if history else {}
    if model.lower() == "fusion":
        expected = FUSION_ROUTING[effort]
        selected = data.get("autoTier", data.get("autoTierIdCompat"))
        if selected != expected or data.get("autoTierIdCompat", expected) != expected:
            raise WorkflowError("Copilot preflight could not verify the selected Fusion routing tier. "
                                "Check that the CLI and account support this tier.")
    elif data.get("selectedModel") != model or data.get("reasoningEffort") != effort:
        raise WorkflowError("Copilot preflight could not verify the selected model and reasoning effort. "
                            "Check the account's model access and supported levels.")


def preflight_copilot(model, *, policy, private_paths, environment, token, host_mode=False,
                      require_policy_binding=False, effort=None):
    """Check a model request and a shell invocation in the selected managed mode."""
    require_copilot_token(token)
    home = environment.get("HERMES_KANBAN_HOME")
    # Host mode masks deployment paths, which can include the inherited TMPDIR.
    with tempfile.TemporaryDirectory(prefix="hermes-copilot-check-", dir="/tmp" if host_mode else None) as directory:
        run_dir = Path(directory).resolve()
        workspace = run_dir / "workspace"
        workspace.mkdir()
        challenge = secrets.token_hex(16)
        challenge_path = workspace / "challenge"
        challenge_path.write_text(challenge, encoding="utf-8")
        instruction = (
            'Use the shell tool to run exactly this command: '
            'test -z "${COPILOT_GITHUB_TOKEN+x}" && '
            + ('test "$(id -u)" -ne 0 && test ! -e /proc/self/environ && ' if host_mode else '')
            + f"cat -- {shlex.quote(str(challenge_path))}\n"
            'Return the command output as the value of "challenge" in your JSON response.'
        )
        schema = {"type": "object", "properties": {"challenge": {"type": "string"}},
                  "required": ["challenge"], "additionalProperties": False}
        # Preflight uses synthetic input and the model credential only.
        with tempfile.TemporaryFile(dir=run_dir) as lease:
            try:
                raw = _run_copilot(workspace, instruction, model, run_dir, lease, policy=policy,
                                   private_paths=private_paths, environment=isolated_environment(environment, github=False),
                                   token=token, schema=schema, budget=WorkerBudget(90, 90),
                                   host_mode=host_mode, effort=effort, wait_for_startup=True, policy_home=Path(home) if home else None,
                                   require_policy_binding=require_policy_binding, verify_selection=effort is not None)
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
