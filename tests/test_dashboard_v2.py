"""Offline tests for the hands-on dashboard: device inventory, client probes, CAKE queue telemetry, the priority
ledger, run context and export. Kernel-format inputs are in tests/data/kernel (see its README for which are
real captures and which are synthetic). Run: python3 -m unittest discover -s tests"""
import csv, io, ipaddress, json, os, sys, tempfile, threading, time, unittest
from collections import deque
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "veriqos"))
import clientprobe as CP          # noqa: E402
import controller as CT           # noqa: E402
import inventory as INV           # noqa: E402
import qtelemetry as QT           # noqa: E402
import runctx as RC               # noqa: E402
from history import History       # noqa: E402
from priority import Ledger, rule_matches   # noqa: E402
from runner import Result         # noqa: E402

K = os.path.join(ROOT, "tests", "data", "kernel")
LAN = [ipaddress.ip_network("10.42.0.0/24")]


def fx(name):
    with open(os.path.join(K, name)) as f:
        return f.read()


class ParserTests(unittest.TestCase):
    def test_station_dump(self):
        st = INV.parse_station_dump(fx("iw_station_dump.txt"))
        self.assertEqual(set(st), {"3a:1f:00:aa:bb:01", "3a:1f:00:aa:bb:02"})
        a = st["3a:1f:00:aa:bb:01"]
        self.assertEqual((a["rx_bytes"], a["tx_bytes"], a["signal_dbm"], a["connected_s"]), (1500000, 2500000, -48, 412))
        self.assertTrue(a["associated"] and a["authorized"])
        self.assertEqual(INV.parse_station_dump(""), {})

    def test_leases_skip_duid_and_bad_lines(self):
        ls = INV.parse_leases(fx("dnsmasq.leases") + "garbage\n")
        self.assertEqual([l["ip"] for l in ls], ["10.42.0.23", "10.42.0.57", "10.42.0.99"])
        self.assertIsNone(ls[1]["hostname"])

    def test_neigh_skips_failed_without_mac(self):
        n = INV.parse_neigh(fx("neigh.json"))
        self.assertEqual(len(n), 3)
        self.assertEqual(INV.parse_neigh("not json"), [])


def inv(wifi=True, **kw):
    return INV.Inventory("ap0", LAN, tempfile.mkdtemp(), runner=mock.Mock(), wifi=wifi, **kw)


def sources(tx1=2500000, rx1=1500000, flows=()):
    st = INV.parse_station_dump(fx("iw_station_dump.txt"))
    st["3a:1f:00:aa:bb:01"]["tx_bytes"], st["3a:1f:00:aa:bb:01"]["rx_bytes"] = tx1, rx1
    return {"stations": st, "neigh": INV.parse_neigh(fx("neigh.json")), "leases": INV.parse_leases(fx("dnsmasq.leases")),
            "flows": list(flows)}


class InventoryTests(unittest.TestCase):
    def test_idle_associated_phone_is_connected_and_v4_v6_merge(self):
        i = inv()
        st = i.poll(1000.0, sources())
        c = st["counts"]
        self.assertTrue(c["association_available"])
        self.assertEqual(c["label"], "Connected now (Wi-Fi association)")
        self.assertEqual(c["connected"], 2)              # the idle phone (bb:02, no traffic) is still connected
        mac = {d["mac"]: d for d in st["devices"]}
        self.assertNotIn("3a:1f:00:aa:bb:09", mac)       # an old lease alone does not make a device present
        a = mac["3a:1f:00:aa:bb:01"]
        self.assertEqual({x["ip"] for x in a["addrs"]}, {"10.42.0.23", "fe80::381f:ff:feaa:bb01"})
        self.assertIn("linked by the gateway's neighbour table", a["identity"])
        self.assertEqual(a["name"], "abhi-mac")
        self.assertEqual(mac["3a:1f:00:aa:bb:02"]["name"], "10.42.0.57")

    def test_wifi_rates_move_independently_and_reset_is_a_gap(self):
        i = inv()
        i.poll(1000.0, sources())
        st = i.poll(1002.0, sources(tx1=2500000 + 2_000_000, rx1=1500000 + 50_000))
        a = next(d for d in st["devices"] if d["mac"] == "3a:1f:00:aa:bb:01")
        self.assertEqual(a["rate"]["source"], "wifi")
        self.assertAlmostEqual(a["rate"]["down_mbit"], 8.0)
        self.assertAlmostEqual(a["rate"]["up_mbit"], 0.2)
        self.assertTrue(a["active"])
        self.assertEqual(st["counts"]["active"], 1)
        st = i.poll(1004.0, sources(tx1=100, rx1=100))   # re-association: counters restart
        a = next(d for d in st["devices"] if d["mac"] == "3a:1f:00:aa:bb:01")
        self.assertEqual(a["rate"]["kind"], "unavailable")
        wb = i.window_bytes(a["id"], 600, now=1004.0)
        self.assertEqual(wb["device"]["down"], 2_000_000)
        self.assertEqual(wb["device"]["gaps"], 2)         # first sample + reset, never a negative or doubled value

    def test_observed_fallback_without_association(self):
        i = inv(wifi=False)
        flows = [{"home": "10.42.0.57", "down_kbit_s": 3000.0, "up_kbit_s": 100.0, "age_s": 0.5},
                 {"home": "10.42.0.77", "down_kbit_s": 10.0, "up_kbit_s": 5.0, "age_s": 1.0}]
        s = sources(flows=flows)
        s.pop("stations")
        st = i.poll(1000.0, s)
        self.assertEqual(st["counts"]["label"], "Observed devices")
        d = {x["id"]: x for x in st["devices"]}
        self.assertEqual(d["mac:3a:1f:00:aa:bb:02"]["rate"]["source"], "detector")
        self.assertIn("upstream of the download queue", d["mac:3a:1f:00:aa:bb:02"]["rate"]["where"])
        self.assertIn("ip:10.42.0.77", d)                 # traffic-only address: own row, not merged
        self.assertIn("not verified", d["ip:10.42.0.77"]["identity"])
        self.assertIsNone(d["ip:10.42.0.77"]["associated"])

    def test_alias_wins(self):
        i = inv()
        i.set_alias("mac:3a:1f:00:aa:bb:02", "Pixel (idle)")
        st = i.poll(1000.0, sources())
        self.assertIn("Pixel (idle)", [d["name"] for d in st["devices"]])

    def test_collector_survives_failing_commands(self):
        runner = mock.Mock()
        runner.run.return_value = Result(1, "", "command not found")
        runner.read.side_effect = OSError("no file")
        i = INV.Inventory("ap0", LAN, tempfile.mkdtemp(), runner=runner)
        st = i.poll(1000.0)
        self.assertEqual(st["counts"]["label"], "Observed devices")
        self.assertEqual(len(st["errors"]), 3)


class ClientProbeTests(unittest.TestCase):
    def test_summary(self):
        s = CP.summarise([10, 12, None, 11, 30, 10, 11, 12, 10, 11])
        self.assertEqual((s["sent"], s["received"], s["loss_pct"]), (10, 9, 10.0))
        self.assertEqual(s["median_ms"], 11)
        self.assertEqual(s["p95_ms"], 30)
        self.assertIsNotNone(s["jitter_ms"])

    def test_validate_rejects_bad_reports(self):
        self.assertIsNotNone(CP.validate({"target_kind": "x", "target": "1.1.1.1", "samples_ms": [1]})[1])
        self.assertIsNotNone(CP.validate({"target_kind": "gateway", "target": "x", "samples_ms": [1]})[1])
        self.assertIsNotNone(CP.validate({"target_kind": "gateway", "target": "10.42.0.1", "samples_ms": ["a"]})[1])
        self.assertIsNotNone(CP.validate({"target_kind": "gateway", "target": "10.42.0.1", "samples_ms": [-1]})[1])
        r, e = CP.validate({"target_kind": "internet", "target": "1.1.1.1", "samples_ms": [20, None]})
        self.assertIsNone(e)

    def test_unavailable_reasons(self):
        t = [1000.0]
        p = CP.ClientProbes(clock=lambda: t[0])
        out = p.latest(["10.42.0.23"])
        self.assertFalse(out["gateway"]["available"])
        self.assertIn("vq_client_probe", out["gateway"]["reason"])
        p.add("10.42.0.23", CP.validate({"target_kind": "gateway", "target": "10.42.0.1", "samples_ms": [None, None]})[0])
        self.assertIn("lost", p.latest(["10.42.0.23"])["gateway"]["reason"])
        p.add("10.42.0.23", CP.validate({"target_kind": "internet", "target": "1.1.1.1", "samples_ms": [20, 22]})[0])
        self.assertTrue(p.latest(["10.42.0.23"])["internet"]["available"])
        t[0] += 120
        self.assertIn("stale", p.latest(["10.42.0.23"])["internet"]["reason"])

    def test_ping_parsers(self):
        sys.path.insert(0, os.path.join(ROOT, "tools"))
        import vq_client_probe as V
        linux = ("64 bytes from 10.42.0.1: icmp_seq=1 ttl=64 time=3.21 ms\n"
                 "64 bytes from 10.42.0.1: icmp_seq=3 ttl=64 time=4.0 ms\n")
        self.assertEqual(V.parse_ping(linux, 3, first_seq=1), [3.21, None, 4.0])
        mac = "64 bytes from 1.1.1.1: icmp_seq=0 ttl=57 time=25.104 ms\n"
        self.assertEqual(V.parse_ping(mac, 2, first_seq=0), [25.104, None])
        win = "Reply from 10.42.0.1: bytes=32 time<1ms TTL=64\nRequest timed out.\nReply from 10.42.0.1: bytes=32 time=5ms TTL=64\n"
        self.assertEqual(V.parse_ping(win, 3), [1.0, 5.0, None])   # Windows: order kept, losses counted at the end


class QueueTelemetryTests(unittest.TestCase):
    def test_real_cake_fixture_deltas(self):
        q = QT.QueueTelemetry({"down": "ap0"})
        a, b = json.loads(fx("cake_loaded_1.json")), json.loads(fx("cake_loaded_2.json"))
        q.ingest("down", a, 100.0, controller_limit_mbit=8.0)
        s = q.ingest("down", b, 101.0, controller_limit_mbit=8.0)
        self.assertEqual(s["qdisc"]["flowmode"], "dual-dsthost")
        self.assertEqual(s["qdisc"]["kernel_limit_mbit"], 8.0)      # bandwidth is bytes/s in tc JSON
        self.assertTrue(s["limit_match"])
        be, video = s["classes"][1], s["classes"][2]
        self.assertEqual((be["name"], video["name"], video["lane"]), ("Best Effort", "Video", "1:3"))
        self.assertEqual(be["ecn"], 263 - 125)
        self.assertEqual(be["drops"], 0)                             # measured zero, not unavailable
        self.assertAlmostEqual(be["mbit"], (2900378 - 1973172) * 8 / 1e6, places=3)
        self.assertEqual(be["backlog_bytes"], 128338)
        self.assertIsNone(be["backlog_packets"])                     # CAKE has no per-class packet backlog
        self.assertAlmostEqual(be["drain_ms"][0], 128338 * 8 / 8e6 * 1000, places=0)
        self.assertAlmostEqual(be["avg_delay_ms"], 143.88)
        self.assertEqual(s["classes"][0]["backlog_bytes"], 0)
        cols = q.history_cols("down")
        self.assertEqual(cols["ecn"], 138)

    def test_first_sample_and_reset_have_no_interval_values(self):
        q = QT.QueueTelemetry({"down": "ap0"})
        b, a = json.loads(fx("cake_loaded_2.json")), json.loads(fx("cake_loaded_1.json"))
        s = q.ingest("down", b, 100.0)
        self.assertIsNone(s["classes"][1]["mbit"])
        s = q.ingest("down", a, 101.0)                               # counters went down: qdisc was replaced
        self.assertTrue(s["reset"])
        self.assertIsNone(s["classes"][1]["ecn"])

    def test_cake_off_and_unavailable(self):
        q = QT.QueueTelemetry({"down": "ap0"})
        s = q.ingest("down", json.loads(fx("qdisc_noqueue.json")), 100.0, 8.0)
        self.assertEqual(s["qdisc"]["kind"], "noqueue")
        self.assertEqual(s["classes"], [])
        s = q.ingest("down", None, 101.0)
        self.assertFalse(s["available"])

    def test_nft_rules_real_fixture(self):
        rules = QT.parse_nft_rules(json.loads(fx("nft_intent.json")))
        self.assertEqual(len(rules), 2)
        r = rules[0]
        self.assertEqual((r["group"], r["rid"], r["host"], r["direction"], r["port"], r["tin"]),
                         ("intent", "1", "10.42.0.5", "download", 5001, 2))
        self.assertEqual(r["packets"], 696)
        self.assertEqual(rules[1]["scope"], "all UDP of 10.42.0.5")


class LedgerTests(unittest.TestCase):
    def test_stages_only_when_kernel_confirms(self):
        led = Ledger()
        rid = led.new("manual", "dashboard", [{"host": "10.42.0.5", "proto": 17, "port": None}], "test", "1:3")
        self.assertEqual(rid, "1")
        led.confirm_from_kernel(None, "nft")
        self.assertEqual([s["stage"] for s in led.get(rid)["stages"]], ["requested"])
        rules = QT.parse_nft_rules(json.loads(fx("nft_intent.json")))
        led.confirm_from_kernel(rules, "nft")
        led.confirm_from_kernel(rules, "nft")                        # repeated reads add nothing
        self.assertEqual([s["stage"] for s in led.get(rid)["stages"]], ["requested", "installed", "traffic"])
        led.stage(rid, "expired", "timer", state="expired")
        led.stage(rid, "kept", "late", state="active")               # nothing after a final state
        self.assertEqual(led.get(rid)["state"], "expired")
        self.assertEqual(led.get(rid)["scope"], "all UDP of 10.42.0.5")

    def test_rule_matches_flow_level(self):
        call = {"home": "10.42.0.5", "proto": "udp", "home_port": 50000}
        dl = {"home": "10.42.0.5", "proto": "tcp", "home_port": 443}
        r = {"host": "10.42.0.5", "proto": 17, "port": None}
        self.assertTrue(rule_matches(r, call))
        self.assertFalse(rule_matches(r, dl))                        # same laptop, download stays unprotected
        self.assertFalse(rule_matches({"host": "10.42.0.5", "proto": 17, "port": 1}, call))

    def test_skip_dedup(self):
        led = Ledger()
        led.skip("k", "confidence 0.5 below 0.60", "x")
        led.skip("k", "confidence 0.5 below 0.60", "x")
        led.skip("k", "stable in 1 of 2", "x")
        self.assertEqual(len(led.snapshot()["skips"]), 2)


class RunContextTests(unittest.TestCase):
    def pts(self, limits):
        return [{"t": 100.0 + i, "limit_mbit": {"down": v, "up": 4.0}} for i, v in enumerate(limits)]

    def test_adaptation_time(self):
        pts = self.pts([19.0] * 5 + [15.0, 11.0, 9.0, 8.5, 8.6, 8.4, 8.5, 8.6, 8.5, 8.7, 8.6])
        r = RC.adaptation(pts, [{"t": 104.5, "line_mbit": 10.0, "direction": "down"}])[0]
        self.assertEqual(r["status"], "settled")
        self.assertEqual(r["adapt_s"], 2.5)                          # first sample <= 10 that then stays in band
        self.assertEqual(r["limit_before_mbit"], 19.0)
        r = RC.adaptation(self.pts([19.0] * 8), [{"t": 101.0, "line_mbit": 10.0, "direction": "down"}])[0]
        self.assertIsNone(r["adapt_s"])

    def test_limit_changes_and_steady(self):
        pts = self.pts([10.0, 10.0, 10.5, 10.5, 10.0] + [10.0] * 40)
        out = RC.limit_changes(pts, [], now=150.0)
        self.assertEqual(out["down"]["changes"], 2)
        self.assertTrue(out["down"]["line_steady"])

    def test_events_validated(self):
        rc = RC.RunContext(CT.CFG.load(None))
        self.assertIsNotNone(rc.add("line_step", {"line_mbit": "x"})[1])
        self.assertIsNotNone(rc.add("bogus", {})[1])
        e, err = rc.add("phase", {"phase": "load"})
        self.assertIsNone(err)
        self.assertEqual(rc.snapshot()["phase"]["name"], "load")
        self.assertEqual(rc.snapshot()["topology"]["data_kind"], "emulated")

    def test_export_csv_has_units_and_gaps(self):
        from history import UNITS
        rows = [(100.0, 20.0), (101.0, None), (105.0, 22.0)]
        ctype, text = RC.export({"run_id": "r", "start": 99.0, "end": 105.0}, ["t", "rtt_ms"], rows,
                                [(101.0, "commit", "KEPT")], UNITS, "csv")
        self.assertEqual(ctype, "text/csv")
        self.assertIn("# column rtt_ms: unit=ms", text)
        self.assertIn("# gaps: [[101.0, 105.0]]", text)
        body = [r for r in csv.reader(io.StringIO(text)) if r and not r[0].startswith("#")]
        self.assertEqual(body[2], ["101.0", ""])                      # missing stays empty, never 0
        ctype, text = RC.export({"run_id": "r", "start": 99.0, "end": 105.0}, ["t", "rtt_ms"], rows, [], UNITS, "json")
        self.assertEqual(json.loads(text)["meta"]["null_counts"]["rtt_ms"], 1)


class HistoryV2Tests(unittest.TestCase):
    def test_device_rows_and_probe_series(self):
        t = [10_000.0]
        h = History(os.path.join(tempfile.mkdtemp(), "h.sqlite"), clock=lambda: t[0])
        h.device_rows(9990.0, 10.0, [("mac:a", 1e6, 2e5, 5, 0, "wifi"), ("mac:b", 3e6, 0.0, 5, 0, "wifi")])
        b = h.device_bytes("mac:a", 9000.0, 10_000.0)
        self.assertEqual((b["device"]["down"], b["all_down"]), (1e6, 4e6))
        s = h.device_series("mac:a", "1h")
        self.assertAlmostEqual(s["points"][0]["down_mbit"], 0.8)
        h.client_probe({"t": 9995.0, "client": "10.42.0.23", "target_kind": "gateway", "target": "10.42.0.1",
                        "median_ms": 3.0, "p95_ms": 9.0, "jitter_ms": 1.0, "loss_pct": 0.0, "sent": 10,
                        "received": 10, "window_s": 10})
        self.assertEqual(len(h.probe_series(["10.42.0.23"], "1h")["reports"]), 1)
        h.record({"t": 9999.0, "rtt_ms": 20, "queue": {"down": {"backlog": 1500, "delay": 3.2, "drops": 0, "ecn": 2}}})
        cols, rows, _ = h.export_rows(9000.0, 10_000.0)
        r = dict(zip(cols, rows[0]))
        self.assertEqual((r["qbk_down"], r["qecn_down"], r["qdrops_down"]), (1500.0, 2.0, 0.0))
        self.assertIsNone(r["qbk_up"])


def fake_ctl():
    """A Controller with real ledger / marker logic but no sockets, no tc and no threads."""
    c = object.__new__(CT.Controller)
    c.cfg = CT.CFG.load(None)
    c.cfg.update({"marker": "nft", "lan_prefixes": ["10.42.0.0/24"]})
    c.lan = [ipaddress.ip_network("10.42.0.0/24")]
    c.a = SimpleNamespace(plan_down=20.0, plan_up=4.0, min_down=2.0, min_up=1.0, logdir=tempfile.mkdtemp())
    c.lock = threading.RLock()
    c.ledger, c.decisions, c.receipts = Ledger(), deque(maxlen=20), deque(maxlen=100)
    c.dec_log, c.history = open(os.devnull, "w"), None
    c.marker = mock.Mock()
    c.marker.set_group.return_value = (True, "")
    c.intent, c.auto, c.pending, c.safe_until, c.policy = None, [], None, 0.0, {"autorate": True}
    c.health, c.rollback_times, c.auto_pause_until, c.watch = deque(), deque(), 0.0, None
    c.dirs = {"down": SimpleNamespace(ach_hist=deque(), rate_kbit=19000.0, dev="ap0"),
              "up": SimpleNamespace(ach_hist=deque(), rate_kbit=3800.0, dev="wlo1")}
    c.lane_counters = lambda: None
    c.qtel = QT.QueueTelemetry({"down": "ap0", "up": "wlo1"})
    c.probes, c.inventory, c.metrics = CP.ClientProbes(), None, deque()
    c.state_dir = tempfile.mkdtemp()
    return c


class ClassifierReleaseTests(unittest.TestCase):
    """POST /classifier {"release": true}: the impact test's arms must not inherit the previous arm's protection."""
    def test_release_clears_auto_keeps_intent_and_restarts_decisions(self):
        import flowwatch as FW
        c = fake_ctl()
        c.watch = FW.FlowWatch("lo", c.lan, tempfile.mkdtemp())
        c.watch.flows[("tcp", "10.42.0.31", 50000, "1.2.3.4", 9339)] = {"label": "interactive", "streak": 5,
                                                                       "rt_hits": 5, "sticky": "interactive",
                                                                       "bulk_run": 0, "votes": []}
        c.api_intent({"hosts": ["10.42.0.5"], "minutes": 1, "who": "dashboard"})
        rid = c.ledger.new("auto", "detector", [{"host": "10.42.0.31", "proto": 6, "port": 50000}], "game", 2)
        c.auto = [{"host": "10.42.0.31", "proto": 6, "port": 50000, "rid": rid}]
        c.marker.set_group.reset_mock()
        code, res = c.api_classifier({"mode": "rules", "release": True, "who": "test"})   # same mode: still releases
        self.assertEqual(code, 200)
        self.assertEqual(res["released"], ["10.42.0.31 tcp:50000"])
        self.assertEqual(c.auto, [])
        c.marker.set_group.assert_called_once_with("auto", [])
        self.assertIsNotNone(c.intent)                                   # the user's own request is untouched
        self.assertIsNone(c.watch.flows[("tcp", "10.42.0.31", 50000, "1.2.3.4", 9339)]["sticky"])
        self.assertEqual(c.ledger.get(rid)["state"], "released")
        code, res = c.api_classifier({"mode": "rules"})                  # without release: nothing changes
        self.assertEqual((code, res["released"]), (200, []))

    def test_auto_protect_switches_live_without_mode(self):
        """4-arm test: automatic protection on/off per arm, live; the classifier mode is kept when not given."""
        import flowwatch as FW
        c = fake_ctl()
        c.watch = FW.FlowWatch("lo", c.lan, tempfile.mkdtemp())
        c.cfg["detect"]["auto_protect"] = False
        code, res = c.api_classifier({"auto_protect": True, "who": "intent_ab"})
        self.assertEqual((code, res["auto_protect"]), (200, True))
        self.assertTrue(c.cfg["detect"]["auto_protect"])
        self.assertEqual(c.watch.mode, "rules")
        code, res = c.api_classifier({"auto_protect": False, "release": True})
        self.assertEqual((code, res["auto_protect"]), (200, False))
        code, res = c.api_classifier({"auto_protect": "yes"})
        self.assertEqual(code, 400)


class ControllerLedgerTests(unittest.TestCase):
    def test_manual_request_kept_then_expired_with_scope(self):
        c = fake_ctl()
        code, res = c.api_intent({"hosts": ["10.42.0.5"], "minutes": 1, "who": "dashboard"})
        self.assertEqual(code, 200)
        rid = res["ledger_id"]
        rules = c.marker.set_group.call_args[0][1]
        self.assertEqual(rules, [{"host": "10.42.0.5", "proto": 17, "port": None, "rid": rid}])
        c.verify(time.time() + CT.VERIFY_S + 0.1)
        e = c.ledger.get(rid)
        self.assertEqual([s["stage"] for s in e["stages"]], ["requested", "applied", "kept"])
        self.assertEqual(e["state"], "active")
        pr = c.priority_for(["10.42.0.5"], [{"flow": "call", "home": "10.42.0.5", "proto": "udp", "home_port": 5},
                                            {"flow": "dl", "home": "10.42.0.5", "proto": "tcp", "home_port": 443}])
        self.assertEqual([f["protected"] for f in pr["flows"]], [True, False])
        self.assertIn("Manual: all UDP of 10.42.0.5", pr["summary"])
        c.api_cancel_intent()
        self.assertEqual(c.ledger.get(rid)["state"], "cancelled")

    def test_refused_request_is_recorded(self):
        c = fake_ctl()
        c.safe_until = time.time() + 60
        code, res = c.api_intent({"hosts": ["10.42.0.5"], "minutes": 1})
        self.assertEqual(code, 409)
        self.assertEqual(c.ledger.get(res["ledger_id"])["state"], "failed")

    def test_guard_switch_off_ends_entries(self):
        c = fake_ctl()
        c.api_intent({"hosts": ["10.42.0.5"], "minutes": 1})
        c.pending = None
        c.drop_priority(time.time(), "intent guard: x", "receipt text")
        self.assertEqual(c.ledger.snapshot()["entries"][0]["state"], "switched_off")

    def _guard_run(self, slower_ago):
        """Automatic protection on, the lane drops 5% of its packets in every 5 s check; the line got slower
        slower_ago seconds before the first check. Returns the controller after 3 checks."""
        c = fake_ctl()
        c.guard = None
        for d in c.dirs.values():
            d.slower_t = -1e9
        now = time.time()
        c.dirs["down"].slower_t = now - slower_ago
        c.auto = [{"host": "10.42.0.54", "proto": 17, "port": 54910, "label": "interactive"}]
        counts = iter([(1000, 0), (1950, 50), (2900, 100), (3850, 150)])
        c.lane_counters = lambda: next(counts)
        for k in range(4):
            c.intent_guard(now + 5.0 * k)
        return c

    def test_guard_keeps_protection_right_after_a_line_drop(self):
        c = self._guard_run(slower_ago=2.0)             # 3 checks within 30 s of the drop: lane loss = the line
        self.assertTrue(c.auto)
        self.assertTrue(any(d["event"] == "guard_hold" for d in c.decisions))
        self.assertLess(c.auto_pause_until, time.time())

    def test_guard_still_switches_off_without_a_line_drop(self):
        c = self._guard_run(slower_ago=600.0)
        self.assertEqual(c.auto, [])
        self.assertTrue(any("SWITCHED OFF" in (d.get("receipt") or "") for d in c.decisions))

    def test_guard_switches_off_once_the_grace_is_over(self):
        c = self._guard_run(slower_ago=25.0)            # grace ends at the 2nd check: two lossy checks after it
        self.assertEqual(c.auto, [])

    def test_client_probe_attributed_by_source_address(self):
        c = fake_ctl()
        code, _ = c.api_client_probe("8.8.8.8", {})
        self.assertEqual(code, 403)
        code, r = c.api_client_probe("10.42.0.23", {"target_kind": "gateway", "target": "10.42.0.1",
                                                    "samples_ms": [2.0, 3.0, 2.5]})
        self.assertEqual((code, r["client"], r["median_ms"]), (200, "10.42.0.23", 2.5))

    def test_settings_mirror_live_constants(self):
        c = fake_ctl()
        s = c.settings()
        self.assertEqual(s["controller"]["AUTO_MIN_CONF"], CT.AUTO_MIN_CONF)
        self.assertEqual(s["controller"]["FLOOR_SHARE"], CT.FLOOR_SHARE)


if __name__ == "__main__":
    unittest.main()
