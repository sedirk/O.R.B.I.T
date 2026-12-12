"""Local sockets and fake LAN adapters only. No hardware or network services."""
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "VISION"))
import web_gui as web
from lan_access import LanAccess, AccessConflict


LOCAL = "127.0.0.1"
HOST = "192.168.81.21"
CLIENT = "192.168.80.8"


class AccessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "policy.json"
        self.interfaces = Mock(return_value=[(HOST, 23), ("10.0.0.1", 28)])
        self.policy = self.create()

    def create(self, host="0.0.0.0"):
        return LanAccess((host, 8765), self.path, self.interfaces)

    def update(self, mode, ips=()):
        return self.policy.save({"mode": mode, "allowed_ips": list(ips),
                                 "revision": self.policy.revision}, LOCAL, LOCAL)

    def test_default_checks_actual_prefix_and_receiving_address(self):
        policy = self.policy
        self.assertTrue(policy.permits(LOCAL, LOCAL))
        self.assertTrue(policy.permits(CLIENT, HOST))
        self.assertTrue(policy.permits("10.0.0.14", "10.0.0.1"))
        for ip in ("192.168.82.1", "192.168.80.0", "192.168.81.255", "10.0.0.3", "203.0.113.20"):
            self.assertFalse(policy.permits(ip, HOST))
        self.assertFalse(policy.permits("10.0.0.15", "10.0.0.1"))
        self.assertFalse(policy.permits(CLIENT, "192.168.80.111"))
        self.assertFalse(policy.permits(CLIENT, LOCAL))
        self.assertFalse(self.path.exists())
        self.interfaces.assert_called_once()

    def test_save_restart_limit_and_revoke(self):
        old = self.policy.revision
        self.update("allowlist", [CLIENT, CLIENT])
        restored = self.create()
        self.assertTrue(restored.permits(CLIENT, HOST))
        self.assertFalse(restored.permits("192.168.81.35", HOST))
        self.assertEqual(restored.describe(LOCAL, LOCAL)["allowed_ips"], [CLIENT])
        view = restored.describe(CLIENT, HOST)
        self.assertFalse(view["can_edit"])
        self.assertNotIn("revision", view)
        self.assertNotIn("allowed_ips", view)
        self.assertEqual(len(view["networks"]), 1)
        with self.assertRaises(PermissionError):
            restored.save({"mode": "lan", "revision": restored.revision}, CLIENT, HOST)
        with self.assertRaises(AccessConflict):
            self.policy.save({"mode": "lan", "revision": old}, LOCAL, LOCAL)
        self.update("local")
        self.assertFalse(self.policy.permits(CLIENT, HOST))
        self.assertTrue(self.policy.permits(LOCAL, LOCAL))
        self.update("lan")
        self.assertTrue(self.policy.permits(CLIENT, HOST))

    def test_invalid_list_does_not_open_access(self):
        self.update("local")
        for values in ([], [0], ["*"], ["192.168.80.0/23"], ["::1"], ["192.168.81.255"],
                       ["192.168.82.4"], ["192.168.80.0"], [HOST], [LOCAL], ["10.0.0.16"]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.update("allowlist", values)
        self.assertEqual(self.create().mode, "local")
        with patch("lan_access.os.replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.update("lan")
        self.assertEqual(self.policy.mode, "local")

    def test_discovery_refresh_and_bad_settings_fail_closed(self):
        with patch("lan_access.time.monotonic", return_value=1):
            self.assertTrue(self.policy.permits(CLIENT, HOST))
        with patch("lan_access.time.monotonic", return_value=45):
            self.interfaces.return_value = []
            self.assertFalse(self.policy.permits(CLIENT, HOST))
            self.assertTrue(self.policy.permits(LOCAL, LOCAL))
        self.interfaces.return_value = [(HOST, 23)]
        for contents in ("[]", "{", '{"mode": "all"}', '{"mode": "allowlist"}'):
            self.path.write_text(contents)
            policy = self.create()
            self.assertFalse(policy.permits(CLIENT, HOST))
            self.assertTrue(policy.describe(LOCAL, LOCAL)["message"])
            self.assertTrue(policy.permits(LOCAL, LOCAL))

    def test_explicit_host_and_local_override(self):
        policy = self.create(HOST)
        self.assertTrue(policy.can_edit(HOST, HOST))
        self.assertFalse(policy.can_edit(CLIENT, HOST))
        self.assertEqual(len(policy.describe(HOST, HOST)["networks"]), 1)
        self.assertFalse(policy.permits("10.0.0.2", "10.0.0.1"))
        local = self.create(LOCAL)
        self.assertFalse(local.permits(CLIENT, HOST))
        self.assertFalse(local.describe(LOCAL, LOCAL)["networks"])


class AccessHttpTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "access.json"
        self.server = web.OrbitHTTPServer((LOCAL, 0), web.OrbitHandler, access_path=self.path)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(.01,), daemon=True)
        thread.start()
        self.addCleanup(self.server.shutdown)
        self.client = requests.Session()
        self.client.trust_env = False
        self.addCleanup(self.client.close)
        self.url = f"http://{LOCAL}:{self.server.server_port}"

    def test_local_write_and_origin_checks(self):
        url = self.url + "/api/access"
        info = self.client.get(url, timeout=3).json()
        self.assertTrue(info["can_edit"])
        self.assertEqual(info["mode"], "lan")
        data = {"mode": "local", "revision": info["revision"], "allowed_ips": []}
        for headers in ({"Host": "example.invalid"}, {"Origin": "https://example.invalid"},
                        {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual(self.client.post(url, headers=headers, json=data, timeout=3).status_code, 403)
        self.assertEqual(self.client.post(url, data=json.dumps(data), timeout=3).status_code, 415)
        self.assertFalse(self.path.exists())
        result = self.client.post(url, headers={"Origin": self.url}, json=data, timeout=3)
        self.assertEqual(result.json()["mode"], "local")
        self.assertEqual(self.client.post(url, json=data, timeout=3).status_code, 409)
        self.assertEqual(json.loads(self.path.read_text())["mode"], "local")

    def test_filters_before_static_images_events_or_device_calls(self):
        with patch.object(self.server.access, "permits", return_value=False), \
                patch.object(web.OrbitHandler, "_rfid_inventory") as device:
            for path in ("/", "/app.js", "/api/task", "/api/events", "/logs/a.jpg", "/api/access"):
                response = self.client.get(self.url + path, headers={"X-Forwarded-For": LOCAL}, timeout=3)
                self.assertEqual(response.status_code, 403)
            result = self.client.post(self.url + "/api/rfid/inventory", json={}, timeout=3)
            self.assertEqual(result.status_code, 403)
            device.assert_not_called()

    def test_access_changes_end_existing_stream(self):
        # Request, first event, then the next authorization check revokes it.
        with patch.object(self.server.access, "permits", side_effect=[True, True, False]), \
                patch.object(web.OrbitHandler, "_status_payload", return_value={"ok": True}):
            response = self.client.get(self.url + "/api/events", timeout=4)
            self.assertEqual(response.text.count("data: "), 1)
