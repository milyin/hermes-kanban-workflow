import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codex_session import server_command
from codex_runner import take_network_proxy_override


class NetworkProxyTest(unittest.TestCase):
    def test_override_applies_only_to_next_launch(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "network-proxy.next.json"
            path.write_text('"off"')
            self.assertEqual(take_network_proxy_override(path), "off")
            self.assertFalse(path.exists())
            self.assertEqual(take_network_proxy_override(path), "inherit")

    def test_server_uses_only_feature_flag(self):
        endpoint = Path("/private/app.sock")
        base = ["codex", "app-server", "--listen", "unix:///private/app.sock"]
        self.assertEqual(server_command(endpoint, "inherit"), base)
        self.assertEqual(server_command(endpoint, "on"), base + ["--enable", "network_proxy"])
        self.assertEqual(server_command(endpoint, "off"), base + ["--disable", "network_proxy"])
        with self.assertRaises(ValueError):
            server_command(endpoint, "--danger-full-access")
