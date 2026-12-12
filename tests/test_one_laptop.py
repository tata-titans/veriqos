"""One-laptop test (docs/ONE_LAPTOP_TEST.md): a call and a download on the SAME laptop, nothing else on the network.
The Test page preset, the orchestrator's arms (constant vs changing line), the QUIC check and the fixed rule."""
import json
import os
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "veriqos"))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
import abtest                                    # noqa: E402
import intent_ab as O                            # noqa: E402
import intent_ab_report as R                     # noqa: E402
from test_intent_ab import FakeGateway           # noqa: E402
from test_line_drop import fake_wan_cap          # noqa: E402

CALL = "10.42.0.23"


def flow(proto, rport, kbps, home=CALL):
    return {"home": home, "proto": proto, "remote_port": rport, "kbit_s": kbps}


class Flows(unittest.TestCase):
    def test_laptop_flows_counts_quic_only_on_udp_443(self):
        f = [flow("udp", 3478, 1500), flow("tcp", 443, 3000), flow("udp", 443, 2500), flow("udp", 443, 100),
             flow("udp", 443, 4000, home="10.42.0.99")]
        x = O.laptop_flows(f, [CALL])
        self.assertEqual(x, {"udp_kbps": 4100.0, "tcp_kbps": 3000.0, "quic_kbps": 2500.0, "n_quic": 1})


class Arms(unittest.TestCase):
    def runner(self, steps):
        a = types.SimpleNamespace(device=[f"call={CALL}"], prioritise="call", fixed="4,3", line_steps=steps,
                                  arms_list=["off", "cake", "ml", "prio"], phase_s=180, same_device=True)
        api = mock.Mock()
        api.retry.return_value = (200, {})
        with mock.patch("builtins.open", mock.mock_open()):
            r = O.Runner(a, api, "/nonexistent")
        return r, api

    def bodies(self, api, path):
        return [c.args[2] for c in api.retry.call_args_list if c.args[1] == path]

    def test_constant_line_every_shaped_arm_at_the_same_fixed_limit(self):
        r, api = self.runner(None)
        for arm in ("cake", "ml", "prio"):
            r.set_arm(arm)
        exp = self.bodies(api, "/experiment")
        self.assertEqual(exp, [{"mode": "fixed", "down_mbit": 4.0, "up_mbit": 3.0}] * 3)
        cl = self.bodies(api, "/classifier")
        self.assertEqual([b.get("auto_protect") for b in cl], [False, True, False])   # only ml protects
        self.assertEqual(self.bodies(api, "/intent")[0]["hosts"], [CALL])

    def test_changing_line_veriqos_follows_it_cake_stays_fixed(self):
        r, api = self.runner("0:20,60:3,120:20")
        for arm in ("cake", "ml", "off"):
            r.set_arm(arm)
        self.assertEqual([b["mode"] for b in self.bodies(api, "/experiment")], ["fixed", "auto", "none"])

    def test_checks_allow_cake_with_ml_and_no_steps_only_for_one_laptop(self):
        a = types.SimpleNamespace(fixed="4,3", fixed_low=None, fixed_mid=None, line_steps=None, phase_s=180,
                                  settle_s=45, same_device=True)
        self.assertEqual(O.check_line_drop(a, ["off", "cake", "ml", "prio"]), [])
        a.same_device = False
        self.assertEqual(len(O.check_line_drop(a, ["off", "cake", "ml", "prio"])), 2)
        self.assertTrue(O.mixed(["off", "cake", "ml"]))
        self.assertFalse(O.mixed(["off", "rules", "ml"]))          # classifier test unchanged


class Preset(unittest.TestCase):
    def setUp(self):
        self.old = abtest.MIN_PHASE_S, abtest.POLL_S
        abtest.MIN_PHASE_S, abtest.POLL_S = 1, 0.2
        self.gw = FakeGateway()
        self.t = abtest.AbTest(tempfile.mkdtemp(), self.gw.url)

    def tearDown(self):
        abtest.MIN_PHASE_S, abtest.POLL_S = self.old
        self.gw.srv.shutdown()

    def body(self, **kw):
        b = {"preset": "onelaptop", "devices": {"call": CALL, "bulk": "10.42.0.12"}, "rounds": 1, "phase_s": 2,
             "settle_s": 0, "warmup_s": 0, "fixed": "4,3", "network": "one", "line": "real",
             "arms": ["off", "cake", "ml", "prio"], "activities": ["download"]}
        b.update(kw)
        return b

    def wait_done(self):
        deadline = time.time() + 40
        while self.t.run["state"] not in ("done", "stopped", "failed") and time.time() < deadline:
            time.sleep(0.1)
        self.assertEqual(self.t.run["state"], "done", self.t.run.get("error"))

    def test_refuses_bad_setups(self):
        self.assertIn("at least one thing", self.t.start(self.body(activities=[]))[1]["error"])
        self.assertIn("at least 2 setups", self.t.start(self.body(arms=["prio"]))[1]["error"])
        self.assertIn("at least 2 setups", self.t.start(self.body(arms=["off", "cakelow"]))[1]["error"])
        self.assertIn("speed limit", self.t.start(self.body(fixed=""))[1]["error"])
        self.assertIn("VeriQoS setup", self.t.start(self.body(arms=["off", "cake"], line_steps="0:20,60:3"))[1]["error"])

    def test_constant_run_only_the_call_laptop_no_dataset_quic_seen(self):
        self.gw.flows = [flow("udp", 3478, 1500), flow("udp", 443, 2000)]
        self.t.datarec = mock.Mock(error=None)                     # a gateway that could record
        code, r = self.t.start(self.body(record=True))
        self.assertEqual(code, 200, r)
        self.assertFalse(self.t.run["record"])                     # a per-device label would be wrong
        self.assertTrue(any("dataset recording is off" in w for w in r["warnings"]))
        self.assertEqual(self.t.run["roles"], {"call": CALL})      # the other device is not in this test
        deadline = time.time() + 20
        while not (self.t.state(CALL).get("run") or {}).get("laptop") and time.time() < deadline:
            time.sleep(0.05)
        st = self.t.state(CALL)["run"]
        self.assertEqual(st["laptop"], {"quic_mbit": 2.0})          # live QUIC warning, never the arm
        self.assertEqual(st["activities"], ["download"])
        self.wait_done()
        d = self.t.run["dir"]
        setup = json.load(open(os.path.join(d, "setup.json")))
        self.assertTrue(setup["same_device"])
        self.assertEqual(setup["activities"], ["call", "download"])
        self.assertIn("Plain CAKE fixed 4/3", setup["arm_names"]["cake"])
        phases = json.load(open(os.path.join(d, "phases.json")))
        self.assertEqual(sorted(p["arm"] for p in phases), ["cake", "ml", "off", "prio"])
        smp = [json.loads(x) for x in open(os.path.join(d, "samples.jsonl"))]
        self.assertTrue(all(s["laptop_flows"]["quic_kbps"] == 2000.0 for s in smp))
        rep = open(os.path.join(d, "report.md")).read()
        self.assertIn("# One laptop", rep)
        self.assertIn("QUIC", rep)

    def test_changing_run_steps_the_line(self):
        log = os.path.join(tempfile.mkdtemp(), "calls.txt")
        self.t.wan_cap = fake_wan_cap(log)
        with mock.patch.object(O.os, "geteuid", return_value=0):
            code, r = self.t.start(self.body(phase_s=3, settle_s=1, fixed="17,3", line_steps="0:20,1.2:3,2.2:20",
                                             arms=["cake", "auto", "prio"], activities=["download", "upload"]))
            self.assertEqual(code, 200, r)
            self.wait_done()
        phases = json.load(open(os.path.join(self.t.run["dir"], "phases.json")))
        self.assertTrue(all([x["mbit"] for x in p["line_steps"]] == [20.0, 3.0, 20.0] for p in phases))


def row(rnd, arm, rtt=None, kbps=None, fz=None, dl=2.5, dl_on=100.0, quic=0.0):
    return {"round": rnd, "arm": arm, "phase": 0, "call.webrtc_rtt_ms": rtt, "call.webrtc_video_kbps": kbps,
            "call.webrtc_video_freeze_s": fz, "call.dl_med_mbit": dl, "call.dl_on_pct": dl_on,
            "call.quic_med_mbit": quic}


class Rule(unittest.TestCase):
    def run_(self, rows):
        run = {"setup": {"same_device": True, "activities": ["call", "download"], "arm_names": {},
                         "args": {"fixed": "4,3"}, "shaper": "fixed", "line": "real"},
               "webrtc": {"call": {}}, "phases": []}
        return R.report_same_device(run, rows)

    def test_one_round(self):
        c = row(1, "cake", 300, 800, 5.0)
        self.assertEqual(R.one_round(row(1, "prio", 295, 1000, 0.5), c), "better")     # bitrate + freezes
        self.assertEqual(R.one_round(row(1, "prio", 320, 1000, 0.5), c), "same")       # better and worse
        self.assertEqual(R.one_round(row(1, "prio", 295, 820, 4.5), c), "same")        # under every margin
        self.assertEqual(R.one_round(row(1, "prio", 400, 600, 5.0), c), "worse")
        self.assertEqual(R.one_round(row(1, "prio"), c), "worse")                      # no call data at all
        self.assertIsNone(R.one_round(row(1, "prio", 250), row(1, "cake")))

    def test_wins_loses_too_few(self):
        rows = []
        for rnd in range(1, 5):
            rows += [row(rnd, "cake", 300, 700, 6.0), row(rnd, "prio", 250, 1500, 0.0, dl=1.8),
                     row(rnd, "ml", 300, 700, 6.0 if rnd < 4 else 0.0)]
        L, v, g = self.run_(rows)
        self.assertIn("prio vs plain CAKE: WINS", v)
        self.assertIn("ml vs plain CAKE: NO CLEAR EFFECT", v)
        self.assertIn("PASS: download with prio = 72%", g)
        L, v, g = self.run_(rows[:9])
        self.assertIn("TOO FEW ROUNDS (3 < 4)", v)

    def test_rounds_left_out_when_download_stopped_or_quic_boosted(self):
        rows = []
        for rnd in range(1, 5):
            rows += [row(rnd, "cake", 300, 700, 6.0), row(rnd, "prio", 250, 1500, 0.0,
                                                          dl_on=50.0 if rnd == 1 else 100.0,
                                                          quic=2.0 if rnd == 2 else 0.0)]
        L, v, g = self.run_(rows)
        txt = "\n".join(L)
        self.assertIn("round 1", txt)
        self.assertIn("download ran only 50% of the scored time", txt)
        self.assertIn("QUIC", txt)
        self.assertIn("TOO FEW ROUNDS (2 < 4)", v)

    def test_download_seconds_running(self):
        rows = [{"t": 100.0 + i, "kind": "dl", "value": 3.0 if i < 30 else 0.0} for i in range(60)]
        m = R.probe_metrics(rows, 100.0, 160.0)
        self.assertEqual(m["dl_on_pct"], 50.0)


if __name__ == "__main__":
    unittest.main()
