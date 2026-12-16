"""Model and effort discovery shared by worker setup and the Workflow dashboard."""

from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import stat
import subprocess
import tempfile
import time

from runtime_packages import check_parents, read_file, write_atomic


FUSION_ROUTING = {"standard": "balance", "high": "hydrafusion", "max": "hydrafusion-max"}
FUSION_TIERS = tuple(FUSION_ROUTING)
COPILOT_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
NATIVE_EFFORTS = (*COPILOT_EFFORTS, "ultra")
CATALOG_TTL = 3600
RETRY_AFTER = 60


def identifier(value, label="Model", *, limit=200):
    if (not isinstance(value, str) or not 1 <= len(value) <= limit or value.startswith("-")
            or any(char.isspace() or not char.isprintable() for char in value)):
        raise ValueError(f"{label} must be a single identifier of at most {limit} characters")
    return value


class IncompatibleChoice(ValueError):
    """A message safe to display because it describes an operator's current input."""


def validate_effort(agent, model, effort, catalog=None):
    if effort is None:
        return
    if not isinstance(effort, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", effort):
        raise IncompatibleChoice("Effort must be a single level identifier of at most 64 characters.")
    if agent == "copilot":
        if model and model.lower() == "auto":
            raise IncompatibleChoice("Copilot Auto requires the default effort. Select a concrete model for explicit "
                                     "reasoning effort, or select Fusion for a routing tier.")
        if model and model.lower() == "fusion":
            if effort not in FUSION_TIERS:
                raise IncompatibleChoice("Copilot Fusion requires standard, high or max. Clear effort to use its default tier.")
            if catalog and catalog["status"] in ("current", "partial") and effort in catalog.get("disabled_fusion_tiers", ()):
                raise IncompatibleChoice("This Copilot account reports that the selected Fusion tier is disabled. "
                                         "Select an enabled tier or clear effort.")
        elif effort not in COPILOT_EFFORTS:
            raise IncompatibleChoice("Copilot reasoning effort must be one of " + ", ".join(COPILOT_EFFORTS) + ".")
    if catalog and catalog["status"] in ("current", "partial"):
        match = next((entry for entry in catalog["models"] if entry["id"] == model), {})
        supported = match.get("efforts")
        if supported is not None and effort not in supported:
            options = ", ".join(supported)
            raise IncompatibleChoice(
                f"Choose a supported level ({options}) or clear effort." if options
                else "This model reports no explicit effort levels. Clear effort or choose another model.")


def catalog_result(models=(), *, syntax=(), partial=False):
    return {"status": "partial" if partial else "current", "models": list(models), "effort_syntax": list(syntax)}


def model_entry(model, *, efforts=None, default=None, recommended=False):
    model = identifier(model)
    if efforts is not None:
        if not isinstance(efforts, list):
            raise ValueError("Invalid effort list")
        efforts = [identifier(item, "Effort", limit=64) for item in efforts]
    result = {"id": model}
    if efforts is not None:
        result["efforts"] = efforts
    if default is not None:
        result["default_effort"] = identifier(default, "Effort", limit=64)
    if recommended:
        result["recommended"] = True
    return result


@contextmanager
def stdio_rpc(command, env, cwd, *, framed=False):
    """Use the providers' bounded, read-only RPC sessions."""
    with subprocess.Popen(command, env=env, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, bufsize=0, start_new_session=True) as process, \
            selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + 8
        pending = bytearray()
        sequence = 0

        def send(method, params, *, notify=False):
            nonlocal sequence
            sequence += 1
            message = {"jsonrpc": "2.0", "method": method, "params": params}
            if not notify:
                message["id"] = sequence
            data = json.dumps(message).encode()
            if framed:
                data = f"Content-Length: {len(data)}\r\n\r\n".encode() + data
            else:
                data += b"\n"
            process.stdin.write(data)
            if notify:
                return None
            while True:
                separator = b"\r\n\r\n" if framed else b"\n"
                end = pending.find(separator)
                if end >= 0:
                    start = end + len(separator)
                    if framed:
                        header = bytes(pending[:end]).split(b"\r\n")[0]
                        size = int(header.removeprefix(b"Content-Length: "))
                        if not 0 < size <= 4_000_000:
                            raise ValueError("Invalid model catalog response size")
                    else:
                        size, start = end, 0
                    if start + size <= len(pending):
                        payload = pending[start:start + size]
                        del pending[:start + size + (not framed)]
                        if not payload.strip():
                            continue
                        response = json.loads(payload)
                        if not isinstance(response, dict) or response.get("id") != sequence or "method" in response:
                            continue
                        if "error" in response:
                            raise ValueError("Model tool rejected the discovery request")
                        return response["result"]
                remaining = deadline - time.monotonic()
                if remaining <= 0 or len(pending) > 4_000_000 or not selector.select(remaining):
                    raise ValueError("Model discovery timed out or exceeded its response limit")
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    raise ValueError("Model discovery process exited")
                pending.extend(chunk)

        try:
            yield send
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def fingerprint(path):
    try:
        details = path.stat()
        return (details.st_dev, details.st_ino, details.st_size, details.st_mtime_ns, details.st_ctime_ns)
    except FileNotFoundError:
        return None


def cached_catalog(home, key, discover):
    path = home / "kanban-workflow" / "model-catalogs" / (key + ".json")
    check_parents(home, path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_parents(home, path)
    fd = os.open(path.with_suffix(".lock"), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "wb") as lock:
        details = os.fstat(lock.fileno())
        if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
            raise ValueError("Invalid model catalog lock")
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            cached = json.loads(read_file(path)[0])
            result, attempted, failed = (cached[key] for key in ("result", "attempted", "failed"))
            if time.time() - attempted < (RETRY_AFTER if failed else CATALOG_TTL):
                return result
        except (OSError, ValueError, KeyError, TypeError):
            result = None
        try:
            result = discover()
            failed = False
        except (OSError, ValueError, subprocess.SubprocessError, AttributeError, KeyError, TypeError, RecursionError):
            result = {**result, "status": "stale"} if result and result["status"] != "unavailable" else unavailable()
            failed = True
        write_atomic(path, json.dumps({"result": result, "attempted": time.time(), "failed": failed}).encode(), 0o600)
        return result


def unavailable():
    return {"status": "unavailable", "models": [], "effort_syntax": []}


def discover_models(home, agent, env):
    """Check the executable every time, then serialize catalog refreshes by scope and version."""
    from codex_session import WorkflowError

    if agent not in ("codex", "copilot"):
        raise ValueError("Choose Codex or Copilot")
    try:
        binary = shutil.which(agent, path=env.get("PATH", os.defpath))
        if not binary:
            return unavailable()
        binary = Path(binary).absolute()
        if agent == "codex":
            from codex_runner import codex_catalog, codex_catalog_context

            scope, probe_env = codex_catalog_context(home, env)
            discovery, args = codex_catalog, ["--version"]
        else:
            from copilot_runner import copilot_catalog, copilot_catalog_context

            scope, probe_env = copilot_catalog_context(home, env)
            discovery, args = copilot_catalog, ["--no-auto-update", "--version"]
        # Never let either version probe load the checkout's project configuration.
        with tempfile.TemporaryDirectory(prefix="hermes-model-catalog-") as directory:
            if agent == "copilot":
                probe_env.update(HOME=directory, COPILOT_HOME=str(Path(directory) / "copilot"),
                                 COPILOT_CACHE_HOME=str(Path(directory) / "cache"))
            elif not Path(probe_env["CODEX_HOME"]).exists():
                probe_env["CODEX_HOME"] = directory
            probe = subprocess.run([binary, *args], cwd=directory, env=probe_env, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, timeout=3, check=True, text=True)
            version = re.search(r"\b\d+\.\d+\.\d+(?:[-+][\w.-]+)?\b", probe.stdout)
            if not version:
                return unavailable()
            key = sha256(json.dumps([1, agent, str(binary), str(binary.resolve()), fingerprint(binary),
                                     version[0], scope]).encode()).hexdigest()
            return cached_catalog(home, key, lambda: discovery(binary, probe_env, directory))
    except (OSError, ValueError, subprocess.SubprocessError, WorkflowError):
        return unavailable()


def worker_catalog(home, agent, env):
    result = discover_models(home, agent, env)
    if agent == "copilot":
        result = {**result, "effort_syntax": list(COPILOT_EFFORTS)}
        result.setdefault("fusion_tiers", list(FUSION_TIERS))
        models = [entry for entry in result["models"] if entry["id"] not in ("auto", "fusion")]
        result["models"] = [*models, model_entry("auto"), model_entry("fusion")]
    return result


def effort_summary(agent, model, effort):
    if agent == "copilot" and model and model.lower() == "fusion":
        return f"Fusion routing tier {effort}" if effort else "Fusion default routing tier"
    return f"requested reasoning effort {effort}" if effort else "default reasoning effort"
