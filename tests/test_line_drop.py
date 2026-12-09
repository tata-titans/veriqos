"""Line-drop test (docs/LINE_DROP_TEST.md): plain-CAKE arms, line steps inside every phase, per-window report.
Offline: a fake controller API, a stand-in for wan_cap.sh that only logs, and synthetic run folders.
Run: python3 -m unittest tests.test_line_drop -v"""
import contextlib, csv, io, json, os, stat, sys, tempfile, time, unittest
from datetime import datetime, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "veriqos"))
import abtest  # noqa: E402
import intent_ab as O  # noqa: E402
import intent_ab_report as R  # noqa: E402
from tests.test_intent_ab import FakeGateway  # noqa: E402

T0 = 1_780_000_000.0
PHASE, SETTLE = 360, 45
STEPS = [(0, 10.0), (120, 5.0), (240, 10.0)]


def fake_wan_cap(log_path, fail=False):
    """A wan_cap.sh stand-in: logs its arguments (and fails if asked)."""
    d = tempfile.mkdtemp()
    p = os.path.join(d, "wan_cap.sh")
    with open(p, "w") as f:
        f.write(f"#!/bin/sh\necho \"$@\" >> {log_path}\n" + ("echo 'no emulated line' >&2; exit 1\n" if fail else
                                                              "echo \"emulated line now $2 Mbit/s\"\n"))
    os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
    return p


class TestOrchestrator(unittest.TestCase):
    def args(self, gw, out, wan, extra=()):
        return ["intent_ab.py", "--network", "drop", "--api", gw.url, "--device", "call=10.42.0.23",
                "--device", "bulk=10.42.0.12", "--arms", "off,cake,cakemid,cakelow,auto", "--fixed", "8.5,3",
                "--fixed-low", "4.5,3", "--line-steps", "0:10,1.2:5,2.2:10", "--wan-cap", wan,
                "--rounds", "1", "--phase-s", "3", "--settle-s", "1", "--idle-s", "0", "--warmup-s", "0",
                "--poll-s", "0.2", "--yes", "--out", out] + list(extra)

    def test_arms_and_line_steps(self):
        gw, log = FakeGateway(), os.path.join(tempfile.mkdtemp(), "calls.txt")
        gw.auto_protect = True                   # config has it on: switched off live, put back at the end
        out = os.path.join(tempfile.mkdtemp(), "run")
        with mock.patch.object(O.os, "geteuid", return_value=0), \
                mock.patch.object(sys, "argv", self.args(gw, out, fake_wan_cap(log))), \
                contextlib.redirect_stdout(io.StringIO()):
            O.main()
        gw.srv.shutdown()
        exp = [c[2] for c in gw.calls if c[:2] == ("POST", "/experiment")]
        self.assertIn({"mode": "fixed", "down_mbit": 8.5, "up_mbit": 3.0}, exp)      # plain CAKE, typed-in speed
        self.assertIn({"mode": "fixed", "down_mbit": 4.5, "up_mbit": 3.0}, exp)      # plain CAKE, safe-low
        self.assertIn({"mode": "fixed", "down_mbit": 6.5, "up_mbit": 3.0}, exp)      # compromise = the mean
        self.assertIn({"mode": "auto"}, exp)                    # VeriQoS stays on autorate despite --fixed
        self.assertIn({"mode": "none"}, exp)
        self.assertEqual(exp[-1], {"mode": "auto"})
        cls = [c[2] for c in gw.calls if c[:2] == ("POST", "/classifier")]
        self.assertGreaterEqual(sum(1 for b in cls if b.get("auto_protect") is False), 4)   # every arm: off
        self.assertTrue(cls[-1]["auto_protect"] and gw.auto_protect)                        # restored
        phases = json.load(open(os.path.join(out, "phases.json")))
        self.assertEqual(sorted(p["arm"] for p in phases), ["auto", "cake", "cakelow", "cakemid", "off"])
        for p in phases:
            st = p["line_steps"]
            self.assertEqual([x["mbit"] for x in st if x["at_s"] > 0], [5.0, 10.0])
            for x in st:
                self.assertTrue(x["ok"])
                self.assertGreaterEqual(x["t"], p["t_switch"] + x["at_s"] - 0.05)
                self.assertLess(x["t"], p["t_switch"] + x["at_s"] + 0.5)
        calls = open(log).read().split()
        self.assertEqual(calls[:2], ["rate", "10"])            # preflight sets the normal line first
        self.assertEqual(calls[-2:], ["rate", "10"])           # cleanup leaves the line at its normal speed
        self.assertEqual(calls.count("5"), 5)                  # one drop per phase
        for p in phases:                                       # where the queue is: tc snapshots every phase
            snap = open(os.path.join(out, f"tc_{p['phase']:02d}.txt")).read()
            self.assertIn("just before the step to 5", snap)
            self.assertIn("just before the step to 10", snap)
        setup = json.load(open(os.path.join(out, "setup.json")))
        self.assertEqual(setup["line_steps"], [[0.0, 10.0], [1.2, 5.0], [2.2, 10.0]])
        self.assertIn("8.5/3", setup["arm_names"]["cake"])
        self.assertIn("4.5/3", setup["arm_names"]["cakelow"])
        self.assertIn("6.5/3", setup["arm_names"]["cakemid"])
        self.assertIn("autorate", setup["arm_names"]["auto"])

    def test_stops_when_wan_cap_fails_or_limits_missing(self):
        gw, log = FakeGateway(), os.path.join(tempfile.mkdtemp(), "calls.txt")
        out = os.path.join(tempfile.mkdtemp(), "run")
        argv = self.args(gw, out, fake_wan_cap(log, fail=True))
        argv[argv.index("--fixed-low"):argv.index("--fixed-low") + 2] = []
        with mock.patch.object(O.os, "geteuid", return_value=0), mock.patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
            O.main()
        gw.srv.shutdown()
        msg = str(e.exception)
        self.assertIn("cakelow", msg)
        self.assertIn("cannot set the emulated line", msg)
        self.assertFalse(os.path.exists(out))

    def test_parse_steps(self):
        self.assertEqual(O.parse_steps("120:5, 0:10,240:10", 360), [(0, 10), (120, 5), (240, 10)])
        self.assertEqual(O.parse_steps(""), [])
        for bad in ("10:5", "0:10,0:5", "0:x", "0:10,400:5"):
            with self.assertRaises(SystemExit):
                O.parse_steps(bad, 360)


class TestTestPage(unittest.TestCase):
    def test_linedrop_preset_runs_and_steps_the_line(self):
        old = abtest.MIN_PHASE_S, abtest.POLL_S
        abtest.MIN_PHASE_S, abtest.POLL_S = 1, 0.2
        gw, log = FakeGateway(), os.path.join(tempfile.mkdtemp(), "calls.txt")
        try:
            t = abtest.AbTest(tempfile.mkdtemp(), gw.url)
            t.wan_cap = fake_wan_cap(log)
            body = {"preset": "linedrop", "devices": {"call": "10.42.0.23", "bulk": "10.42.0.12"}, "rounds": 1,
                    "phase_s": 3, "settle_s": 1, "warmup_s": 0, "fixed": "8.5,3", "network": "drop",
                    "line": "emulated", "record": False}
            code, r = t.start(dict(body, fixed_low="", line_steps="0:10,1.2:5,2.2:10"))
            self.assertEqual(code, 400)
            self.assertIn("cakelow", r["error"])
            code, r = t.start(dict(body, fixed_low="4,3", line_steps="0:10,9:5"))
            self.assertEqual(code, 400)                         # step outside the phase
            with mock.patch.object(O.os, "geteuid", return_value=0):
                code, r = t.start(dict(body, fixed_low="4,3", line_steps="0:10,1.2:5,2.2:10"))
                self.assertEqual(code, 200, r)
                deadline = time.time() + 40
                while t.run["state"] not in ("done", "stopped", "failed") and time.time() < deadline:
                    time.sleep(0.1)
            self.assertEqual(t.run["state"], "done", t.run.get("error"))
            phases = json.load(open(os.path.join(t.run["dir"], "phases.json")))
            self.assertEqual(sorted(p["arm"] for p in phases), ["auto", "cake", "cakelow", "cakemid"])
            self.assertTrue(all([x["mbit"] for x in p["line_steps"]][-2:] == [5.0, 10.0] for p in phases))
            self.assertIn("linedrop", t.state()["presets"])
        finally:
            abtest.MIN_PHASE_S, abtest.POLL_S = old
            gw.srv.shutdown()


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def call_rtt(arm, sec):
    """Synthetic call RTT (ms) at second `sec` of a phase: fixed CAKE and no QoS bloat for the whole slow window;
    VeriQoS spikes for 6 s after the drop, then is back; safe-low never bloats."""
    slow = 120 <= sec < 240
    if not slow:
        return 215.0
    if arm in ("off", "cake"):
        return 215.0 + min(1000.0, 60.0 * (sec - 120))
    if arm == "cakemid":
        return 215.0 + min(400.0, 20.0 * (sec - 120))
    if arm == "auto":
        return 600.0 if sec < 126 else 220.0
    return 216.0


def line_down(arm, sec):
    """All traffic down (Mbit/s) at second `sec`."""
    slow = 120 <= sec < 240
    if arm == "cakelow":
        return 3.9
    if arm == "auto":
        return 4.4 if slow else (6.0 if 240 <= sec < 244 else 9.4)
    return 5.0 if slow else {"cake": 8.4, "cakemid": 6.4, "off": 9.9}[arm]


def synth_drop_run(rounds=5, arms=("off", "cake", "cakemid", "cakelow", "auto"), with_dump=True):
    d = tempfile.mkdtemp()
    setup = {"network": "drop-synthetic", "args": {"phase_s": PHASE, "settle_s": SETTLE}, "prioritise": ["call"],
             "prio_hosts": ["10.42.0.23"], "warnings": [], "line": "emulated", "shaper": "autorate",
             "arm_names": O.arm_names((8.5, 3), (4, 3), True, (6.25, 3)), "line_steps": [list(x) for x in STEPS],
             "roles": {"call": ["10.42.0.23"], "bulk": ["10.42.0.12"]}}
    phases, samples, rtt = [], [], []
    t, idx = T0, 0
    for rnd in range(1, rounds + 1):
        for arm in O.rotation(list(arms), rnd - 1):
            idx += 1
            phases.append({"phase": idx, "round": rnd, "arm": arm, "label": f"ab-{idx:02d}", "t_switch": t,
                           "t_score_from": t + SETTLE, "t_end": t + PHASE, "intent_held_pct": None,
                           "intent_ledger": None,
                           "line_steps": [{"at_s": a, "mbit": m, "t": t + a + 0.1, "ok": True, "msg": ""}
                                          for a, m in STEPS]})
            pts = [{"t": t + k, "mbit": {"down": line_down(arm, k)},
                    "rtt_ms": call_rtt(arm, k) - 160} for k in range(PHASE)]
            json.dump({"points": pts}, open(os.path.join(d, f"metrics_{idx:02d}_{arm}.json"), "w"))
            for k in range(0, PHASE, 2):
                samples.append({"t": t + k, "phase": idx,
                                "roles": {"bulk": {"down_mbit": line_down(arm, k) - 0.4}, "call": {"down_mbit": 0.4}},
                                "limits_mbit": {"down": 8.0}, "policy": {"experiment": "none" if arm == "off" else arm}})
            rtt += [call_rtt(arm, k) / 1000 for k in range(PHASE)]
            t += PHASE
    json.dump(setup, open(os.path.join(d, "setup.json"), "w"))
    json.dump(phases, open(os.path.join(d, "phases.json"), "w"))
    with open(os.path.join(d, "samples.jsonl"), "w") as f:
        for s in samples:
            f.write(json.dumps(s) + "\n")
    if with_dump:
        n = len(rtt)
        stats = {"CP1-currentRoundTripTime": {"startTime": iso(T0), "endTime": iso(T0 + n - 1),
                                              "statsType": "candidate-pair", "values": json.dumps(rtt)}}
        with open(os.path.join(d, "webrtc-call.txt"), "w") as f:
            json.dump({"PeerConnections": {"1-1": {"stats": stats}}}, f)
    return d, phases


class TestReport(unittest.TestCase):
    def test_windows(self):
        ph = {"t_switch": 0.0, "t_score_from": 45.0, "t_end": 360.0,
              "line_steps": [{"at_s": a, "mbit": m, "t": float(a)} for a, m in STEPS]}
        self.assertEqual(R.line_windows(ph), [("before", 10.0, 0.0, 45.0, 120.0), ("slow", 5.0, 120.0, 120.0, 240.0),
                                              ("after", 10.0, 240.0, 240.0, 360.0)])

    def test_held_from(self):
        ser = [(float(k), 900.0 if k < 7 else 220.0) for k in range(60)]
        self.assertEqual(R.held_from(ser, 0.0, lambda v: v < 300, 10, 60), 7.0)
        self.assertIsNone(R.held_from(ser, 0.0, lambda v: v < 100, 10, 60))

    def test_veriqos_beats_both_plain_cake_settings(self):
        d, _ = synth_drop_run()
        txt, rows, v, g = R.report_run(R.load_run(d))
        self.assertTrue(v.startswith("VERIQOS BEATS FIXED CAKE ON THE SLOW LINE"), v)
        self.assertIn("lower in 5 of 5 rounds", v)
        self.assertTrue(g.startswith("VERIQOS USES THE LINE BETTER THAN SAFE-LOW CAKE"), g)
        self.assertIn("Recovery after each step", txt)
        wr, rec = R.line_drop_rows(R.load_run(d))
        self.assertEqual(len(wr), 25 * 3)
        slow_auto = [m for m in wr if m["arm"] == "auto" and m["window"] == "slow"]
        self.assertTrue(all(0 <= m["call.excess_p95_ms"] <= 40 for m in slow_auto))   # scored from the step
        auto = [m for m in rec if m["arm"] == "auto"]
        cake = [m for m in rec if m["arm"] == "cake"]
        self.assertTrue(all(5 <= m["call.recover_call_s"] <= 7 and not m["call.recover_call_never"] for m in auto))
        self.assertTrue(all(m["call.recover_call_never"] and m["call.recover_call_s"] >= 119 for m in cake))
        self.assertTrue(all(m["gw.refill_s"] <= 5 for m in auto))
        low = [m for m in rec if m["arm"] == "cakelow"]
        self.assertTrue(all(m["gw.refill_never"] for m in low))      # never uses 80% of the line

    def test_no_win_when_veriqos_behaves_like_fixed_cake(self):
        d, phases = synth_drop_run()                         # VeriQoS's call RTT made identical to fixed CAKE's
        dump = json.load(open(os.path.join(d, "webrtc-call.txt")))
        st = dump["PeerConnections"]["1-1"]["stats"]["CP1-currentRoundTripTime"]
        vals = json.loads(st["values"])
        for p in phases:
            if p["arm"] == "auto":
                i0 = int(p["t_switch"] - T0)
                for k in range(PHASE):
                    vals[i0 + k] = call_rtt("cake", k) / 1000
        st["values"] = json.dumps(vals)
        json.dump(dump, open(os.path.join(d, "webrtc-call.txt"), "w"))
        _, _, v, _ = R.report_run(R.load_run(d))
        self.assertTrue(v.startswith("NOT SHOWN"), v)

    def test_too_few_rounds_and_probe_fallback_flagged(self):
        d, _ = synth_drop_run(rounds=3)
        _, _, v, g = R.report_run(R.load_run(d))
        self.assertTrue(v.startswith("TOO FEW ROUNDS"), v)
        d, _ = synth_drop_run(with_dump=False)
        _, _, v, _ = R.report_run(R.load_run(d))
        self.assertIn("NOT the call's own RTT", v)

    def test_write_report_windows_csv(self):
        d, _ = synth_drop_run()
        out = os.path.join(tempfile.mkdtemp(), "r.md")
        with mock.patch.object(sys, "argv", ["x", d, "--out", out]), contextlib.redirect_stdout(io.StringIO()):
            R.main()
        md = open(out).read()
        self.assertTrue(md.startswith("# Line drops mid-call"))
        rows = list(csv.DictReader(open(out[:-3] + "_windows.csv")))
        self.assertEqual(len(rows), 75 + 25)
        self.assertEqual({r["window"] for r in rows}, {"before", "slow", "after", "recovery"})


if __name__ == "__main__":
    unittest.main()


class TestCalibrate(unittest.TestCase):
    def test_choose_highest_passing_candidate_and_mean(self):
        import line_calibrate as C
        res = [{"line": "normal", "setting": "typed-in", "rtt_med_ms": 50.0, "rtt_p95_ms": 60.0},
               {"line": "slow", "setting": "candidate 4.8", "rtt_med_ms": 300.0, "rtt_p95_ms": 700.0},
               {"line": "slow", "setting": "candidate 4.5", "rtt_med_ms": 55.0, "rtt_p95_ms": 75.0},
               {"line": "slow", "setting": "candidate 4", "rtt_med_ms": 52.0, "rtt_p95_ms": 61.0}]
        ref, low, mid, passes = C.choose(res, (8.5, 3.0), [4.8, 4.5, 4.0], 30.0)
        self.assertEqual((ref, low, mid), (50.0, (4.5, 3.0), (6.5, 3.0)))
        self.assertEqual(passes, [(4.8, False), (4.5, True), (4.0, True)])
        _, low, mid, _ = C.choose(res[:2], (8.5, 3.0), [4.8], 30.0)
        self.assertEqual((low, mid), (None, None))

    def test_plan_order(self):
        import line_calibrate as C
        a = mock.Mock(high="8.5,3", candidates="4,4.8,4.5", line_high=10.0, line_low=5.0)
        _, cands, steps = C.plan(a)
        self.assertEqual(cands, [4.8, 4.5, 4.0])
        self.assertEqual([x[2] for x in steps], ["off", "typed-in", "off", "candidate 4.8", "candidate 4.5",
                                                 "candidate 4", "typed-in"])
