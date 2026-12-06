import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codex_session import WorkflowError, server_command
from codex_runner import NEXT_NETWORK_PROXY, cmd_network_proxy, take_network_proxy_override


class NetworkProxyTest(unittest.TestCase):
    def test_override_applies_only_to_next_launch(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "network-proxy.next.json"
            path.write_text('"off"')
            self.assertEqual(take_network_proxy_override(path), "off")
            self.assertFalse(path.exists())
            self.assertEqual(take_network_proxy_override(path), "inherit")

    def test_managed_card_accepts_one_direct_network_override_before_dispatch(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {}, clear=True), \
                patch("codex_runner.card_dir", return_value=Path(folder)), \
                patch("codex_runner.read_card", return_value=({"status": "blocked"}, [])), \
                patch("codex_runner.worker_sandbox_policy", return_value={"project": True}), \
                patch("codex_runner.emit"):
            cmd_network_proxy(SimpleNamespace(card="t_a", mode="off"))
            pending = Path(folder) / NEXT_NETWORK_PROXY
            self.assertEqual(take_network_proxy_override(pending), "off")
            self.assertEqual(take_network_proxy_override(pending), "inherit")
            with self.assertRaisesRegex(WorkflowError, "Edit the project Codex sandbox settings"):
                cmd_network_proxy(SimpleNamespace(card="t_a", mode="on"))
            with patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_a"}):
                with self.assertRaisesRegex(WorkflowError, "outside a dispatched worker"):
                    cmd_network_proxy(SimpleNamespace(card="t_a", mode="off"))

    def test_server_uses_only_feature_flag(self):
        endpoint = Path("/private/app.sock")
        base = ["codex", "app-server", "--listen", "unix:///private/app.sock"]
        self.assertEqual(server_command(endpoint, "inherit"), base)
        self.assertEqual(server_command(endpoint, "on"), base + ["--enable", "network_proxy"])
        self.assertEqual(server_command(endpoint, "off"), base + ["--disable", "network_proxy"])
        with self.assertRaises(ValueError):
            server_command(endpoint, "--danger-full-access")
