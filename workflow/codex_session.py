"""Codex app-server lifecycle and JSON-RPC over a private Unix socket."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

from websockets.exceptions import ConnectionClosed, WebSocketException
from websockets.sync.client import unix_connect

from github_signature import SIGNING_POLICY, model_id, signature_line


class WorkflowError(Exception):
    pass


class Cancelled(WorkflowError):
    pass


class RpcTimeout(WorkflowError):
    pass


MODEL_REJECTION = re.compile(
    r"\b(?:model_not_found|unsupported_model|invalid_model)\b"
    r"|\b(?:unknown|unsupported|invalid|unrecognized) model\b"
    r"|\bmodel\b[^\n]{0,100}\b(?:not supported|not available|unavailable|not found|does not exist"
    r"|do not have access|does not have access)\b",
    re.IGNORECASE,
)


def is_model_rejection(error):
    info = error.get("codexErrorInfo")
    data = error.get("data")
    if info is None and isinstance(data, dict):
        info = data.get("codexErrorInfo") or data.get("code")
    if info in ("modelNotFound", "model_not_found", "unsupported_model", "invalid_model"):
        return True
    # Older or synchronous errors can carry only a message.
    return (
        info in (None, "badRequest", "other")
        and MODEL_REJECTION.search(error.get("message") or "") is not None
    )


class RpcError(WorkflowError):
    def __init__(self, method, error):
        self.method = method
        self.code = error.get("code")
        self.message = error.get("message", "Codex error")
        self.model_rejected = (
            method in ("thread/start", "thread/resume", "turn/start", "turn/completed")
            and is_model_rejection(error)
        )
        super().__init__(f"{method}: {self.message}")


REPORT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "status": {"type": "string", "enum": ["ready", "blocked"]},
        "summary": {"type": "string"},
        "verification": {"type": "string"},
        "pr_url": {"type": ["string", "null"]},
        "verification_checkout": {"type": ["string", "null"]},
        "pull_requests": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "component": {"type": "string"},
                    "pr_url": {"type": ["string", "null"]},
                    "verification_checkout": {"type": ["string", "null"]},
                },
                "required": ["component", "pr_url", "verification_checkout"],
            },
        },
        "artifacts": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["status", "summary", "verification", "pr_url", "verification_checkout", "pull_requests", "artifacts"],
}


LINK_REPORT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **{key: REPORT_SCHEMA["properties"][key] for key in ("status", "summary", "verification", "artifacts")},
        "pull_requests": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["status", "summary", "verification", "pull_requests", "artifacts"],
}


UNATTENDED_INSTRUCTIONS = (
    "Work unattended on turns delegated by the workflow. Proceed with reasonable, reversible "
    "assumptions and record the ones that affect the outcome. Complete the turn without asking questions, "
    "requesting confirmation, or waiting for a reply. If an essential decision, approval, or missing fact "
    "prevents safe progress, finish with status blocked and put the specific question or action needed "
    "in the result field defined by the turn. The workflow will handle it on the card. When the operator joins and starts an "
    "interactive turn, respond to them normally."
)

PUBLICATION_INSTRUCTIONS = UNATTENDED_INSTRUCTIONS + "\n\n" + SIGNING_POLICY


class CodexClient:
    def __init__(self, connection):
        self.connection = connection
        self.output_schema = REPORT_SCHEMA
        self.request_id = 0
        self.thread_id = None
        self.active = set()
        self.completed = {}
        self.messages = {}
        self.tools = {}

    def send(self, message):
        self.connection.send(json.dumps(message))

    def receive(self, timeout):
        message = json.loads(self.connection.recv(timeout=timeout))
        method = message.get("method")
        params = message.get("params") or {}
        if method and "id" in message:
            decisions = {
                "item/commandExecution/requestApproval": {"decision": "decline"},
                "item/fileChange/requestApproval": {"decision": "decline"},
                "item/permissions/requestApproval": {"permissions": {}, "scope": "turn"},
            }
            reply = {"id": message["id"]}
            if method in decisions:
                reply["result"] = decisions[method]
            elif (method == "item/tool/call" and params.get("threadId") == self.thread_id
                  and params.get("namespace") is None and params.get("tool") in self.tools):
                _, run = self.tools[params["tool"]]
                try:
                    value = run(params.get("arguments"))
                    success = True
                except (WorkflowError, OSError, ValueError, WebSocketException) as error:
                    value, success = {"error": str(error)}, False
                reply["result"] = {"success": success, "contentItems": [
                    {"type": "inputText", "text": json.dumps(value, ensure_ascii=False)},
                ]}
            else:
                reply["error"] = {"code": -32601, "message": "Request unsupported in this worker"}
            self.send(reply)
        elif params.get("threadId") == self.thread_id:
            if method == "turn/started":
                self.active.add(params["turn"]["id"])
            elif method == "turn/completed":
                turn = params["turn"]
                self.active.discard(turn["id"])
                self.completed[turn["id"]] = turn
            elif method == "item/completed" and params["item"]["type"] == "agentMessage":
                item = params["item"]
                if item.get("phase") in (None, "final_answer"):
                    self.messages[params["turnId"]] = item["text"]
        return message

    def request(self, method, params, timeout=45, *, on_event=None):
        self.request_id += 1
        request_id = self.request_id
        self.send({"id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RpcTimeout(f"Codex did not respond to {method}")
            try:
                message = self.receive(remaining)
            except TimeoutError as exc:
                raise RpcTimeout(f"Codex did not respond to {method}") from exc
            if not message.get("method") and message.get("id") == request_id:
                if "error" in message:
                    raise RpcError(method, message["error"])
                return message["result"]
            if on_event is not None:
                on_event(message)

    def open_thread(self, workspace, model, *, permissions=None, sandbox=None,
                    developer_instructions=UNATTENDED_INSTRUCTIONS, timeout=45):
        params = {"cwd": str(workspace), "model": model, "approvalPolicy": "never",
                  "developerInstructions": developer_instructions}
        if permissions:
            params["permissions"] = permissions
        if sandbox:
            params["sandbox"] = sandbox
        if self.tools:
            params["dynamicTools"] = [spec for spec, _ in self.tools.values()]
        return self._bind_thread(self.request("thread/start", params, timeout=timeout))

    def resume_thread(self, thread_id, workspace, model, *, permissions=None, sandbox=None,
                      developer_instructions=UNATTENDED_INSTRUCTIONS, timeout=45):
        params = {"threadId": thread_id, "cwd": str(workspace), "model": model,
                  "approvalPolicy": "never", "developerInstructions": developer_instructions, "excludeTurns": True}
        if permissions:
            params["permissions"] = permissions
        if sandbox:
            params["sandbox"] = sandbox
        # Codex restores the saved tool definitions. This client supplies their current handlers.
        response = self.request("thread/resume", params, timeout=timeout)
        if response["thread"]["id"] != thread_id:
            raise WorkflowError("Codex did not resume the saved thread")
        return self._bind_thread(response)

    def _bind_thread(self, response):
        thread = response["thread"]
        self.thread_id = thread["id"]
        self.model = model_id(response.get("model"))
        self.reasoning_effort = model_id(response.get("reasoningEffort"))
        self.approval_policy = response.get("approvalPolicy")
        self.sandbox = (response.get("sandbox") or {}).get("type")
        self.permission_profile = (response.get("activePermissionProfile") or {}).get("id")
        if thread.get("status", {}).get("type") == "active":
            raise WorkflowError("The Codex thread already has an active turn")
        return self.thread_id

    def start_turn(self, workspace, model, instruction, *, effort=None, timeout=45, signing_profile=None):
        if signing_profile is not None:
            signature = signature_line(signing_profile, self.model or model, effort or self.reasoning_effort)
            instruction += f"\n\nGitHub attribution for this turn\n\n{signature}"
        params = {
            "threadId": self.thread_id,
            "model": model,
            "cwd": str(workspace),
            "input": [{"type": "text", "text": instruction}],
            "approvalPolicy": "never",
            "outputSchema": self.output_schema,
        }
        if effort is not None:
            params["effort"] = effort
        early_items = []
        def capture_item(event):
            if (event.get("method") in ("item/started", "item/completed")
                    and (event.get("params") or {}).get("threadId") == self.thread_id):
                early_items.append(event)

        turn = self.request("turn/start", params, timeout=timeout, on_event=capture_item)["turn"]
        self.turn_start_items = early_items
        if turn["id"] not in self.completed:
            self.active.add(turn["id"])
        return turn["id"]

    def settled(self, *, timeout=45):
        if self.active:
            return False
        thread = self.request("thread/read", {"threadId": self.thread_id}, timeout=timeout)["thread"]
        return not self.active and thread.get("status", {}).get("type") in ("idle", "systemError")

    def conversation(self, initial_turn):
        try:
            # Only user and agent messages are used below. Full items can include
            # several megabytes of command output for each turn.
            recent = self.request("thread/turns/list", {
                "threadId": self.thread_id, "limit": 12, "itemsView": "summary",
            })["data"]
            turns = list(reversed(recent))
        except RpcError as exc:
            if exc.code != -32601 and not re.search(r"not (?:yet )?supported|unknown field.*itemsView|unsupported",
                                                     exc.message, re.IGNORECASE):
                raise
            return "Codex does not support bounded history summaries. Inspect the saved Codex session for operator decisions."
        first = next((index for index, turn in enumerate(turns) if turn["id"] == initial_turn), 0)
        exchange = []
        for turn in turns[first:]:
            skip_worker_input = turn["id"] == initial_turn
            for item in turn.get("items", []):
                if item["type"] == "userMessage":
                    if skip_worker_input:
                        skip_worker_input = False
                        continue
                    parts = [part["text"] for part in item["content"] if part["type"] == "text"]
                    if parts:
                        exchange.append("User: " + "\n".join(parts))
                elif item["type"] == "agentMessage" and item.get("phase") in (None, "final_answer"):
                    exchange.append("Codex: " + item["text"])
        return "\n".join(exchange)[-9000:]


SHUTDOWN_GRACE = 5


def daemon_socket_root():
    return Path("/tmp").resolve() / f"codex-daemon-{os.geteuid()}"


def signal_group(group, signum):
    try:
        os.killpg(group, signum)
    except ProcessLookupError:
        return False
    return True


def server_command(endpoint, network_proxy, config_overrides=()):
    args = ["codex", "app-server", "--listen", f"unix://{endpoint}"]
    for override in config_overrides:
        args.extend(("-c", override))
    if network_proxy == "inherit":
        return args
    if network_proxy not in ("on", "off"):
        raise ValueError("Invalid managed network proxy setting")
    return args + ["--enable" if network_proxy == "on" else "--disable", "network_proxy"]


def supervise_server(control_fd, endpoint, network_proxy="inherit", *config_overrides):
    """Own the Codex process group until the launcher closes its lifetime pipe."""
    if (endpoint.name != "app.sock" or endpoint.parent.parent != daemon_socket_root()
            or not endpoint.parent.name.startswith("hermes-kanban-")):
        raise WorkflowError("Expected a private workflow socket path")
    with os.fdopen(control_fd, "rb", buffering=0) as control:
        try:
            server = subprocess.Popen(
                server_command(endpoint, network_proxy, config_overrides),
                start_new_session=True,
            )
            while server.poll() is None:
                if select.select([control], [], [], 0.25)[0]:
                    break  # The sole writer closed the pipe or its process died.

            if signal_group(server.pid, signal.SIGTERM):
                deadline = time.monotonic() + SHUTDOWN_GRACE
                while time.monotonic() < deadline:
                    server.poll()  # Reap the group leader once it leaves.
                    if not signal_group(server.pid, 0):
                        break
                    time.sleep(0.05)
                else:
                    signal_group(server.pid, signal.SIGKILL)
            return server.wait()
        finally:
            shutil.rmtree(endpoint.parent, ignore_errors=True)


def stop_server(supervisor, control, client, cancel):
    try:
        if cancel and client and supervisor.poll() is None:
            for turn in tuple(client.active):
                try:
                    client.request("turn/interrupt", {"threadId": client.thread_id, "turnId": turn}, timeout=4)
                except (WorkflowError, WebSocketException, OSError):
                    break
    finally:
        control.close()
        try:
            supervisor.wait(timeout=SHUTDOWN_GRACE + 5)
        except subprocess.TimeoutExpired as exc:
            raise WorkflowError("Codex is still shutting down. Its supervisor is retaining the card lock") from exc


@contextmanager
def supervised_server(endpoint, workspace, environment, log, lease_fd, network_proxy="inherit", config_overrides=()):
    control_fd, launcher_fd = os.pipe()
    with os.fdopen(launcher_fd, "wb") as control:
        try:
            # The inherited run lease prevents a retry from starting during cleanup.
            supervisor = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), str(control_fd), str(endpoint), network_proxy,
                 *config_overrides],
                cwd=workspace, env=environment, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                start_new_session=True, pass_fds=(control_fd, lease_fd),
            )
        finally:
            os.close(control_fd)
        yield supervisor, control


@contextmanager
def app_server(workspace, environment, log_path, *, lease_fd, network_proxy="inherit", config_overrides=(),
               startup_timeout=None):
    # Codex masks this reserved host directory from its own sandboxed commands.
    socket_root = daemon_socket_root()
    socket_root.mkdir(mode=0o700, exist_ok=True)
    info = socket_root.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.geteuid():
        raise WorkflowError("Run the workflow on the Hermes host. Codex's private socket directory is unavailable here")
    with tempfile.TemporaryDirectory(prefix="hermes-kanban-", dir=socket_root) as directory:
        endpoint = Path(directory) / "app.sock"
        with log_path.open("ab") as log, supervised_server(
            endpoint, workspace, environment, log, lease_fd, network_proxy, config_overrides,
        ) as (supervisor, control):
            client = None
            completed = False
            try:
                deadline = time.monotonic() + 25
                while True:
                    connect_timeout = startup_timeout(1) if startup_timeout else 1
                    if supervisor.poll() is not None:
                        raise WorkflowError(f"Codex app server exited during startup. See {log_path}")
                    try:
                        # Saved turns and tool output can exceed the 1 MiB WebSocket default.
                        connection = unix_connect(
                            str(endpoint), open_timeout=connect_timeout, close_timeout=1, proxy=None,
                            max_size=16 * 1024 * 1024,
                        )
                        break
                    except (OSError, TimeoutError, WebSocketException) as exc:
                        if startup_timeout:
                            startup_timeout(1)
                        if time.monotonic() >= deadline:
                            raise RpcTimeout(f"Codex socket did not become ready. See {log_path}") from exc
                        time.sleep(0.15)
                client = CodexClient(connection)
                client.provider_pid = supervisor.pid
                client.request("initialize", {
                    "clientInfo": {"name": "hermes-kanban-workflow", "version": "1.0.0"},
                    "capabilities": {"experimentalApi": True},
                }, timeout=startup_timeout(45) if startup_timeout else 45)
                client.send({"method": "initialized"})
                yield client, endpoint
                completed = True
            except ConnectionClosed as exc:
                raise WorkflowError(f"The Codex connection closed unexpectedly: {exc}. See {log_path}") from exc
            finally:
                handlers = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGTERM, signal.SIGINT)}
                try:
                    stop_server(supervisor, control, client, cancel=not completed)
                finally:
                    if client:
                        client.connection.close()
                    for sig, handler in handlers.items():
                        signal.signal(sig, handler)


def read_report(message, *, links_only=False):
    try:
        report = json.loads(message)
        optional = set() if links_only else {"verification_checkout", "pull_requests"}
        schema = LINK_REPORT_SCHEMA if links_only else REPORT_SCHEMA
        required = set(schema["required"])
        if not isinstance(report, dict) or not required - optional <= set(report) <= required:
            return None
        if report["status"] not in ("ready", "blocked"):
            return None
        if not isinstance(report["summary"], str) or not report["summary"].strip():
            return None
        if not isinstance(report["verification"], str):
            return None
        if not isinstance(report["artifacts"], list) or not all(isinstance(path, str) for path in report["artifacts"]):
            return None
        if links_only:
            urls = report["pull_requests"]
            if not isinstance(urls, list) or not all(isinstance(url, str) and url.strip() for url in urls):
                return None
            return report
        if report["pr_url"] is not None and not isinstance(report["pr_url"], str):
            return None
        checkout = report.get("verification_checkout")
        if checkout is not None and (not isinstance(checkout, str) or not checkout.strip()):
            return None
        requests = report.get("pull_requests", [])
        if not isinstance(requests, list):
            return None
        names = set()
        for item in requests:
            if (not isinstance(item, dict) or set(item) != {"component", "pr_url", "verification_checkout"}
                    or not isinstance(item["component"], str) or not item["component"].strip()
                    or item["component"] in names
                    or any(item[key] is not None and (not isinstance(item[key], str) or not item[key].strip())
                           for key in ("pr_url", "verification_checkout"))):
                return None
            names.add(item["component"])
        return report
    except (TypeError, ValueError, KeyError):
        return None


if __name__ == "__main__":
    sys.exit(supervise_server(int(sys.argv[1]), Path(sys.argv[2]), *sys.argv[3:]))
