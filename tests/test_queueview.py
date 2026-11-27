"""Check observation failures and LAN probe boundaries."""
import ipaddress
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "veriqos"))
import queueview
from runner import Result

class QueueViewTests(unittest.TestCase):
    def setUp(self):
        self.ctl = SimpleNamespace(
            lock=threading.Lock(), watch=SimpleNamespace(snapshot=lambda: [{"home": "10.42.0.2"}]),
            api_status=lambda: (200, {"intent": None}),
            dirs={"down": SimpleNamespace(dev="ap0")},
            lan=[ipaddress.ip_network("10.42.0.0/24")])
        self.runner = Mock()
        self.runner.run.return_value = Result(1, "", "unavailable")

    def test_external_probe_rejected(self):
        code, result = queueview.inspect(self.ctl, self.runner, "8.8.8.8")
        self.assertEqual(code, 400)
        self.runner.run.assert_not_called()

    def test_missing_telemetry_is_unknown(self):
        code, result = queueview.inspect(self.ctl, self.runner)
        self.assertEqual(code, 200)
        self.assertIsNone(result["queues"]["down"])
        self.assertIsNone(result["rules"])

    def test_ping_timeout_is_unknown(self):
        code, result = queueview.inspect(self.ctl, self.runner, "10.42.0.2")
        self.assertEqual(code, 200)
        self.assertIsNone(result["device_probe"]["lan_rtt_ms"])

if __name__ == "__main__":
    unittest.main()
