"""Offline unit tests: no root, no network namespaces. Run: python3 -m unittest discover -s tests"""
import json, os, sys, tempfile, time, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "veriqos"))
import config as CFG          # noqa: E402
import classifier as C        # noqa: E402
import marker as M            # noqa: E402
import flowwatch as FW        # noqa: E402


class ConfigTests(unittest.TestCase):
    def test_all_shipped_configs_load(self):
        for f in os.listdir(os.path.join(ROOT, "configs")):
            c = CFG.load(os.path.join(ROOT, "configs", f))
            self.assertGreater(c["failsafe_down_mbit"], 0)
            self.assertEqual(c["lan_dev"] is not None, True)

    def test_defaults_are_the_lab(self):
        c = CFG.load()
        self.assertEqual((c["down_dev"], c["up_dev"], c["marker"]), ("lan0", "wan0", "tc"))
        self.assertEqual(c["failsafe_down_mbit"], 18.0)

    def test_bad_values_rejected(self):
        for bad in ({"marker": "iptables"}, {"min_down_mbit": 500}, {"probe": {"mode": "icmp", "reflectors": []}},
                    {"probe": {"mode": "icmp", "reflectors": ["2606:4700::1111"]}}, {"lan_prefixes": ["10.0.1.0/33"]}):
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
                json.dump(bad, f)
            with self.assertRaises(ValueError):
                CFG.load(f.name)

    def test_in_lan_v4_v6(self):
        c = CFG.load()
        self.assertTrue(CFG.in_lan(c, "10.0.1.30"))
        self.assertTrue(CFG.in_lan(c, "fd00:1::10"))
        self.assertFalse(CFG.in_lan(c, "198.51.100.10"))


def window(**over):
    f = {"udp": 1.0, "kbps": 2600, "dom_kbps": 2500, "pps": 270, "mean_len": 1100, "dom_mean_len": 1200,
         "small_frac": 0.05, "sym": 0.02, "burst_rate": 30, "burst_pkts": 8, "gap_cv": 0.2}
    f.update(over)
    return f


class ClassifierTests(unittest.TestCase):
    def test_video_call(self):
        self.assertEqual(C.rules_classify(window())[0], "video_call")

    def test_voice(self):
        lab, conf, _ = C.rules_classify(window(kbps=160, dom_kbps=80, pps=100, mean_len=172, dom_mean_len=172,
                                               small_frac=1.0, sym=1.0, burst_rate=50, burst_pkts=1, gap_cv=0.1))
        self.assertEqual(lab, "interactive")

    def test_tcp_download(self):
        lab, _, _ = C.rules_classify(window(udp=0.0, kbps=40000, dom_kbps=39000, dom_mean_len=1500, sym=0.5,
                                            burst_rate=300, gap_cv=1.5))
        self.assertEqual(lab, "bulk")

    def test_parse_ipv6_udp_header(self):
        eth = b"\0" * 12 + b"\x86\xdd"
        ip6 = bytes([0x60, 0, 0, 0]) + (100).to_bytes(2, "big") + bytes([17, 64]) + bytes(15) + b"\1" + bytes(15) + b"\2"
        udp = (5000).to_bytes(2, "big") + (9000).to_bytes(2, "big") + bytes(4)
        rec = C.parse(eth + ip6 + udp)
        self.assertEqual(rec[0], "udp"); self.assertEqual(rec[2], 5000); self.assertEqual(rec[4], 9000)
        self.assertEqual(rec[5], 140)


class StickyDetectorTests(unittest.TestCase):
    """A call recognised on a calm line stays protected when congestion makes it look like bulk."""
    def feed(self, fw, key, seq):
        for label, conf in seq:
            with mock.patch.object(FW.C, "rules_classify", return_value=(label, conf, [])):
                fw.update([dict(window(), key=key, window=0)], time.time())

    def test_sticky_and_unstick(self):
        with tempfile.TemporaryDirectory() as d:
            fw = FW.FlowWatch("lo", CFG.lan_networks(CFG.load()), d)
            key = ("udp", "10.0.1.10", 50000, "198.51.100.10", 9100)
            self.feed(fw, key, [("video_call", 0.62), ("video_call", 0.62)])
            self.assertEqual(len(fw.protect_candidates(0.6, 4)), 1)
            self.feed(fw, key, [("bulk", 0.6)] * 6)          # congestion: looks like bulk, but not confidently
            self.assertEqual(len(fw.protect_candidates(0.6, 4)), 1)
            self.feed(fw, key, [("bulk", 0.9)] * 5)          # sustained, confident bulk: let go
            self.assertEqual(len(fw.protect_candidates(0.6, 4)), 0)

    def test_user_correction_wins(self):
        with tempfile.TemporaryDirectory() as d:
            fw = FW.FlowWatch("lo", CFG.lan_networks(CFG.load()), d)
            key = ("udp", "10.0.1.30", 40000, "198.51.100.10", 9001)
            self.feed(fw, key, [("bulk", 0.9)] * 2)
            self.assertEqual(fw.protect_candidates(0.6, 4), [])
            self.assertTrue(fw.correct("10.0.1.30/udp", "interactive")[0])
            self.assertEqual(fw.protect_candidates(0.6, 4)[0]["host"], "10.0.1.30")
            self.assertFalse(fw.correct("8.8.8.8", "bulk")[0])        # outside the home: refused
            fw2 = FW.FlowWatch("lo", CFG.lan_networks(CFG.load()), d)  # saved to disk
            self.assertEqual(fw2.overrides, {"10.0.1.30/udp": "interactive"})


class ShownLabelTests(unittest.TestCase):
    """The detector still decides every 2 s; the label on screen changes once per 5 s block (majority)."""
    KEY = ("udp", "10.0.1.10", 50000, "198.51.100.10", 9100)

    def step(self, fw, t_end, label, conf):
        with mock.patch.object(FW.C, "rules_classify", return_value=(label, conf, [])):
            fw.update([dict(window(), key=self.KEY, window=0)], t_end)
        return fw.snapshot()[0]

    def test_label_changes_only_at_block_end(self):
        with tempfile.TemporaryDirectory() as d:
            fw = FW.FlowWatch("lo", CFG.lan_networks(CFG.load()), d)
            # block [1000, 1005): steps ending 1002, 1004 (2 s each) and 1006 (1 s of it inside)
            s = self.step(fw, 1002.0, "bulk", 0.9)
            self.assertIsNone(s["shown_at"]); self.assertEqual(s["shown_label"], "bulk")   # no block closed yet
            self.step(fw, 1004.0, "bulk", 0.9)
            s = self.step(fw, 1006.0, "video_call", 0.5)      # below RT_MIN_CONF: not sticky
            self.assertEqual(s["label"], "video_call")       # decisions use the 2 s answer...
            self.assertEqual(s["shown_label"], "bulk")       # ...the screen shows the block majority (4 s vs 1 s)
            self.assertEqual((s["shown_at"], s["shown_share"]), (1005.0, 0.8))
            s = self.step(fw, 1008.0, "video_call", 0.5)
            self.assertEqual(s["shown_label"], "bulk")       # block [1005, 1010) still open: unchanged
            s = self.step(fw, 1010.0, "bulk", 0.9)
            self.assertEqual(s["shown_label"], "video_call") # 1 + 2 s video call vs 2 s bulk
            self.assertEqual(s["shown_at"], 1010.0)

    def test_user_correction_shows_at_once(self):
        with tempfile.TemporaryDirectory() as d:
            fw = FW.FlowWatch("lo", CFG.lan_networks(CFG.load()), d)
            for t in (1002.0, 1004.0, 1006.0):
                self.step(fw, t, "bulk", 0.9)
            fw.correct("10.0.1.10/udp", "interactive")
            self.assertEqual(fw.snapshot()[0]["shown_label"], "interactive")

    def test_majority_rules(self):
        self.assertIsNone(FW.majority([]))
        self.assertEqual(FW.majority([("unknown", 3, 0.3, 1), ("bulk", 2, 0.8, 2)])["label"], "bulk")
        self.assertEqual(FW.majority([("unknown", 5, 0.3, 1)])["label"], "unknown")
        tie = FW.majority([("bulk", 2, 0.7, 1), ("video_call", 2, 0.9, 2)])
        self.assertEqual((tie["label"], tie["share"]), ("video_call", 0.5))

    def test_display_s_config(self):
        for bad in (1, 61, "5", True):
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
                json.dump({"detect": {"display_s": bad}}, f)
            with self.assertRaises(ValueError):
                CFG.load(f.name)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"detect": {"display_s": 3}}, f)
        self.assertEqual(CFG.load(f.name)["detect"]["display_s"], 3)


class MarkerTests(unittest.TestCase):
    def test_nft_rules_cover_both_directions_and_v6(self):
        calls = []
        with mock.patch.object(M, "run", side_effect=lambda cmd, stdin=None: (calls.append((cmd, stdin)), (True, ""))[1]):
            m = M.Marker("nft", "br-lan", "wan")
            m.set_group("intent", [{"host": "10.0.1.10", "proto": 17, "port": None},
                                   {"host": "fd00:1::10", "proto": 17, "port": None}])
            m.set_group("auto", [{"host": "10.0.1.30", "proto": 17, "port": 40000}])
        script = calls[-1][1]
        self.assertIn("ip daddr 10.0.1.10 meta l4proto udp counter meta priority set 1:3", script)
        self.assertIn("ip saddr 10.0.1.10 meta l4proto udp counter meta priority set 1:3", script)
        self.assertIn("ip6 daddr fd00:1::10", script)
        self.assertIn("udp dport 40000", script); self.assertIn("udp sport 40000", script)
        self.assertIn("hook forward priority mangle", script)

    def test_tc_rules_keep_v6_measured_filter_shape(self):
        calls = []
        with mock.patch.object(M, "run", side_effect=lambda cmd, stdin=None: (calls.append(cmd), (True, ""))[1]):
            M.Marker("tc", "lan0", "wan0").set_group("intent", [{"host": "10.0.1.10", "proto": 17, "port": None}])
        adds = [c for c in calls if "add" in c]
        self.assertEqual(adds[0], ["tc", "filter", "add", "dev", "lan0", "parent", "1:", "protocol", "ip", "prio", "10",
                                   "u32", "match", "ip", "dst", "10.0.1.10/32", "match", "ip", "protocol", "17", "0xff",
                                   "action", "skbedit", "priority", "1:3"])


if __name__ == "__main__":
    unittest.main()


class NatMappingTests(unittest.TestCase):
    def test_internet_side_rows_map_back_to_home_device(self):
        with tempfile.TemporaryDirectory() as d:
            fw = FW.FlowWatch("wan", [__import__("ipaddress").ip_network("192.168.1.0/24")], d, side="wan")
            line = ("ipv4     2 udp      17 29 src=192.168.1.23 dst=142.250.1.1 sport=50000 dport=3478 packets=10 "
                    "bytes=1000 src=142.250.1.1 dst=203.0.113.7 sport=3478 dport=61000 packets=9 bytes=900 mark=0 use=1")
            with mock.patch("builtins.open", mock.mock_open(read_data=line)):
                fw.load_conntrack()
            fw.nat_t = time.time()
            rows = [{"t": 1.0, "dir": "down", "proto": "udp", "src": "142.250.1.1", "sport": 3478,
                     "dst": "203.0.113.7", "dport": 61000, "length": 1200},
                    {"t": 1.1, "dir": "up", "proto": "udp", "src": "203.0.113.7", "sport": 61000,
                     "dst": "142.250.1.1", "dport": 3478, "length": 1200}]
            out = fw.un_nat(rows)
            self.assertEqual((out[0]["dst"], out[0]["dport"]), ("192.168.1.23", 50000))
            self.assertEqual((out[1]["src"], out[1]["sport"]), ("192.168.1.23", 50000))


class FloorGuardTests(unittest.TestCase):
    """Bulk floor: a priority that leaves everyone else < 25% of the limit for 2 s (while they wait) is switched off."""
    def make(self, d):
        import controller as CT
        a = type("A", (), {})()
        a.cfg = CFG.load(); a.plan_down, a.plan_up, a.min_down, a.min_up = 20.0, 20.0, 5.0, 2.0
        a.logdir = a.state_dir = d
        with mock.patch.object(M, "run", return_value=(True, "")):
            ctl = CT.Controller(a)
        return CT, ctl

    def tins(self, other_bytes, prio_bytes, backlog, delay_ms=None):
        t = [{"sent_bytes": 0, "backlog_bytes": 0, "sent_packets": 0, "drops": 0} for _ in range(4)]
        t[1]["sent_bytes"], t[1]["backlog_bytes"], t[2]["sent_bytes"] = other_bytes, backlog, prio_bytes
        if delay_ms is not None:
            t[1]["avg_delay_us"] = int(delay_ms * 1000)
        return t

    def run_guard(self, ctl, other_share, prio_share, backlog, delay_ms, seconds=4):
        rate = ctl.dirs["down"].rate_kbit
        state = {"n": 0}
        def tins(dev):
            return self.tins(state["n"] * int(other_share * rate * 125), state["n"] * int(prio_share * rate * 125),
                             backlog, delay_ms)
        with mock.patch.object(ctl, "cake_tins", side_effect=tins), \
             mock.patch.object(M, "run", return_value=(True, "")):
            t = 1000.0
            for _ in range(seconds):
                ctl.floor_guard(t); state["n"] += 1; t += 1.0

    def test_light_others_with_one_queued_packet_are_not_starved(self):
        """9 Dec: on a lightly used upload the others sit below 25% because they want no more; one queued packet
        with a short wait must not switch the priority off."""
        with tempfile.TemporaryDirectory() as d:
            CT, ctl = self.make(d)
            for backlog, delay in ((1514, 40.0), (60000, 2.0)):
                ctl.intent = {"hosts": ["10.0.1.10"], "expires": time.time() + 600}
                ctl.floor = None
                self.run_guard(ctl, 0.10, 0.30, backlog, delay)
                self.assertIsNotNone(ctl.intent, (backlog, delay))

    def test_starved_others_with_long_wait_switch_it_off(self):
        with tempfile.TemporaryDirectory() as d:
            CT, ctl = self.make(d)
            ctl.intent = {"hosts": ["10.0.1.10"], "expires": time.time() + 600}
            self.run_guard(ctl, 0.10, 0.85, 60000, 45.0)
            self.assertIsNone(ctl.intent)

    def test_switches_off_after_two_bad_seconds(self):
        with tempfile.TemporaryDirectory() as d:
            CT, ctl = self.make(d)
            ctl.intent = {"hosts": ["10.0.1.10"], "expires": time.time() + 600}
            rate = ctl.dirs["down"].rate_kbit                       # 19000 kbit/s
            per_s_other, per_s_prio = int(0.10 * rate * 1000 / 8), int(0.85 * rate * 1000 / 8)
            state = {"n": 0}
            def tins(dev):
                return self.tins(state["n"] * per_s_other, state["n"] * per_s_prio, 50000)
            with mock.patch.object(ctl, "cake_tins", side_effect=tins), \
                 mock.patch.object(M, "run", return_value=(True, "")):
                t = 1000.0
                for _ in range(4):
                    ctl.floor_guard(t); state["n"] += 1; t += 1.0
            self.assertIsNone(ctl.intent)
            self.assertTrue(any("bulk-floor guard" in x.get("receipt", "") for x in ctl.decisions))

    def test_fair_share_is_left_alone(self):
        with tempfile.TemporaryDirectory() as d:
            CT, ctl = self.make(d)
            ctl.intent = {"hosts": ["10.0.1.10"], "expires": time.time() + 600}
            rate = ctl.dirs["down"].rate_kbit
            state = {"n": 0}
            def tins(dev):
                return self.tins(state["n"] * int(0.5 * rate * 125), state["n"] * int(0.45 * rate * 125), 50000)
            with mock.patch.object(ctl, "cake_tins", side_effect=tins):
                t = 1000.0
                for _ in range(6):
                    ctl.floor_guard(t); state["n"] += 1; t += 1.0
            self.assertIsNotNone(ctl.intent)
