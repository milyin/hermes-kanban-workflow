import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codex_session import CodexClient, RpcError, UNATTENDED_INSTRUCTIONS


class HandoffHistoryTest(unittest.TestCase):
    def setUp(self):
        self.client = CodexClient(None)
        self.client.thread_id = "thread"

    def test_open_thread_sets_the_unattended_instructions_and_permissions(self):
        with patch.object(self.client, "request", return_value={"thread": {"id": "new-thread"}}) as request:
            self.assertEqual("new-thread", self.client.open_thread(Path("/work"), "worker-model", permissions="sandbox"))
        request.assert_called_once_with("thread/start", {
            "cwd": "/work", "model": "worker-model", "approvalPolicy": "never", "permissions": "sandbox",
            "developerInstructions": UNATTENDED_INSTRUCTIONS,
        }, timeout=45)

    def test_resume_applies_the_unattended_instructions_to_the_saved_thread(self):
        response = {"thread": {"id": "thread"}, "activePermissionProfile": {"id": "sandbox"},
                    "approvalPolicy": "never"}
        instructions = UNATTENDED_INSTRUCTIONS + "\n\nSign GitHub publications."
        with patch.object(self.client, "request", return_value=response) as request:
            self.assertEqual("thread", self.client.resume_thread("thread", Path("/work"), "worker-model",
                                                                 permissions="sandbox",
                                                                 developer_instructions=instructions))
        request.assert_called_once_with("thread/resume", {
            "threadId": "thread", "cwd": "/work", "model": "worker-model", "approvalPolicy": "never",
            "permissions": "sandbox", "developerInstructions": instructions, "excludeTurns": True,
        }, timeout=45)
        self.assertEqual("sandbox", self.client.permission_profile)
        self.assertEqual("never", self.client.approval_policy)

    def test_host_mode_and_reasoning_effort_are_explicit_rpc_options(self):
        reply = {"thread": {"id": "thread"}, "sandbox": {"type": "dangerFullAccess"}}
        with patch.object(self.client, "request", side_effect=[reply, {"turn": {"id": "turn"}}]) as request:
            self.client.open_thread(Path("/work"), "worker-model", sandbox="danger-full-access")
            self.client.start_turn(Path("/work"), "worker-model", "Synthetic", effort="high")
        self.assertEqual(self.client.sandbox, "dangerFullAccess")
        self.assertEqual(request.call_args_list[0].args[1]["sandbox"], "danger-full-access")
        self.assertNotIn("permissions", request.call_args_list[0].args[1])
        self.assertEqual(request.call_args_list[1].args[1]["effort"], "high")

    def test_publication_signature_uses_resolved_model_and_effort(self):
        response = {"thread": {"id": "thread"}, "model": "gpt-6.2-sol", "reasoningEffort": "xhigh"}
        cases = (
            ("thread/start", response, None, "gpt-6.2-sol, xHigh"),
            ("thread/resume", response, "high", "gpt-6.2-sol, high"),
            ("thread/resume", {"thread": {"id": "thread"}}, None, "selected-model"),
        )
        for method, reply, effort, expected in cases:
            with self.subTest(method=method, effort=effort):
                with patch.object(self.client, "request", side_effect=[reply, {"turn": {"id": "turn"}}]) as request:
                    workspace = Path("/work")
                    if method == "thread/start":
                        self.client.open_thread(workspace, "selected-model")
                    else:
                        self.client.resume_thread("thread", workspace, "selected-model")
                    self.client.start_turn(workspace, "selected-model", "Synthetic", effort=effort,
                                           signing_profile="developer")
                params = request.call_args_list[1].args[1]
                self.assertEqual(effort, params.get("effort"))
                self.assertTrue(params["input"][0]["text"].endswith(f"Profile: developer · Model: {expected}"))

    def test_dynamic_tool_calls_are_routed_to_the_current_codex_thread(self):
        tool = {"type": "function", "name": "github_app_publish", "description": "Publish drafts", "inputSchema": {}}
        callback = Mock(return_value={"pull_requests": ["https://github.com/example/client/pull/7"]})
        self.client.tools[tool["name"]] = (tool, callback)
        with patch.object(self.client, "request", return_value={"thread": {"id": "new-thread"}}) as request:
            self.client.open_thread(Path("/work"), "worker-model")
        self.assertEqual([tool], request.call_args.args[1]["dynamicTools"])
        message = {"jsonrpc": "2.0", "id": "call", "method": "item/tool/call",
                   "params": {"threadId": "new-thread", "tool": tool["name"], "arguments": {"summary": "Tested"}}}
        self.client.connection = Mock()
        self.client.connection.recv.return_value = json.dumps(message)
        self.client.receive(1)
        callback.assert_called_once_with({"summary": "Tested"})
        result = json.loads(self.client.connection.send.call_args.args[0])["result"]
        self.assertTrue(result["success"])
        self.assertIn("https://github.com/example/client/pull/7", result["contentItems"][0]["text"])
        message["params"]["threadId"] = "unrelated-thread"
        self.client.connection.recv.return_value = json.dumps(message)
        self.client.receive(1)
        self.assertEqual(1, callback.call_count)
        self.assertIn("error", json.loads(self.client.connection.send.call_args.args[0]))

    def test_handoff_requests_chat_summary_not_tool_output(self):
        initial = {"id": "initial", "items": [{"type": "userMessage", "content": [
            {"type": "text", "text": "internal worker instructions"}]}]}
        operator = {"id": "later", "items": [
            {"type": "userMessage", "content": [{"type": "text", "text": "Operator steer"}]},
            {"type": "agentMessage", "phase": "final_answer", "text": "Worker result"},
        ]}
        with patch.object(self.client, "request", return_value={"data": [operator, initial]}) as request:
            transcript = self.client.conversation("initial")
        request.assert_called_once_with("thread/turns/list", {
            "threadId": "thread", "limit": 12, "itemsView": "summary"})
        self.assertEqual(transcript, "User: Operator steer\nCodex: Worker result")

    def test_unsupported_summary_does_not_fetch_unbounded_history(self):
        failure = RpcError("thread/turns/list", {"code": -32602, "message": "list_turns is not supported"})
        with patch.object(self.client, "request", side_effect=failure) as request:
            transcript = self.client.conversation("initial")
        request.assert_called_once()
        self.assertIn("Inspect the saved Codex session", transcript)


if __name__ == "__main__":
    unittest.main()
