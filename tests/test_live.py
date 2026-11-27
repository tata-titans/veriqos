"""Offline tests for live mode, dashboard metrics and the line laptop tool (no root, no namespaces).
Run: python3 -m unittest discover -s tests"""
import json, os, subprocess, sys, tempfile, threading, time, unittest
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "veriqos"))
sys.path.insert(0, os.path.join(ROOT, "line"))
import controller as CT       # noqa: E402
import line as LN             # noqa: E402


class FairnessTests(unittest.TestCase):
    def test_slow_device_is_kept(self):           # AUD-01: 10000 + 50 kbit/s must not collapse to one device
        self.assertAlmostEqual(CT.jain([10000, 50]), (10050 ** 2) / (2 * (10000 ** 2 + 50 ** 2)), places=6)
        self.assertLess(CT.jain([10000, 50]), 0.51)

    def test_stalled_device_counts_as_zero(self):
        self.assertAlmostEqual(CT.jain([8000, 0]), 0.5)
        self.assertAlmostEqual(CT.jain([5000, 5000, 0]), 2 / 3)

    def test_undefined_cases(self):
        self.assertIsNone(CT.jain([5000]))
        self.assertIsNone(CT.jain([0, 0]))
        self.assertAlmostEqual(CT.jain([3000, 3000, 3000]), 1.0)


class JitterMosTests(unittest.TestCase):
    def test_reflectors_never_mixed(self):
        # two steady reflectors with different normal delays: no jitter, although they alternate in arrival order
        self.assertAlmostEqual(CT.jitter_ms({"a": [0.020] * 10, "b": [0.030] * 10}), 0.0)
        self.assertAlmostEqual(CT.jitter_ms({"a": [0.020, 0.022, 0.020]}), 2.0)
        self.assertIsNone(CT.jitter_ms({"a": [0.02]}))

    def test_mos_ordering(self):
        good, bad, lossy = CT.mos_estimate(30, 2, 0), CT.mos_estimate(400, 30, 0), CT.mos_estimate(30, 2, 5)
        self.assertGreater(good, 4.3)
        self.assertLess(bad, good)
        self.assertLess(lossy, good)
        self.assertGreaterEqual(CT.mos_estimate(5000, 500, 100), 1.0)


def fake_controller(tins_by_dev, snapshot=()):
    """A Controller with just what metrics_tick needs (no sockets, no tc)."""
    c = object.__new__(CT.Controller)
    c.metrics, c.p_sent, c.p_got, c.rtt_acc, c.m_prev = deque(maxlen=10), deque(), set(), [], None
    c.metrics_log = open(os.devnull, "w")
    d = mock.Mock(delta_ms=1.0, rate_kbit=20000.0, dev="lan0"); d.tx_bytes.return_value = 1000
    u = mock.Mock(delta_ms=0.5, rate_kbit=4000.0, dev="wan0"); u.tx_bytes.return_value = 500
    c.dirs = {"down": d, "up": u}
    c.cake_tins = lambda dev: tins_by_dev.get(dev)
    c.watch = mock.Mock() if snapshot is not None else None
    if c.watch:
        c.watch.snapshot.return_value = list(snapshot)
    return c


class MetricsTickTests(unittest.TestCase):
    def test_unavailable_is_null_not_zero(self):   # AUD-01: missing CAKE stats / jitter / loss are not 0
        c = fake_controller({}, snapshot=None)
        c.metrics_tick(100.0)
        c.metrics_tick(101.0)
        p = c.metrics[-1]
        self.assertIsNone(p["queue_ms"]["down"])
        self.assertIsNone(p["cake_drop_pct"]["down"])
        self.assertIsNone(p["rtt_ms"]); self.assertIsNone(p["jitter_ms"]); self.assertIsNone(p["probe_loss_pct"])
        self.assertIsNone(p["mos"])
        self.assertEqual(p["mbit"]["down"], 0.0)   # the byte counter WAS read: zero traffic is a measured zero

    def test_no_packets_means_unknown_drop_rate(self):
        tins = [{"sent_packets": 10, "drops": 0, "backlog_bytes": 2500}]
        c = fake_controller({"lan0": tins, "wan0": tins}, snapshot=None)
        c.metrics_tick(100.0); c.metrics_tick(101.0)
        p = c.metrics[-1]
        self.assertIsNone(p["cake_drop_pct"]["down"])
        self.assertEqual(p["queue_ms"]["down"], 1.0)   # 2500 B * 8 / 20000 kbit/s = 1 ms

    def test_stalled_download_shows_in_fairness(self):
        snap = [{"home": "10.0.1.20", "label": "bulk", "kbit_s": 9000, "age_s": 0.5},
                {"home": "10.0.1.30", "label": "bulk", "kbit_s": 6000, "age_s": 7.0},    # stalled: last seen 7 s ago
                {"home": "10.0.1.10", "label": "interactive", "kbit_s": 80, "age_s": 0.5}]
        c = fake_controller({}, snapshot=snap)
        c.metrics_tick(100.0)
        p = c.metrics[-1]
        self.assertEqual(p["bulk_devices"], 2)
        self.assertAlmostEqual(p["fairness"], 0.5)
        self.assertEqual(p["slowest_bulk_mbit"], 0.0)


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(403); self.send_header("Content-Length", "9"); self.end_headers(); self.wfile.write(b"forbidden")

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0)); self.rfile.read(n)
        self.send_response(403); self.send_header("Content-Length", "0"); self.end_headers()


class WebProbeTests(unittest.TestCase):
    """AUD-01: HTTP errors must not count as traffic; a run with no traffic is FAILED."""
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_port}/x"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def run_web(self, *extra):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "web.csv")
            r = subprocess.run([sys.executable, os.path.join(ROOT, "veriqos", "probe.py"), "web", "--url", self.url,
                                "--streams", "2", "--duration", "1.5", "--out", out, *extra],
                               capture_output=True, text=True, timeout=30)
            return r.returncode, json.load(open(out + ".summary.json"))

    def test_download_403_fails(self):
        rc, s = self.run_web()
        self.assertEqual(rc, 3); self.assertFalse(s["ok"]); self.assertEqual(s["bytes"], 0); self.assertGreater(s["errors"], 0)

    def test_upload_403_counts_nothing(self):
        rc, s = self.run_web("--upload", "--upload-mb", "1")
        self.assertEqual(rc, 3); self.assertEqual(s["bytes"], 0); self.assertIn("HTTP 403", s["first_errors"][0])


def fake_live_run(d, mode, failed=None, t0=1000.0, rtt=lambda t: 0.025):
    os.makedirs(d)
    events = [{"t": 10.0, "what": "download"}, {"t": 30.0, "what": "line 8 4"}, {"t": 60.0, "what": "line 20 4"}]
    json.dump({"scenario": "live_drop", "about": "fake live drop", "mode": mode, "t0": t0, "duration": 80,
               "plan_mbit": [20, 4], "events": events, "capacity_down_mbit": [[0, 20], [30, 8], [60, 20]],
               "params": {}, "live": True, "line": "vm", "failed": failed,
               "emulation": "Real internet (test fixture); line cap EMULATED", "keep_awake": False},
              open(os.path.join(d, "meta.json"), "w"))
    if failed:
        return
    with open(os.path.join(d, "call.csv"), "w") as f:
        f.write("seq,t_send,t_server,t_recv\n")
        for i in range(4000):
            t = i * 0.02
            f.write(f"{i},{t0 + t:.3f},,{t0 + t + rtt(t):.4f}\n")
    with open(os.path.join(d, "download_counter.csv"), "w") as f:
        f.write("t,rx_bytes,tx_bytes\n")
        b = 0
        for i in range(400):
            t = i * 0.2
            b += int((18 if t < 30 or t >= 60 else 7.5) * 1e6 / 8 * 0.2) if t >= 10 else 0
            f.write(f"{t0 + t:.3f},{b},0\n")


class LiveReportTests(unittest.TestCase):
    def test_live_drop_report(self):
        with tempfile.TemporaryDirectory() as root:
            fake_live_run(os.path.join(root, "fifo", "run1"), "fifo", rtt=lambda t: 0.025 + (0.2 if t >= 12 else 0))
            fake_live_run(os.path.join(root, "veriqos", "run1"), "veriqos")
            fake_live_run(os.path.join(root, "veriqos", "run2"), "veriqos", failed="download traffic failed: HTTP 403")
            r = subprocess.run([sys.executable, os.path.join(ROOT, "make_report.py"), root],
                               capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr[-2000:])
            md = open(os.path.join(root, "summary.md")).read()
            self.assertIn("MEASURED on the real internet", md)
            self.assertIn("FAILED runs, left out", md)
            self.assertIn("HTTP 403", md)
            self.assertIn("Back to 18 Mbit/s", md)               # 90% of the 20 Mbit/s cap, not the lab's 90
            self.assertNotIn("Line-speed estimate", md)          # no speed bursts in real-router mode
            self.assertTrue(os.path.exists(os.path.join(root, "timeline.png")))


class LineToolTests(unittest.TestCase):
    def test_plan_in_vm_namespace(self):
        ln = LN.Line("w-in", "w-out", netns="vq-wan", delay_ms=0, buffer_pkts=1000)
        cmds = ln.plan(20, 4.5)
        self.assertEqual(cmds[0], ["ip", "netns", "exec", "vq-wan", "tc", "qdisc", "replace", "dev", "w-in", "root",
                                   "netem", "rate", "20000kbit", "delay", "0ms", "limit", "1000"])
        self.assertIn("4500kbit", cmds[1])

    def test_plan_on_line_laptop_keeps_upload(self):
        cmds = LN.Line("wlp2s0", "enp1s0").plan(10, None)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0][:6], ["tc", "qdisc", "replace", "dev", "wlp2s0", "root"])

    def test_bad_speed_rejected(self):
        with self.assertRaises(ValueError):
            LN.Line("a", "b").plan(0, 5)
        with self.assertRaises(ValueError):
            LN.Line("a", "b").plan(5000, 5)

    def kernel(self, fail_on=(), roots=None):
        """A fake tc: root qdisc per device; 'replace' installs netem (unless the device is in fail_on)."""
        roots = roots or {"wlp": ("mq", "0:"), "enp": ("fq_codel", "0:")}
        k = {"roots": dict(roots), "calls": []}
        R = lambda rc=0, out="", err="": mock.Mock(returncode=rc, stdout=out, stderr=err)

        def run(c):
            k["calls"].append(c)
            c = c[c.index("tc") + 1:]
            if c[0] == "-j":
                kind, h = k["roots"][c[-1]]
                return R(out=json.dumps([{"kind": kind, "handle": h, "root": True}]))
            dev = c[c.index("dev") + 1]
            if c[1] == "replace":
                if dev in fail_on:
                    return R(2, err="RTNETLINK answers: No such device")
                k["roots"][dev] = ("netem", "8001:"); return R()
            if c[1] == "del":
                if dev in fail_on:
                    return R(2, err="RTNETLINK answers: Operation not permitted")
                k["roots"][dev] = ("fq_codel", "0:"); return R()
            return R()
        return k, run

    def line(self, run, state):
        ln = LN.Line("wlp", "enp"); ln.run = run
        return ln

    def with_state(self):
        d = tempfile.mkdtemp()
        return mock.patch.object(LN, "STATE", os.path.join(d, "line.json"))

    def test_set_is_all_or_nothing(self):          # AUD-02: second interface fails -> first one put back
        k, run = self.kernel(fail_on=("enp",))
        with self.with_state():
            ln = self.line(run, None)
            with self.assertRaises(RuntimeError) as e:
                ln.set(20, 5)
            self.assertIn("rolled back", str(e.exception))
            self.assertEqual(k["roots"]["wlp"][1], "0:")          # back to the kernel default
            self.assertFalse(ln.read()["capped"])

    def test_set_refuses_foreign_queue(self):     # e.g. SQM's cake on the laptop: never replaced
        k, run = self.kernel(roots={"wlp": ("cake", "8005:"), "enp": ("fq_codel", "0:")})
        with self.with_state():
            with self.assertRaises(RuntimeError) as e:
                self.line(run, None).set(20, 5)
            self.assertIn("did not install", str(e.exception))
            self.assertFalse(any("replace" in c for c in k["calls"]))

    def test_off_reports_failure_and_keeps_state(self):   # AUD-02: off must not claim success
        k, run = self.kernel()
        with self.with_state():
            ln = self.line(run, None)
            ln.set(20, 5)
            k2_fail = ("wlp", "enp")
            ln.run = self.kernel(fail_on=k2_fail, roots=k["roots"])[1]
            with self.assertRaises(RuntimeError):
                ln.off()
            self.assertTrue(ln.read()["capped"])

    def test_set_then_off_round_trip(self):
        k, run = self.kernel()
        with self.with_state():
            ln = self.line(run, None)
            st = ln.set(20, 5)
            self.assertTrue(st["capped"]); self.assertEqual(k["roots"]["enp"][0], "netem")
            ln.set(8)                                             # drop: upload kept at 5
            self.assertEqual(ln.read()["up_mbit"], 5.0)
            ln.off()
            self.assertEqual(k["roots"], {"wlp": ("fq_codel", "0:"), "enp": ("fq_codel", "0:")})
            self.assertFalse(ln.read()["capped"])

    def test_trace(self):
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False) as f:
            f.write("t_s,down_mbit,up_mbit\n10,20,\n0,100,20\n")
        rows = LN.load_trace(f.name)
        os.unlink(f.name)
        self.assertEqual(rows, [(0.0, 100.0, 20.0), (10.0, 20.0, None)])


if __name__ == "__main__":
    unittest.main()
