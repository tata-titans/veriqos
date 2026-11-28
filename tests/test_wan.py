"""tools/wan.py: parsing of nmcli / ip / macOS output and the order of switch steps. Offline."""
import os, sys, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import wan as W  # noqa: E402

NMCLI = ("Abhijeet’s iPhone:6f1c0c3e-1111-4a2b-9c1d-000000000001:802-11-wireless:wlo1\n"
         "Hotspot:6f1c0c3e-2222-4a2b-9c1d-000000000002:802-11-wireless:ap0\n"
         "Net\\:Lab 5G:6f1c0c3e-3333-4a2b-9c1d-000000000003:802-11-wireless:wlx1\n"
         "mpqemubr0:aaaa:bridge:mpqemubr0\n")
COLLEGE = {"os": "linux", "wan": "wlo1", "name": "BH-2", "uuid": "c-uuid", "gateway": "172.22.192.1",
           "lan": "ap0", "lan_name": "Hotspot", "lan_uuid": "h-uuid", "down": 120, "up": 80}


class ParseTests(unittest.TestCase):
    def test_terse_split_unescapes_colons(self):
        self.assertEqual(W.split_terse("Net\\:Lab 5G:u:t:d"), ["Net:Lab 5G", "u", "t", "d"])

    def test_active_connections_and_device_lookup(self):
        conns = W.active_connections(NMCLI)
        self.assertEqual(len(conns), 4)
        self.assertEqual(W.on_device(conns, "wlo1")["name"], "Abhijeet’s iPhone")
        self.assertEqual(W.on_device(conns, "ap0")["uuid"], "6f1c0c3e-2222-4a2b-9c1d-000000000002")
        self.assertEqual(W.on_device(conns, "wlx1")["name"], "Net:Lab 5G")
        self.assertIsNone(W.on_device(conns, "eth9"))

    def test_default_route_lowest_metric(self):
        r = [{"dst": "default", "gateway": "10.0.0.1", "dev": "eth0", "metric": 600},
             {"dst": "default", "gateway": "172.22.192.1", "dev": "wlo1", "metric": 100}]
        self.assertEqual(W.default_route(r), ("wlo1", "172.22.192.1"))
        self.assertEqual(W.default_route([]), (None, None))

    def test_mac_parsers(self):
        self.assertEqual(W.mac_default_route("   route to: default\n    gateway: 172.20.10.1\n  interface: en0\n"),
                         ("en0", "172.20.10.1"))
        ports = "Hardware Port: Thunderbolt Bridge\nDevice: bridge0\n\nHardware Port: Wi-Fi\nDevice: en0\nEthernet Address: x\n"
        self.assertEqual(W.mac_wifi_device(ports), "en0")

    def test_match_profile_by_connection_then_gateway(self):
        profiles = {"college": COLLEGE, "hotspot": {"uuid": "i-uuid", "gateway": "172.20.10.1"}}
        self.assertEqual(W.match_profile(profiles, conn_uuid="i-uuid"), "hotspot")
        self.assertEqual(W.match_profile(profiles, gateway="172.22.192.1"), "college")
        self.assertIsNone(W.match_profile(profiles, "x", "1.2.3.4"))


class PlanTests(unittest.TestCase):
    def test_full_switch_with_veriqos_running(self):
        self.assertEqual(W.plan_switch(COLLEGE, "i-uuid", True),
                         ["stop_veriqos", "join_wan", "restore_lan", "wait_internet", "write_config", "start_veriqos"])

    def test_veriqos_stopped_first_and_started_last(self):
        steps = W.plan_switch(COLLEGE, "i-uuid", True)
        self.assertEqual((steps[0], steps[-1]), ("stop_veriqos", "start_veriqos"))
        self.assertLess(steps.index("write_config"), steps.index("start_veriqos"))

    def test_not_running_is_not_started(self):
        steps = W.plan_switch(COLLEGE, "i-uuid", False)
        self.assertNotIn("stop_veriqos", steps)
        self.assertNotIn("start_veriqos", steps)

    def test_already_on_line_without_speeds_touches_nothing(self):
        p = dict(COLLEGE); p.pop("down"); p.pop("up")
        self.assertEqual(W.plan_switch(p, "c-uuid", True), ["restore_lan", "wait_internet"])

    def test_no_saved_hotspot_only_checks(self):
        p = dict(COLLEGE); p.pop("lan_uuid")
        self.assertIn("check_lan", W.plan_switch(p, "i-uuid", False))

    def test_reserved_names_refused(self):
        class A: name = "status"; down = up = None
        with self.assertRaises(SystemExit):
            W.cmd_save(A())


if __name__ == "__main__":
    unittest.main()
