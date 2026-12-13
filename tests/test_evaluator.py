"""The Evaluator page back end (veriqos/evaluator.py): the brief's three tests, LAB and REAL.

LAB: fake lab runs (the same files run_experiment.py writes) -> the numbers, the pass rule, and a whole test driven
by a stand-in for run_experiment.py (no namespaces needed). REAL: a whole run through the Test page's runner against
the fake gateway of test_intent_ab.py."""
import copy
import json
import os
import random
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "veriqos"))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import evaluator as E                            # noqa: E402

try:
    import matplotlib                            # noqa: F401  (make_report.py needs it)
    HAVE_MPL = True
except ImportError:
    HAVE_MPL = False

SCEN = {"call_dl": {"duration": 60, "events": [[10.0, "download"]], "cap": [[0, 100]], "plan": [100, 20]},
        "drop": {"duration": 80, "events": [[10.0, "download"], [30.0, "wan 20 20"], [60.0, "wan 100 20"]],
                 "cap": [[0, 100], [30.0, 20], [60.0, 100]], "plan": [100, 20]},
        "household": {"duration": 80, "events": [[0.0, "game"], [5.0, "tvs"], [10.0, "download"], [30.0, "wan 20 20"],
                                                 [60.0, "wan 100 20"]],
                      "cap": [[0, 100], [30.0, 20], [60.0, 100]], "plan": [100, 20]}}


def fake_lab_run(d, scenario, mode, t0=1.8e9):
    """The files of one finished run_experiment.py run. The normal router (fifo) builds a big queue once the
    download runs; VeriQoS keeps the call within a few ms."""
    sc = SCEN[scenario]
    D = sc["duration"]
    os.makedirs(d, exist_ok=True)
    bad = mode == "fifo"
    rnd = random.Random(f"{d}")

    def cap(t):
        return E.capacity_at(sc["cap"], t)

    def extra(t):
        if t < 10:
            return 0.0
        slow = cap(t) < 50
        if bad:
            return 0.45 if slow else 0.12
        return 0.004 if not slow or t > 33 else 0.03
    json.dump({"scenario": scenario, "about": "fixture", "mode": mode, "t0": t0, "duration": D,
               "plan_mbit": sc["plan"], "events": [{"t": t, "what": w} for t, w in sc["events"]],
               "capacity_down_mbit": sc["cap"], "params": {"video_size": 1200}, "keep_awake": False,
               "devices": None, "emulation": "fixture"}, open(os.path.join(d, "meta.json"), "w"))
    with open(os.path.join(d, "call.csv"), "w") as f:
        f.write("seq,t_send,t_server,t_recv\n")
        for i in range(D * 50):
            t = i * 0.02
            lost = bad and t > 31 and rnd.random() < 0.02
            f.write(f"{i},{t0 + t:.4f},," + ("" if lost else f"{t0 + t + 0.02 + extra(t) + rnd.random() * 0.002:.5f}") + "\n")
    with open(os.path.join(d, "download_counter.csv"), "w") as f:
        f.write("t,rx_bytes,tx_bytes\n")
        b = 0
        for i in range(D * 5):
            t = i * 0.2
            if t >= 10:
                b += int(cap(t) * (0.97 if bad else 0.92) * 1e6 / 8 * 0.2)
            f.write(f"{t0 + t:.3f},{b},0\n")
    ivs = [{"sum": {"start": i, "bits_per_second": cap(10 + i) * (0.5 if scenario == "household" else 0.9) * 1e6}}
           for i in range(D - 11)]
    json.dump({"intervals": ivs}, open(os.path.join(d, "iperf3.json"), "w"))
    if scenario == "call_dl":
        with open(os.path.join(d, "video.csv"), "w") as f:
            f.write("seq,frame,t_send,t_recv,expected_packets\n")
            for i in range(D * 200):
                t = i * 0.005
                f.write(f"{i},{i // 8},{t0 + t:.4f},{t0 + t + 0.02 + extra(t):.5f},{D * 200}\n")
    if scenario == "household":
        with open(os.path.join(d, "game.csv"), "w") as f:
            f.write("seq,t_send,t_server,t_recv\n")
            for i in range(D * 60):
                t = i / 60
                f.write(f"{i},{t0 + t:.4f},,{t0 + t + 0.02 + extra(t):.5f}\n")
        for k in (1, 2, 3):
            with open(os.path.join(d, f"tv{k}.csv"), "w") as f:
                f.write("chunk,t_sched,t_req,t_done,deadline,bytes,chunk_bytes,late\n")
                for c in range(18):
                    ts = 5 + 4 * c
                    late = bad and 30 <= ts < 60 and k == 1
                    took = 4.5 if late else 1.0 + 0.1 * k
                    f.write(f"{c},{t0 + ts:.3f},{t0 + ts:.3f},{t0 + ts + took:.3f},{t0 + ts + 4:.3f},1500000,1500000,"
                            f"{1 if late else 0}\n")
    with open(os.path.join(d, "eval_queue.jsonl"), "w") as f:
        for i in range(D):
            t = float(i)
            line_b = int(cap(t) * 1e6 / 8 * extra(t)) if bad else 3000
            f.write(json.dumps({"t": t0 + t, "line_b": line_b, "cake_ms": None if bad else 2.5}) + "\n")


FAKE_RUNEXP = r'''
import os, sys, time, json
sys.path.insert(0, {tests!r})
from test_evaluator import fake_lab_run
a = sys.argv[1:]
scenario, root = a[0], a[a.index("--root") + 1]
reps = int(a[a.index("--repeats") + 1])
modes = a[a.index("--modes") + 1:]
modes = modes[:modes.index("--no-report")] if "--no-report" in modes else modes
for r in range(1, reps + 1):
    for m in modes:
        d = os.path.join(root, m, f"run{{r}}")
        os.makedirs(d, exist_ok=True)
        time.sleep(0.3)
        with open(os.path.join(d, "call_live.csv"), "w") as f:
            f.write(f"# t0={{time.time():.3f}}\nt,sent,recv,med_ms,p95_ms,max_ms\n0.5,50,50,21.0,22.0,23.0\n1.5,50,50,140.0,160.0,170.0\n")
        time.sleep(0.6)
        fake_lab_run(d, scenario, m)
print("fake run_experiment done")
'''


class LabNumbers(unittest.TestCase):
    def test_metrics_per_test_and_rule(self):
        with tempfile.TemporaryDirectory() as root:
            for tid, sc in (("t1", "call_dl"), ("t2", "drop"), ("t3", "household")):
                for m in ("fifo", "veriqos"):
                    fake_lab_run(os.path.join(root, tid, m), sc, m)
                if not HAVE_MPL:
                    continue
                got = {m: E.lab_metrics(tid, os.path.join(root, tid, m)) for m in ("fifo", "veriqos")}
                spec = E.TEST_BY_ID[tid]["lab"]
                keys = {mt["key"] for mt in spec["metrics"]}
                for m in got:
                    self.assertEqual(set(got[m]["metrics"]), keys, (tid, m))
                    self.assertTrue(got[m]["series"]["delay"] and got[m]["series"]["mbit"])
                for k in spec["primary"]:
                    self.assertLess(got["veriqos"]["metrics"][k], got["fifo"]["metrics"][k], (tid, k))
                self.assertIsNone(got["fifo"]["metrics"]["q_cake"])           # no queue control: no router queue
                self.assertGreater(got["fifo"]["metrics"]["q_line"], got["veriqos"]["metrics"]["q_line"])
                rounds = {"1": {m: {"state": "done", "metrics": got[m]["metrics"]} for m in got},
                          "2": {m: {"state": "done", "metrics": got[m]["metrics"]} for m in got}}
                v = E.verdict(E.TEST_BY_ID[tid], "lab", rounds)
                self.assertEqual((v["status"], v["rounds"]), ("PASS", 2), v)
                ov = E.overall(E.TEST_BY_ID[tid], "lab", rounds, ["fifo", "veriqos"])
                self.assertEqual(ov["rounds"], [1, 2])
            if HAVE_MPL:
                t3 = E.lab_metrics("t3", os.path.join(root, "t3", "fifo"))["metrics"]
                self.assertGreater(t3["tv_late"], 0)
                self.assertLess(t3["tv_fair"], 1.0)

    def test_rule_edges(self):
        t = E.TEST_BY_ID["t2"]
        ok = {"call_p95_drop": 5, "dl_after": 90}
        bad = {"call_p95_drop": 400, "dl_after": 95}
        rounds = {"1": {"fifo": {"metrics": bad}, "veriqos": {"metrics": ok}},
                  "2": {"fifo": {"metrics": bad}, "veriqos": {"metrics": dict(ok, call_p95_drop=500)}}}
        v = E.verdict(t, "lab", rounds)
        self.assertEqual(v["status"], "NOT MET")                  # lab: better in EVERY round
        self.assertIn("1 of 2", v["lines"][0])
        starve = {"1": {"fifo": {"metrics": bad}, "veriqos": {"metrics": dict(ok, dl_after=40)}}}
        self.assertEqual(E.verdict(t, "lab", starve)["status"], "NOT MET")   # guardrail: 40 < 0.8 x 95
        self.assertIsNone(E.verdict(t, "lab", {"1": {"fifo": {"metrics": bad}}}))
        tr = E.TEST_BY_ID["t1"]
        r1 = {"1": {"off": {"metrics": {"call_p95": 300, "dl_mbit": 8}}, "auto": {"metrics": {"call_p95": 80, "dl_mbit": 7}}}}
        self.assertEqual(E.verdict(tr, "real", r1)["status"], "INDICATIVE")
        r3 = dict(r1, **{"2": r1["1"], "3": {"off": {"metrics": {"call_p95": 70, "dl_mbit": 8}},
                                           "auto": {"metrics": {"call_p95": 90, "dl_mbit": 7}}}})
        self.assertEqual(E.verdict(tr, "real", r3)["status"], "PASS")       # real: n-1 of n rounds

    def test_queue_sample_parser(self):
        netem = json.dumps([{"kind": "netem", "handle": "8001:", "backlog": 150000, "qlen": 100}])
        cake = json.dumps([{"kind": "cake", "backlog": 3000, "tins": [{"avg_delay_us": 900}, {"avg_delay_us": 2500}]}])
        self.assertEqual(E.parse_tc_queue(netem, cake), {"line_b": 150000, "line_q": 100, "cake_ms": 2.5, "cake_b": 3000})
        self.assertEqual(E.parse_tc_queue("", "not json"), {"line_b": None, "line_q": None, "cake_ms": None, "cake_b": None})

    @unittest.skipUnless(HAVE_MPL, "make_report.py needs matplotlib")
    def test_call_dl_report(self):
        import subprocess
        with tempfile.TemporaryDirectory() as root:
            for m in ("fifo", "veriqos"):
                fake_lab_run(os.path.join(root, m, "run1"), "call_dl", m)
            r = subprocess.run([sys.executable, os.path.join(ROOT, "make_report.py"), root], capture_output=True,
                               text=True, timeout=180)
            self.assertEqual(r.returncode, 0, r.stderr[-1500:])
            md = open(os.path.join(root, "summary.md")).read()
            self.assertIn("during the download", md)
            self.assertTrue(os.path.exists(os.path.join(root, "timeline.png")))


@unittest.skipUnless(HAVE_MPL, "make_report.py needs matplotlib")
class LabWholeTest(unittest.TestCase):
    """A whole LAB test from the page's point of view, with a stand-in for run_experiment.py."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.fake = os.path.join(self.tmp, "fake_runexp.py")
        with open(self.fake, "w") as f:
            f.write(FAKE_RUNEXP.format(tests=HERE))
        self.old = E.RUNEXP, E.POLL_S
        E.RUNEXP, E.POLL_S = self.fake, 0.2
        self.ev = E.Evaluator(os.path.join(self.tmp, "runs"), standalone=True)
        self.ev._lab_check = ""                    # this machine may have no namespaces: the stand-in needs none

    def tearDown(self):
        E.RUNEXP, E.POLL_S = self.old

    def test_start_live_rounds_report(self):
        orig = self.ev.lab_check
        self.ev.lab_check = lambda fresh=False: None
        code, r = self.ev.start({"test": "t1", "kind": "lab", "rounds": 2, "setups": ["fifo", "veriqos", "cake_low"]})
        self.assertEqual(code, 400)                          # cake_low is not a setup of test 1
        self.assertEqual(self.ev.start({"test": "t1", "kind": "lab", "setups": ["veriqos"]})[0], 400)   # no baseline
        code, r = self.ev.start({"test": "t1", "kind": "lab", "rounds": 2, "setups": ["veriqos", "fifo"]})
        self.assertEqual(code, 200, r)
        self.assertEqual(self.ev.start({"test": "t1", "kind": "lab"})[0], 409)        # one at a time
        seen_live = None
        t_end = time.time() + 60
        while time.time() < t_end:
            st = self.ev.state()
            a = st["active"]
            if a.get("live") and a["live"].get("series", {}).get("delay"):
                seen_live = seen_live or a["live"]
            if a["state"] in ("done", "failed", "stopped"):
                break
            time.sleep(0.1)
        self.assertEqual(a["state"], "done", a.get("error"))
        self.assertIsNotNone(seen_live)
        self.assertEqual(seen_live["round"], 1)
        self.assertEqual(seen_live["setup"], "fifo")         # normal router first in every round
        self.assertEqual(a["setups"], ["fifo", "veriqos"])     # left to right
        self.assertEqual(sorted(a["rounds"]), ["1", "2"])
        self.assertTrue(all(c["state"] == "done" for rd in a["rounds"].values() for c in rd.values()))
        self.assertEqual(a["verdict"]["status"], "PASS")
        self.assertEqual(a["overall"]["rounds"], [1, 2])
        self.assertIn("summary.md", a["files"])
        self.assertIn("LAB", a["labels"])
        self.assertTrue(any("EMULATED" in x for x in a["labels"]))
        # saved and readable back; files and zip by id only
        runs = self.ev.runs()
        self.assertEqual(runs[0]["id"], a["id"])
        code, ctype, data, _ = self.ev.http_get("/eval/run", {"id": [a["id"]]})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(data)["verdict"]["status"], "PASS")
        self.assertEqual(self.ev.http_get("/eval/file", {"id": [a["id"]], "name": ["../../etc/passwd"]})[0], 404)
        self.assertEqual(self.ev.http_get("/eval/zip", {"id": ["../x"]})[0], 404)
        code, ctype, data, fn = self.ev.http_get("/eval/zip", {"id": [a["id"]]})
        self.assertEqual((code, ctype, fn), (200, "application/zip", a["id"] + ".zip"))
        code, ctype, data, _ = self.ev.http_get("/evaluate", {})
        self.assertEqual(code, 200)
        self.assertIn(b"Evaluator", data)
        self.ev.lab_check = orig


class RealWholeTest(unittest.TestCase):
    """A whole REAL test (1 round) through the Test page's runner against the fake gateway."""

    def setUp(self):
        import abtest
        from test_intent_ab import FakeGateway
        self.abtest = abtest
        self.old = abtest.MIN_PHASE_S, abtest.POLL_S, E.POLL_S, copy.deepcopy(E.TEST_BY_ID["t1"]["real"])
        abtest.MIN_PHASE_S, abtest.POLL_S, E.POLL_S = 1, 0.2, 0.2
        E.TEST_BY_ID["t1"]["real"].update({"settle_s": 0, "phase_s": 3})
        self.gw = FakeGateway()
        self.base = tempfile.mkdtemp()
        self.t = abtest.AbTest(self.base, self.gw.url)
        self.ev = E.Evaluator(self.base, self.t)

    def tearDown(self):
        self.abtest.MIN_PHASE_S, self.abtest.POLL_S, E.POLL_S, spec = self.old
        E.TEST_BY_ID["t1"]["real"] = spec
        self.gw.srv.shutdown()

    def test_real_round(self):
        body = {"test": "t1", "kind": "real", "rounds": 1, "line": "real", "phase_s": 3,
                "devices": {"call": "10.42.0.23"}}
        self.assertEqual(self.ev.start(body)[0], 400)                  # the download device is needed
        body["devices"]["bulk"] = "10.42.0.12"
        code, r = self.ev.start(body)
        self.assertEqual(code, 200, r)
        rec = self.ev.rec
        self.assertTrue(rec["id"].startswith("test-eval-t1-"))
        t_end = time.time() + 40
        while time.time() < t_end and rec["state"] not in ("done", "stopped", "failed"):
            now = time.time()
            if self.t.run and self.t.run.get("state") == "running":
                rows = [[now - 0.2, "http", "internet", 40 + 5 * random.random(), 0]]
                self.t.probe("10.42.0.23", {"role": "call", "rows": rows, "sent_t": now})
                lv = self.ev.state()["active"].get("live")
                self.assertIsNotNone(lv)
            time.sleep(0.2)
        self.assertEqual(rec["state"], "done", rec.get("error"))
        rd = rec["rounds"]["1"]
        self.assertEqual(set(rd), {"off", "auto"})
        for arm in ("off", "auto"):
            self.assertEqual(rd[arm]["state"], "done", rd[arm])
            self.assertIsNotNone(rd[arm]["metrics"]["call_p95"])
            self.assertEqual(rd[arm]["metrics"]["dl_mbit"], 14.0)      # gateway-seen, from the fake's /devices
        self.assertIsNone(rd["off"]["metrics"]["q_cake"])
        self.assertEqual(rec["verdict"]["status"], "INDICATIVE")
        self.assertIn("REAL", rec["labels"])
        self.assertEqual([p[1] for p in self.gw.calls if p[0] == "POST" and p[1] == "/experiment"][:1], ["/experiment"])
        self.assertTrue(os.path.exists(os.path.join(rec["dir"], "eval.json")))
        self.assertEqual(self.ev.runs()[0]["id"], rec["id"])

    def test_real_refused_without_gateway(self):
        ev = E.Evaluator(self.base, None, standalone=True)
        code, r = ev.start({"test": "t1", "kind": "real", "devices": {"call": "1.2.3.4", "bulk": "1.2.3.5"}})
        self.assertEqual(code, 503)
        self.assertIn("gateway", r["error"])


class RealNumbers(unittest.TestCase):
    def test_line_drop_windows(self):
        import intent_ab_report as R
        t0 = 1000.0
        ph = {"phase": 1, "round": 1, "arm": "auto", "t_switch": t0, "t_score_from": t0 + 30, "t_end": t0 + 180,
              "line_steps": [{"at_s": 0, "mbit": 20, "t": t0, "ok": True}, {"at_s": 60, "mbit": 3, "t": t0 + 60, "ok": True},
                             {"at_s": 120, "mbit": 20, "t": t0 + 120, "ok": True}]}
        calls = [{"t": t0 + s, "kind": "http", "target": "internet", "value": (300.0 if 60 <= s < 120 else 40.0),
                  "lost": False} for s in range(0, 180)]
        samples = [{"t": t0 + s, "phase": 1, "roles": {"bulk": {"down_mbit": 2.5 if 60 <= s < 120 else 17.0}}}
                   for s in range(0, 180, 2)]
        lineq = {1: [{"t": t0 + s, "line": 3 if 60 <= s < 120 else 20, "backlog_b": 30000 if 60 <= s < 120 else 0}
                     for s in range(180)]}
        run = {"dir": "/nonexistent", "setup": {"roles": {}}, "probes": {"call": {"rows": calls}}, "samples": samples,
               "lineq": lineq, "webrtc": {}, "obs": {}}
        m = E.real_metrics("t2", run, ph, R)
        self.assertEqual(m["call_p95_slow"], 300.0)
        self.assertEqual(m["call_p95_before"], 40.0)
        self.assertEqual(m["dl_slow"], 2.5)
        self.assertEqual(m["dl_after"], 17.0)
        self.assertEqual(m["q_line"], 80.0)                  # 30000 B x 8 / 3 Mbit/s
        self.assertFalse(R.is_line_drop({"phases": [dict(ph, line_steps=ph["line_steps"][:1])]}))   # constant cap
        self.assertTrue(R.is_line_drop({"phases": [ph]}))


class RealOneLaptop(unittest.TestCase):
    """Test 2 REAL with the call laptop also running the download (13 Dec 2026)."""

    def setUp(self):
        import abtest
        from test_intent_ab import FakeGateway
        self.abtest = abtest
        self.old = abtest.MIN_PHASE_S, abtest.POLL_S, E.POLL_S, copy.deepcopy(E.TEST_BY_ID["t2"]["real"])
        abtest.MIN_PHASE_S, abtest.POLL_S, E.POLL_S = 1, 0.2, 0.2
        E.TEST_BY_ID["t2"]["real"].update({"settle_s": 0, "phase_s": 4, "steps": "0:50,2:10,3:50", "dl_at_s": 1,
                                           "events": [[1, "download starts"], [2, "line 50 -> 10"],
                                                      [3, "line back to 50"]]})
        self.gw = FakeGateway()
        self.base = tempfile.mkdtemp()
        self.t = abtest.AbTest(self.base, self.gw.url)
        from test_line_drop import fake_wan_cap
        self.t.wan_cap = fake_wan_cap(os.path.join(self.base, "wan_cap.log"))
        self.ev = E.Evaluator(self.base, self.t)

    def tearDown(self):
        self.abtest.MIN_PHASE_S, self.abtest.POLL_S, E.POLL_S, spec = self.old
        E.TEST_BY_ID["t2"]["real"] = spec
        self.gw.srv.shutdown()

    def test_same_laptop_by_default(self):
        spec = self.old[3]
        bulk = next(r for r in spec["roles"] if r["role"] == "bulk")
        self.assertFalse(bulk["need"])
        self.assertEqual(bulk["same_as"], "call")
        self.assertEqual(spec["steps"], "0:50,90:10,150:50")       # same 5x drop as the brief's 100 -> 20
        self.assertLess(spec["dl_at_s"], 90)                         # download runs before the drop
        body = {"test": "t2", "kind": "real", "rounds": 1, "phase_s": 4,
                "devices": {"call": "10.42.0.23", "bulk": "same"}}
        code, r = self.ev.start(body)
        self.assertEqual(code, 200, r)
        rec = self.ev.rec
        self.assertTrue(rec["options"]["one_device"])
        self.assertEqual(list(rec["options"]["devices"]), ["call"])
        self.assertEqual([e[1] for e in rec["events"]], ["download starts", "line 50 -> 10", "line back to 50"])
        st = self.t.state()["run"]
        self.assertEqual(st["dl_at_s"], 1)
        self.assertEqual(st["activities"], ["download"])        # the Test page on the call laptop starts it
        t_end = time.time() + 60
        while time.time() < t_end and rec["state"] not in ("done", "stopped", "failed"):
            time.sleep(0.2)
        self.assertEqual(rec["state"], "done", rec.get("error"))
        with open(os.path.join(rec["dir"], "setup.json")) as f:
            self.assertTrue(json.load(f)["same_device"])
        cell = rec["rounds"]["1"]["auto"]
        self.assertEqual([p["label"] for p in cell["timeline"]],
                         ["start of the phase", "download starts", "line 50 -> 10", "line back to 50"])
        off = rec["rounds"]["1"]["off"]["timeline"]                   # the normal router reads the same way
        self.assertEqual(len(off), 4)
        self.assertIn("call_ms", off[0])

    def test_late_dump_and_rating_reach_the_result(self):
        body = {"test": "t2", "kind": "real", "rounds": 1, "phase_s": 4, "devices": {"call": "10.42.0.23"}}
        self.assertEqual(self.ev.start(body)[0], 200)
        rec = self.ev.rec
        t_end = time.time() + 60
        while time.time() < t_end and rec["state"] not in ("done", "stopped", "failed"):
            time.sleep(0.2)
        self.assertEqual(rec["state"], "done", rec.get("error"))
        self.assertIn("timeline", rec["rounds"]["1"]["auto"])
        import abtest
        other = abtest.AbTest(self.base, self.gw.url)         # the gateway restarted since: no run in memory
        code, r = other.upload("call", json.dumps({"PeerConnections": {}}).encode(), None, rec["id"])
        self.assertEqual(code, 200, r)
        self.assertTrue(os.path.exists(os.path.join(rec["dir"], "webrtc-call.txt")))
        self.assertEqual(other.upload("call", b"{}", None, "test-nope-1")[0], 404)
        time.sleep(0.05)
        os.utime(os.path.join(rec["dir"], "webrtc-call.txt"))
        st = self.ev.state()["active"]                         # recomputed, the timeline kept
        self.assertIn("timeline", st["rounds"]["1"]["auto"])

    def test_separate_download_device_still_works(self):
        body = {"test": "t2", "kind": "real", "rounds": 1, "phase_s": 4,
                "devices": {"call": "10.42.0.23", "bulk": "10.42.0.12"}}
        code, r = self.ev.start(body)
        self.assertEqual(code, 200, r)
        self.assertFalse(self.ev.rec["options"]["one_device"])
        self.assertEqual([e[1] for e in self.ev.rec["events"]], ["line 50 -> 10", "line back to 50"])
        self.assertIsNone(self.t.state()["run"]["dl_at_s"])
        self.ev.stop()


class Timeline(unittest.TestCase):
    def test_parts_limits_and_priority(self):
        d = tempfile.mkdtemp()
        t0 = 1000.0
        ph = {"phase": 3, "arm": "auto", "t_switch": t0, "t_end": t0 + 210}
        pts = [{"t": t0 + s, "limit_mbit": {"down": 47.5 if s < 90 else (9.0 if s < 150 else 45.0)}} for s in range(0, 210, 2)]
        pts[46]["limit_change"] = {"down": {"from": 47.5, "to": 9.0, "trigger": "autorate: line slower: cut to 9"}}
        pts[76]["limit_change"] = {"down": {"from": 9.0, "to": 45.0, "trigger": "autorate: line back: jump to 45"}}
        with open(os.path.join(d, "metrics_03_auto.json"), "w") as f:
            json.dump({"points": pts}, f)
        ent = [{"source": "auto", "stages": [{"stage": "requested", "t": t0 + 5}, {"stage": "kept", "t": t0 + 12},
                                              {"stage": "switched_off", "t": t0 + 400}]}]
        with open(os.path.join(d, "priority_03_auto.json"), "w") as f:
            json.dump({"entries": ent}, f)
        tl = E.real_timeline(d, ph, [[30, "download starts"], [90, "line 50 -> 10"], [150, "line back to 50"]])
        self.assertEqual([(p["from_s"], p["to_s"]) for p in tl], [(0, 30), (30, 90), (90, 150), (150, 210)])
        self.assertEqual(tl[0]["priority"][0]["s"], 12)
        self.assertIn("kept", tl[0]["priority"][0]["what"])
        self.assertEqual((tl[1]["limit_start"], tl[1]["limit_end"]), (47.5, 47.5))
        self.assertEqual(tl[2]["limit_min"], 9.0)
        self.assertEqual(tl[2]["n_changes"], 1)
        self.assertEqual(tl[3]["limit_end"], 45.0)
        self.assertTrue(all(not p["priority"] for p in tl[1:]))      # the switch-off came after the phase
        self.assertEqual(E.real_timeline("/nonexistent", ph, [])[0]["n_changes"], 0)
        calls = [{"t": t0 + x, "kind": "http", "value": 40.0 if x < 30 else 120.0, "lost": False} for x in range(210)]
        samples = [{"t": t0 + x, "phase": 3, "roles": {"call": {"down_mbit": 0.1 if x < 30 else 30.0}}} for x in range(0, 210, 2)]
        run = {"setup": {"same_device": True, "roles": {"call": "10.42.0.23"}}, "probes": {"call": {"rows": calls}},
               "samples": samples}
        tl = E.real_timeline(d, ph, [[30, "download starts"]], run)
        self.assertEqual([(p["call_ms"], p["dl_mbit"]) for p in tl], [(40, 0.1), (120, 30.0)])

    def test_right_now(self):
        t0 = 1000.0
        run = {"samples": [{"t": t0 + x, "phase": 2, "roles": {"stream": {"down_mbit": 10.0 + x}, "game": {"down_mbit": 0.03}}}
                           for x in range(0, 30, 2)],
               "probes": {"call": {"rows": [{"t": t0 + 25, "kind": "http", "value": 61.0, "lost": False}]}}}
        now = E.real_now(run, 2, {"call": "a", "stream": "b", "game": "c", "bulk": "d"})
        self.assertEqual(now["call"], {"delay_ms": 61})
        self.assertEqual(now["stream"]["mbit"], 33.0)          # mean of the last 10 s: 28, 30 ... 38
        self.assertEqual(now["game"]["mbit"], 0.03)
        self.assertNotIn("bulk", now)
        self.assertEqual(E.real_now(run, 9, {"call": "a"}), {})

    def test_download_role(self):
        self.assertEqual(E._dl_role({"setup": {"same_device": True, "roles": {"call": "x"}}}), "call")
        self.assertEqual(E._dl_role({"setup": {"roles": {"call": "x", "bulk": "y"}}}), "bulk")
        self.assertEqual(E._dl_role({"setup": {"roles": {}}}), "bulk")


class HouseholdReal(unittest.TestCase):
    """Test 3 REAL (13 Dec 2026): cloud game laptop scored on its WebRTC lag, TVs + download recommended, plain CAKE."""

    def test_spec(self):
        spec = E.TEST_BY_ID["t3"]["real"]
        self.assertEqual(spec["setups"], ["off", "cake", "auto"])
        self.assertEqual(spec["cap"], 50)
        need = [r["role"] for r in spec["roles"] if r["need"]]
        self.assertEqual(need, ["call"])                                    # only the game laptop is required
        self.assertTrue(all(r.get("recommended") for r in spec["roles"] if r["role"] in spec["need_any"]))
        self.assertIn("game", spec["need_any"])                              # the game phone is scored too
        self.assertEqual(spec["primary"], ["game_rtt", "phone_lag"])

    def test_start_needs_something_on_the_line(self):
        import abtest
        t = abtest.AbTest(tempfile.mkdtemp(), "http://127.0.0.1:1")
        ev = E.Evaluator(tempfile.mkdtemp(), t)
        code, r = ev.start({"test": "t3", "kind": "real", "devices": {"call": "10.42.0.23"}})
        self.assertEqual(code, 400)
        self.assertIn("something must load the line", r["error"])

    def test_metrics_skip_missing_devices(self):
        import intent_ab_report as R
        t0 = 1000.0
        ph = {"phase": 1, "round": 1, "arm": "auto", "t_switch": t0, "t_score_from": t0 + 30, "t_end": t0 + 150}
        samples = [{"t": t0 + x, "phase": 1, "roles": {"stream": {"down_mbit": 12.0}, "stream2": {"down_mbit": 8.0},
                                                       "game": {"down_mbit": 0.04},
                                                       "bulk": {"down_mbit": 0.5 if x == 60 else 9.0}}}
                   for x in range(0, 150, 2)]
        run = {"dir": "/nonexistent", "setup": {"roles": {"call": "a", "stream": "b", "stream2": "c", "bulk": "d"}},
               "probes": {"call": {"rows": []}}, "samples": samples, "lineq": {}, "webrtc": {},
               "obs": {1: {"game_lag_1to5": "2"}}}
        m = E.real_metrics("t3", run, ph, R)
        self.assertEqual(m["phone_lag"], 2.0)
        self.assertEqual(m["phone_kbps"], 40.0)
        self.assertIsNone(m["tv3"])                      # TV 3 was not in the test
        self.assertIsNone(m["game_rtt"])                 # no dump yet
        self.assertEqual(m["dl_min"], 0.5)
        self.assertEqual(m["yt_min"], 8.0)
        self.assertAlmostEqual(m["yt_fair"], 0.962, places=3)

    def test_verdict(self):
        t = E.TEST_BY_ID["t3"]

        def cell(rtt, ytmin, dlmin):
            return {"metrics": {"game_rtt": rtt, "yt_min": ytmin, "dl_min": dlmin}}
        rounds = {"1": {"off": cell(None, 10, 1), "cake": cell(None, 10, 1), "auto": cell(None, 10, 1)},
                  "2": {"off": cell(None, 10, 1), "cake": cell(None, 10, 1), "auto": cell(None, 10, 1)}}
        self.assertEqual(E.verdict(t, "real", rounds)["status"], "WAITING FOR THE DUMP")
        for r, (off, cake, auto) in {"1": (300, 120, 40), "2": (280, 30, 45)}.items():
            for arm, v in (("off", off), ("cake", cake), ("auto", auto)):
                rounds[r][arm]["metrics"]["game_rtt"] = v
        v = E.verdict(t, "real", rounds)
        self.assertEqual(v["status"], "PASS", v)
        self.assertTrue(any("plain cake" in x and "1 of 2" in x for x in v["lines"]), v["lines"])
        for r in rounds.values():                        # no TVs at all: that guardrail is left out, not failed
            for c in r.values():
                c["metrics"]["yt_min"] = None
        v = E.verdict(t, "real", rounds)
        self.assertEqual(v["status"], "PASS", v)
        self.assertTrue(any("not measured" in x for x in v["lines"]))
        self.assertTrue(any("game phone" in x.lower() and "left out" in x for x in v["lines"]), v["lines"])
        for r in rounds.values():                        # game phone rated: equal counts as no worse
            r["off"]["metrics"]["phone_lag"], r["cake"]["metrics"]["phone_lag"], r["auto"]["metrics"]["phone_lag"] = 2, 2, 2
        v = E.verdict(t, "real", rounds)
        self.assertEqual(v["status"], "PASS", v)
        self.assertTrue(any("no worse in 2 of 2" in x for x in v["lines"]), v["lines"])
        rounds["1"]["auto"]["metrics"]["phone_lag"] = rounds["2"]["auto"]["metrics"]["phone_lag"] = 4
        self.assertEqual(E.verdict(t, "real", rounds)["status"], "NOT MET")
        rounds["1"]["auto"]["metrics"]["phone_lag"] = rounds["2"]["auto"]["metrics"]["phone_lag"] = 1
        rounds["1"]["auto"]["metrics"]["dl_min"] = 0.0   # the download stopped in both rounds: guardrail fails
        rounds["2"]["auto"]["metrics"]["dl_min"] = 0.0
        self.assertEqual(E.verdict(t, "real", rounds)["status"], "NOT MET")


class Catalogue(unittest.TestCase):
    def test_three_brief_tests_both_kinds(self):
        self.assertEqual([t["n"] for t in E.TESTS], [1, 2, 3])
        for t in E.TESTS:
            for kind in ("lab", "real"):
                s = t[kind]
                keys = [m["key"] for m in s["metrics"]]
                self.assertEqual(len(keys), len(set(keys)))
                gs = s["guard"] if isinstance(s["guard"], list) else [s["guard"]]
                self.assertTrue(set(s["primary"]) <= set(keys) and all(g["key"] in keys for g in gs))
                self.assertEqual(s["setups"][0], E.BASE[kind])
                self.assertIn(E.OURS[kind], s["setups"])
                self.assertTrue(s["rule"] and s["record"])
        import run_experiment
        for t in E.TESTS:
            self.assertIn(t["lab"]["scenario"], run_experiment.SCENARIOS)
            self.assertEqual(run_experiment.SCENARIOS[t["lab"]["scenario"]]["duration"], t["lab"]["duration_s"])
            self.assertTrue(set(t["lab"]["setups"] + t["lab"]["optional"]) <=
                            set(run_experiment.SCENARIOS[t["lab"]["scenario"]]["modes"]))
        import abtest
        for t in E.TESTS:
            self.assertTrue(set(t["real"]["setups"] + t["real"]["optional"]) <= set(abtest.PRESETS[t["real"]["preset"]]))
            self.assertTrue({r["role"] for r in t["real"]["roles"]} <= set(abtest.ROLES))


if __name__ == "__main__":
    unittest.main()
