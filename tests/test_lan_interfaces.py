"""LAN discovery tests with no dependency on host networks or PowerShell."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "VISION"))
import lan_interfaces as lan


def ethernet(ip, prefix=24, **overrides):
    row = dict(ip=ip, prefix=prefix, hardware=True, active=True, bus="PCI", type=6, medium=14)
    row.update(overrides)
    return row


class LanTests(unittest.TestCase):
    def windows(self, rows):
        with patch.object(lan.sys, "platform", "win32"), \
                patch.dict(os.environ, {"SystemRoot": "C:/Windows"}), \
                patch.object(lan.subprocess, "run") as run:
            if isinstance(rows, Exception):
                run.side_effect = rows
            else:
                run.return_value.stdout = rows if isinstance(rows, bytes) else json.dumps(rows).encode()
            result = lan.discover_interfaces()
        run.assert_called_once()
        options = run.call_args.kwargs
        self.assertTrue(options["check"])
        self.assertGreater(options["timeout"], 0)
        self.assertFalse(options.get("shell"))
        self.assertEqual(options["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return result

    def test_only_active_physical_ethernet_and_wifi(self):
        rows = [
            ethernet("192.168.3.4"),
            ethernet("192.168.3.4"),
            ethernet("10.8.4.2", 20, bus="USB", type=71, medium=9),
            ethernet("172.31.4.1", 21, bus="sd", type=71, medium=1),
            ethernet("192.168.5.4", active=False),
            ethernet("10.1.2.3", hardware=False),                 # virtual adapter
            ethernet("10.1.2.4", bus="ROOT"),                     # software TAP
            ethernet("10.1.2.5", bus="VMBUS"),                    # Hyper-V
            ethernet("10.1.2.6", type=131),                       # tunnel
            ethernet("10.1.2.7", medium=10),                      # Bluetooth
            ethernet("10.1.2.8", hardware="True"),
        ]
        self.assertEqual(self.windows(rows), [("192.168.3.4", 24), ("10.8.4.2", 20), ("172.31.4.1", 21)])

    def test_require_valid_host_and_whole_rfc1918_network(self):
        rows = [ethernet(ip) for ip in (
            "127.0.0.1", "169.254.3.1", "100.64.2.1", "172.15.3.4", "172.32.3.4",
            "0.0.0.0", "192.0.2.1", "10.2.3.0", "10.2.3.255", "8.8.8.8",
            "::1", "10.1.2.3/24", None, "invalid",
        )]
        rows.extend(ethernet("192.168.1.2", p) for p in (None, "24", False, -1, 0, 15, 31, 32, 33))
        rows.extend([ethernet("10.0.0.1", 8), ethernet("172.16.0.1", 12), ethernet("192.168.0.1", 16)])
        self.assertEqual(self.windows(rows), [("10.0.0.1", 8), ("172.16.0.1", 12), ("192.168.0.1", 16)])

    def test_failure_is_closed(self):
        for case in ([], {}, [None, {}], b"invalid", b"\xff", FileNotFoundError(),
                     subprocess.TimeoutExpired("powershell", 6), subprocess.CalledProcessError(1, "powershell")):
            with self.subTest(case=case):
                self.assertEqual(self.windows(case), [])
        with patch.object(lan.sys, "platform", "unsupported"):
            self.assertEqual(lan.discover_interfaces(), [])

    def test_linux_primary_ipv4_and_netmask(self):
        def reply(value):
            return b"\0" * 20 + socket.inet_aton(value)

        fcntl = Mock()
        fcntl.ioctl.side_effect = [OSError(), reply("10.2.3.4"), reply("255.0.255.0"),
                                   reply("192.168.2.1"), reply("255.255.254.0")]
        devices = list(enumerate(("lo", "veth0", "gone0", "bad0", "eth0")))
        with patch.object(lan.sys, "platform", "linux"), patch.dict(sys.modules, {"fcntl": fcntl}), \
                patch.object(lan.socket, "if_nameindex", return_value=devices), \
                patch.object(lan.socket, "socket"), \
                patch.object(lan, "_linux_hardware", side_effect=[False, False, True, True, True]):
            self.assertEqual(lan.discover_interfaces(), [("192.168.2.1", 23)])


if __name__ == "__main__":
    unittest.main()
