"""The dashboard's Test page back end (veriqos/abtest.py): a whole run against a fake gateway, blind state, client
reports, and the guarantee that the test never tells the decision logic which device is the call."""
import csv
import io
import json
import os
import sys
import tempfile
import time
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "veriqos"))
import abtest                                    # noqa: E402
import datarec as DR                             # noqa: E402
import ipaddress                                 # noqa: E402
from test_intent_ab import FakeGateway           # noqa: E402

CALL, GAME = "10.42.0.23", "10.42.0.31"


def wait(pred, timeout=30.0):
    t = time.time()
    while time.time() - t < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return False


class AbTestRun(unittest.TestCase):
    def setUp(self):
        self.old = abtest.MIN_PHASE_S, abtest.POLL_S
        abtest.MIN_PHASE_S, abtest.POLL_S = 1, 0.2
        self.gw = FakeGateway()
        self.base = tempfile.mkdtemp()
        self.t = abtest.AbTest(self.base, self.gw.url)

    def tearDown(self):
        abtest.MIN_PHASE_S, abtest.POLL_S = self.old
        self.gw.srv.shutdown()

    def body(self, **kw):
        b = {"preset": "classifier", "devices": {"call": CALL, "game": GAME}, "rounds": 1, "phase_s": 2,
             "settle_s": 0, "warmup_s": 0, "fixed": "8.5,3", "network": "capped 10!", "line": "emulated cap"}
        b.update(kw)
        return b

    def test_refuses_bad_setups(self):
        code, r = self.t.start(self.body(devices={"game": GAME}))
        self.assertEqual((code, r["error"]), (400, "pick the call device"))
        code, r = self.t.start(self.body(devices={"call": CALL, "game": CALL}))
        self.assertIn("own device", r["error"])
        code, r = self.t.start(self.body(preset="nope"))
        self.assertEqual(code, 400)
        code, r = self.t.start(self.body(fixed="fast"))
        self.assertEqual(code, 400)
        code, r = self.t.start(self.body())                  # the fake gateway has automatic protection off
        self.assertEqual(code, 400)
        self.assertIn("automatic protection", r["error"])
        self.assertEqual(self.t.probe(CALL, {"role": "call", "rows": []})[0], 409)   # nothing running

    def test_history_and_four_arm_preset(self):
        code, h = self.t.history()
        self.assertEqual(code, 200)
        self.assertTrue(h["rows"] and all({"date", "kind", "test", "vs_off", "detection", "priority", "wrong",
                                           "verdict"} <= set(r) for r in h["rows"]))
        self.assertEqual(abtest.PRESETS["full"], ["off", "auto", "ml", "prio"])
        self.assertIn("full", self.t.state()["presets"])

    def test_whole_run_blind_state_reports_and_zip(self):
        self.gw.auto_protect = True
        code, r = self.t.start(self.body())
        self.assertEqual(code, 200, r)
        self.assertEqual(self.t.start(self.body())[0], 409)                     # one test at a time
        self.assertTrue(wait(lambda: (self.t.state(CALL).get("run") or {}).get("phase")))
        st = self.t.state(CALL)
        # blind: the page learns phase, round and time left, never the arm
        self.assertEqual(set(st["run"]["phase"]), {"phase", "round", "left_s", "elapsed_s", "phase_s", "scored"})
        self.assertNotIn('"arm"', json.dumps(st["run"]))
        self.assertEqual(st["run"]["your_role"], "call")
        self.assertEqual(self.t.state(GAME)["run"]["your_role"], "game")
        # the browser's measurements: bad rows dropped, a clock row added
        now = time.time()
        rows = [[now - 1, "http", "internet", 41.5, 0], [now - 0.5, "http", "internet", None, 1],
                [now, "evil", "x", 1, 0], ["bad"]]
        code, r = self.t.probe(CALL, {"role": "call", "rows": rows, "sent_t": now - 2.0})
        self.assertEqual((code, r["rows"]), (200, 3))
        self.assertEqual(self.t.probe(CALL, {"role": "boss", "rows": []})[0], 400)
        self.assertEqual(self.t.rate({"phase": 1, "call_quality_1to5": "4", "call_freeze_or_robot_voice": "no"})[0], 200)
        self.assertEqual(self.t.rate({"phase": 1, "call_quality_1to5": "9"})[0], 400)
        self.assertEqual(self.t.rate({"phase": 99})[0], 400)
        self.assertTrue(wait(lambda: self.t.run["state"] in ("done", "stopped", "failed")))
        run = self.t.run
        self.assertEqual(run["state"], "done", run.get("error"))
        d = run["dir"]
        self.assertTrue(os.path.basename(d).startswith("test-capped-10-"))
        with open(os.path.join(d, "probe-call-web.csv")) as f:
            meta = json.loads(f.readline()[2:])
            got = list(csv.DictReader(f))
        self.assertEqual(meta["role"], "call")
        self.assertEqual([x["kind"] for x in got], ["http", "http", "clock"])
        self.assertEqual(got[1]["value"], "")                                   # a lost request has no value
        self.assertAlmostEqual(float(got[2]["value"]), 2000, delta=500)          # gateway - device clock, ms
        with open(os.path.join(d, "observations.csv")) as f:
            obs = {int(x["phase"]): x for x in csv.DictReader(f)}
        self.assertEqual(obs[1]["call_quality_1to5"], "4")
        self.assertEqual(len(obs), 3)
        # the report was built at the end; a late WebRTC dump rebuilds it
        self.assertTrue(wait(lambda: run["report"] is not None))
        self.assertTrue(os.path.exists(os.path.join(d, "report.md")))
        self.assertEqual(self.t.upload("call", b"not json")[0], 400)
        self.assertEqual(self.t.upload("call", json.dumps({"PeerConnections": {}}).encode())[0], 200)
        import gzip as _gz                                                  # "Compress result" ticked in Chrome
        self.assertEqual(self.t.upload("call", _gz.compress(json.dumps({"PeerConnections": {"1": {}}}).encode()))[0], 200)
        with open(os.path.join(d, "webrtc-call.txt")) as f:
            self.assertEqual(json.load(f), {"PeerConnections": {"1": {}}})
        self.assertEqual(self.t.upload("call", b"\x1f\x8b broken")[0], 400)
        self.assertTrue(os.path.exists(os.path.join(d, "webrtc-call.txt")))
        # results: listed, zipped, readable; only run folders can be asked for
        self.assertEqual(self.t.runs()[0]["name"], run["name"])
        z = zipfile.ZipFile(io.BytesIO(self.t.zip_bytes(run["name"])))
        names = {os.path.basename(n) for n in z.namelist()}
        self.assertTrue({"phases.json", "probe-call-web.csv", "observations.csv", "report.md", "webrtc-call.txt"} <= names)
        self.assertIsNone(self.t.zip_bytes("../etc"))
        self.assertIsNone(self.t.report_text("x/../../etc/passwd"))
        self.assertIn("Primary", self.t.report_text(run["name"]))
        self.assertNotIn("phase", self.t.state()["run"])
        # the dashboard's Comparison graphs: per-phase numbers of a finished run, by arm
        code, c = self.t.compare(run["name"])
        self.assertEqual(code, 200, c)
        self.assertEqual(c["arms"], ["off", "rules", "ml"])
        self.assertEqual(sorted(r["arm"] for r in c["rows"]), ["ml", "off", "rules"])
        self.assertTrue(all(isinstance(r["phase"], float) for r in c["rows"]))
        self.assertEqual(c["setup"]["network"], "capped-10")
        self.assertTrue(c["report"][0].startswith("Primary"))
        self.assertIsNone(c["notes"])
        with open(os.path.join(d, "RUN_NOTES.txt"), "w") as f:
            f.write("setup problems, not used")
        self.assertEqual(self.t.compare(run["name"])[1]["notes"], "setup problems, not used")
        self.assertEqual(self.t.compare("../etc")[0], 404)
        self.assertEqual(self.t.compare("test-missing")[0], 404)

    def test_comparison_stays_hidden_while_the_run_goes(self):
        self.gw.auto_protect = True
        code, r = self.t.start(self.body(rounds=2, phase_s=3))
        self.assertEqual(code, 200, r)
        self.assertTrue(wait(lambda: (self.t.state().get("run") or {}).get("phase")))
        code, c = self.t.compare(self.t.run["name"])
        self.assertEqual(code, 409)
        self.assertIn("blind", c["error"])
        self.t.stop({})
        self.assertTrue(wait(lambda: self.t.run["state"] in ("done", "stopped", "failed")))

    def test_never_tells_the_decision_logic_which_device_is_which(self):
        """The guarantee behind the test: with the classifier preset, the gateway only gets 'switch to off / rules /
        ml and start every decision afresh'. No device address, role or phase reaches /classifier, /experiment or
        /intent, so the classifier must find the call and the game by itself, from packets."""
        self.gw.auto_protect = True
        self.assertEqual(self.t.start(self.body())[0], 200)
        self.assertTrue(wait(lambda: self.t.run["state"] in ("done", "stopped", "failed")))
        decisions = [c for c in self.gw.calls if c[0] == "POST" and c[1] in ("/classifier", "/experiment", "/intent",
                                                                             "/policy", "/correct")]
        self.assertTrue(decisions)
        self.assertNotIn("/intent", [c[1] for c in decisions])
        for _, path, b in decisions:
            txt = json.dumps(b)
            self.assertNotIn(CALL, txt, path)
            self.assertNotIn(GAME, txt, path)
            self.assertLessEqual(set(b), {"mode", "release", "who", "down_mbit", "up_mbit", "down", "up"}, (path, b))
        # and the classifier code itself never reads the test's state
        root = os.path.join(os.path.dirname(HERE), "veriqos")
        for fn in ("flowwatch.py", "ml_classifier.py"):
            with open(os.path.join(root, fn)) as f:
                src = f.read()
            self.assertNotIn("abtest", src, fn)
            self.assertNotIn("run_ctx", src, fn)

    def test_also_records_each_device_per_phase_as_dataset(self):
        self.gw.auto_protect = True
        rec = DR.DatasetRecorder(os.path.join(self.base, "veriqos-data"), [ipaddress.ip_network("10.42.0.0/24")])
        t = abtest.AbTest(self.base, self.gw.url, datarec=rec, aliases=lambda: {GAME: "Abhi iPhone"})
        code, r = t.start(self.body(names={"call": "Mac"}, apps={"call": "teams"}, record=True))
        self.assertEqual((code, r["recording"]), (200, True))
        self.assertTrue(wait(lambda: t.run["state"] in ("done", "stopped", "failed")))
        self.assertEqual(t.run["state"], "done", t.run.get("error"))
        with open(os.path.join(t.run["dir"], "dataset_sessions.csv")) as f:
            got = list(csv.DictReader(f))
        self.assertEqual(len(got), 6)                                      # 3 phases x 2 devices
        self.assertTrue(all(x["status"] == "recorded" and x["recording"] for x in got), got)
        self.assertEqual(sorted({x["arm"] for x in got}), ["ml", "off", "rules"])   # arms only once the run is over
        self.assertEqual({x["use_case"] for x in got if x["role"] == "call"}, {"video_call"})
        self.assertEqual({x["app"] for x in got if x["role"] == "call"}, {"teams"})
        self.assertEqual(t.state()["run"]["recorded"], 6)
        rec.shutdown()                                                     # saves the sessions still closing
        for x in got:
            with open(os.path.join(rec.dir, x["recording"], "activities.csv")) as f:
                act = next(csv.DictReader(f))
            self.assertEqual(act["label"], {"call": "call", "game": "interactive"}[x["role"]])
            self.assertEqual(act["device_alias"], {"call": "mac", "game": "abhi-iphone"}[x["role"]])
            self.assertEqual(act["condition"], "busy")
            self.assertNotIn(x["arm"], act["notes"].split())              # the recorder never learns the arm
        code, r = self.t.start(self.body(record=True))                      # no recorder on this one: runs, no dataset
        self.assertEqual((code, r["recording"]), (200, False))
        self.t.stop()
        self.assertTrue(wait(lambda: self.t.run["state"] in ("done", "stopped", "failed")))

    def test_tests_do_not_record_dataset_unless_asked(self):
        self.gw.auto_protect = True
        rec = DR.DatasetRecorder(os.path.join(self.base, "veriqos-data"), [ipaddress.ip_network("10.42.0.0/24")])
        t = abtest.AbTest(self.base, self.gw.url, datarec=rec)
        code, r = t.start(self.body())                                     # no "record" key: a test is not a dataset
        self.assertEqual(code, 200, r)
        self.assertFalse(r.get("recording"))
        self.assertFalse(t.run["record"])
        self.assertTrue(wait(lambda: t.run["state"] in ("done", "stopped", "failed")))
        self.assertFalse(os.path.exists(os.path.join(t.run["dir"], "dataset_sessions.csv")))
        rec.shutdown()

    def test_stop_ends_early_and_cleans_up(self):
        self.gw.auto_protect = True
        self.assertEqual(self.t.start(self.body(rounds=3, phase_s=3))[0], 200)
        self.assertTrue(wait(lambda: (self.t.state().get("run") or {}).get("phase")))
        self.assertEqual(self.t.stop()[0], 200)
        self.assertTrue(wait(lambda: self.t.run["state"] in ("done", "stopped", "failed")))
        self.assertEqual(self.t.run["state"], "stopped")
        self.assertLess(self.t.state()["run"]["phases_done"], 9)
        self.assertEqual(self.gw.classifier, "rules")                         # cleanup put the rules back
        self.assertEqual(self.t.stop()[0], 409)


if __name__ == "__main__":
    unittest.main()
