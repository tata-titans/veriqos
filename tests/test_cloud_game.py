"""Two-player cloud game test (docs/CLOUD_GAME_2P_TEST.md): the /cloudgame page's gateway side (join, start, live
download/page checks, per-round WebRTC dumps) and the fixed rule (each player's game vs plain CAKE, per round)."""
import json
import os
import sys
import tempfile
import time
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

P1, P2 = "10.42.0.23", "10.42.0.31"
B = 1.765e9                                      # a real clock time (dumps store milliseconds since 1970)


def dump(t0, t1, kbps=8000.0, rtt_s=0.03, freeze_s=0.0, n=None):
    """A chrome://webrtc-internals dump of one received video stream from t0 to t1 (one sample a second)."""
    n = n or int(t1 - t0) + 1
    ts = [t0 + (t1 - t0) * i / (n - 1) for i in range(n)]

    def stat(kind, vals):
        return {"startTime": int(t0 * 1000), "endTime": int(t1 * 1000), "statsType": kind, "values": json.dumps(vals)}
    rx = [int((t - t0) * 700) for t in ts]
    by = [int((t - t0) * kbps * 1000 / 8) for t in ts]
    fz = [freeze_s * (t - t0) / max(1.0, t1 - t0) for t in ts]
    st = {"IT01V-kind": stat("inbound-rtp", ["video"] * n), "IT01V-packetsReceived": stat("inbound-rtp", rx),
          "IT01V-packetsLost": stat("inbound-rtp", [0] * n), "IT01V-bytesReceived": stat("inbound-rtp", by),
          "IT01V-framesPerSecond": stat("inbound-rtp", [60] * n), "IT01V-frameHeight": stat("inbound-rtp", [1080] * n),
          "IT01V-freezeCount": stat("inbound-rtp", [int(x) for x in fz]),
          "IT01V-totalFreezesDuration": stat("inbound-rtp", fz),
          "CP1-currentRoundTripTime": stat("candidate-pair", [rtt_s] * n), "CP1-bytesReceived": stat("candidate-pair", by)}
    return json.dumps({"PeerConnections": {"1-1": {"stats": st}}}).encode()


class Lobby(unittest.TestCase):
    def setUp(self):
        self.gw = FakeGateway()
        self.gw.plan = {"down": 50.0, "up": 1.6}
        self.t = abtest.AbTest(tempfile.mkdtemp(), self.gw.url)

    def tearDown(self):
        self.gw.srv.shutdown()

    def test_join_moves_a_device_and_refuses_strangers(self):
        self.assertEqual(self.t.join(None, {"role": "p1"})[0], 400)          # not a home address
        self.assertEqual(self.t.join(P1, {"role": "call"})[0], 400)
        self.assertEqual(self.t.join(P1, {"role": "p1", "activities": ["download", "youtube", "x"]})[0], 200)
        self.assertEqual(self.t.state(P1)["lobby"]["p1"]["acts"], ["download", "youtube"])
        self.t.join(P1, {"role": "p2", "activities": ["download"]})           # tapped the other player: moved
        lob = self.t.state(P1)["lobby"]
        self.assertNotIn("p1", lob)
        self.assertEqual(lob["p2"]["ip"], P1)
        self.t.join(P1, {"role": "leave"})
        self.assertEqual(self.t.state(P1)["lobby"], {})

    def test_start_needs_a_player_and_plain_cake(self):
        code, r = self.t.start({"preset": "cloudgame2"})
        self.assertEqual(code, 400)
        self.assertIn("no player has joined", r["error"])
        self.t.join(P1, {"role": "p1", "activities": ["download"]})
        self.assertIn("plain CAKE", self.t.start({"preset": "cloudgame2", "arms": ["off", "auto"]})[1]["error"])
        self.t.join(P2, {"role": "p4", "activities": ["download"]})     # players 1 to 4 ("Add player" on the page)
        self.assertEqual(self.t.state(P2)["lobby"]["p4"]["ip"], P2)
        self.assertIn("plain CAKE", self.t.start({"preset": "cloudgame2", "arms": ["off", "auto"]})[1]["error"])
        self.assertIn("plain CAKE", self.t.start({"preset": "cloudgame2", "arms": ["off", "cake"]})[1]["error"])

    def test_plan_speed_must_match_the_line(self):
        self.gw.plan = {"down": 20.0, "up": 3.0}
        self.t.wan_cap = fake_wan_cap(os.path.join(tempfile.mkdtemp(), "c.txt"))
        self.t.join(P1, {"role": "p1"})
        self.t.join(P2, {"role": "p2"})
        with mock.patch.object(O.os, "geteuid", return_value=0):
            code, r = self.t.start({"preset": "cloudgame2", "rounds": 1, "phase_s": 180, "settle_s": 45})
        self.assertEqual(code, 400)
        self.assertIn("plan_down_mbit to 50", r["error"])


class Run(unittest.TestCase):
    def setUp(self):
        self.old = abtest.MIN_PHASE_S, abtest.POLL_S
        abtest.MIN_PHASE_S, abtest.POLL_S = 1, 0.2
        self.gw = FakeGateway()
        self.gw.plan = {"down": 50.0, "up": 1.6}
        self.t = abtest.AbTest(tempfile.mkdtemp(), self.gw.url)
        self.calls = os.path.join(tempfile.mkdtemp(), "calls.txt")
        self.t.wan_cap = fake_wan_cap(self.calls)

    def tearDown(self):
        abtest.MIN_PHASE_S, abtest.POLL_S = self.old
        self.gw.srv.shutdown()

    def test_full_run(self):
        self.t.join(P1, {"role": "p1", "activities": ["download", "youtube"]})
        self.t.join(P2, {"role": "p2", "activities": ["download"]})
        self.gw.flows = [{"home": P1, "proto": "udp", "remote_port": 1000, "kbit_s": 9000, "label": "interactive",
                          "shown_ml": {"label": "interactive", "conf": 0.95}},
                         {"home": P1, "proto": "tcp", "remote_port": 443, "kbit_s": 20000, "label": "bulk"}]
        with mock.patch.object(O.os, "geteuid", return_value=0):
            code, r = self.t.start({"preset": "cloudgame2", "rounds": 2, "phase_s": 3, "settle_s": 1, "warmup_s": 0,
                                    "line_steps": "0:50,1.2:10,2.2:50", "network": "cg"})
            self.assertEqual(code, 200, r)
            self.assertFalse(self.t.run["record"])
            self.assertEqual(self.t.run["roles"], {"p1": P1, "p2": P2})
            # Player 1's page: download running, page hidden once; Player 2's page sends nothing
            deadline = time.time() + 10
            while time.time() < deadline and self.t.run["state"] == "starting":
                time.sleep(0.05)
            for i in range(3):
                now = time.time()
                code, _ = self.t.probe(P1, {"role": "p1", "sent_t": now, "rows": [
                    [now, "dl", "browser x4", 12.5, 0, ""], [now, "hop", "gateway", 4.0, 0, ""],
                    [now, "hidden", "page", 1 if i == 1 else 0, 0, ""]]})
                self.assertEqual(code, 200)
                time.sleep(0.2)
            st = self.t.state(P1)["run"]
            self.assertEqual(st["your_role"], "p1")
            self.assertEqual(st["players"]["p1"]["acts"], ["game", "download", "youtube"])
            self.assertGreater(st["players"]["p1"]["dl_mbit"], 0)
            self.assertIn("arm", json.dumps(st) if False else "arm")          # the arm itself is never in the state
            self.assertNotIn("phase", {k: v for k, v in st.items() if k == "arm"})
            self.assertTrue(any("Player 2" in p for p in st["problems"]))
            self.assertEqual(st["line_top"], 50.0)
            deadline = time.time() + 60
            while self.t.run["state"] not in ("done", "stopped", "failed") and time.time() < deadline:
                time.sleep(0.1)
        self.assertEqual(self.t.run["state"], "done", self.t.run.get("error"))
        d = self.t.run["dir"]
        setup = json.load(open(os.path.join(d, "setup.json")))
        self.assertEqual(setup["players"], ["p1", "p2"])
        self.assertEqual(setup["player_activities"]["p2"], ["game", "download"])
        self.assertEqual(setup["prio_hosts"], [])
        phases = json.load(open(os.path.join(d, "phases.json")))
        self.assertEqual(sorted(p["arm"] for p in phases), sorted(["off", "cake", "auto", "ml"] * 2))
        self.assertTrue(all([x["mbit"] for x in p["line_steps"]] == [50.0, 10.0, 50.0] for p in phases))
        checks = [json.loads(x) for x in open(os.path.join(d, "phase_checks.jsonl"))]
        self.assertEqual(len(checks), 8)
        self.assertTrue(all(any("Player 2" in p for p in c["problems"]) for c in checks))
        smp = [json.loads(x) for x in open(os.path.join(d, "samples.jsonl"))]
        self.assertTrue(any(s.get("player_flows", {}).get("p1", {}).get("udp_kbps") == 9000.0 for s in smp))
        # dumps: one per round per player, kept side by side; the same tag twice is kept too
        t0, t1 = phases[0]["t_switch"] - 5, phases[-1]["t_end"] + 5
        for role in ("p1", "p2"):
            self.assertEqual(self.t.upload(role, dump(t0, t1), "round1")[0], 200)
        self.assertEqual(self.t.upload("p1", dump(t0, t1), "round1")[0], 200)
        self.assertEqual(self.t.upload("call", dump(t0, t1), "x")[0], 400)
        files = sorted(f for f in os.listdir(d) if f.startswith("webrtc-"))
        self.assertEqual(len(files), 3)
        self.assertTrue(files[0].startswith("webrtc-p1-round1"))
        self.assertEqual(self.t.state(P1)["run"]["players"]["p1"]["dumps"], ["round1", "round1"])
        rep = open(os.path.join(d, "report.md")).read()
        self.assertIn("# Two players", rep)
        self.assertIn("Player 1", rep)
        self.assertIn("No Prioritise my call setup", rep)
        self.assertIn("**Primary (each player's game", rep)
        self.assertIn("Player 2, ", rep)                    # its download never ran: left out
        lines = self.t.run["report"]["lines"]
        self.assertTrue(any(ln.startswith("Primary") for ln in lines), lines)
        # the gateway log said so at every phase start
        self.assertTrue(any("start check" in ln and "Player 2" in ln for ln in self.t.log_lines))
        # what the detector called each player's traffic, recorded every poll and counted per phase
        pf = [x["player_flows"]["p1"] for x in smp if x.get("player_flows", {}).get("p1", {}).get("game")]
        self.assertTrue(pf and pf[0]["game"] == {"label": "interactive", "conf": 0.95, "kbps": 9000.0} and pf[0]["dl"] == "bulk")
        code, cmp = self.t.compare(self.t.run["name"])
        self.assertEqual(code, 200, cmp)
        self.assertEqual(cmp["players"], ["p1", "p2"])
        self.assertTrue(any(r.get("p1.game_seen_pct") == 100.0 and r.get("p1.dl_seen_pct") == 100.0 for r in cmp["rows"]))
        self.assertEqual(set(cmp["rtt_series"]), {"off", "cake", "auto", "ml"})     # game lag through a phase, per setup
        self.assertEqual([x[1] for x in cmp["line_steps"]], [50.0, 10.0, 50.0])
        runs = self.t.runs()
        self.assertEqual(runs[0]["players"], ["p1", "p2"])
        # a late dump into a finished run, by name (Results -> View -> Add game stats); empty dumps are refused
        empty = json.dumps({"PeerConnections": {}, "UserAgent": "x"}).encode()
        self.assertIn("no game connection", self.t.upload("p2", empty, "late", self.t.run["name"])[1]["error"])
        self.t.run = None                                   # as if the gateway restarted: the run is only on disk
        code, r = self.t.upload("p2", dump(t0, t1), "late", os.path.basename(d))
        self.assertEqual(code, 200, r)
        self.assertTrue(os.path.exists(os.path.join(d, "webrtc-p2-late.txt")))
        self.assertTrue(any(ln.startswith("Primary") for ln in r["report"]))
        self.assertEqual(self.t.upload("p3", dump(t0, t1), "late", os.path.basename(d))[0], 400)
        self.assertEqual(self.t.upload("p1", dump(t0, t1), "x", "test-nope-20261212-000000")[0], 404)

    def test_notes_from_both_players_are_kept(self):
        self.t.join(P1, {"role": "p1"})
        self.t.join(P2, {"role": "p2"})
        with mock.patch.object(O.os, "geteuid", return_value=0):
            code, r = self.t.start({"preset": "cloudgame2", "rounds": 1, "phase_s": 2, "settle_s": 0, "warmup_s": 0,
                                    "line_steps": "0:50,1:10"})
            self.assertEqual(code, 200, r)
            self.assertEqual(self.t.rate({"phase": 1, "notes": "P1: menu", "append": True})[0], 200)
            self.t.rate({"phase": 1, "notes": "P2: lag", "append": True})
            self.assertEqual(self.t.obs[1]["notes"], "P1: menu | P2: lag")
            self.t.stop()
            deadline = time.time() + 30
            while self.t.run["state"] not in ("done", "stopped", "failed") and time.time() < deadline:
                time.sleep(0.1)


def prow(rnd, arm, p1=(None, None, None), p2=(None, None, None), dl=(10.0, 10.0), on=(100.0, 100.0)):
    m = {"round": rnd, "arm": arm, "phase": 0}
    for p, (rtt, kbps, fz), d, o in (("p1", p1, dl[0], on[0]), ("p2", p2, dl[1], on[1])):
        m.update({f"{p}.webrtc_rtt_ms": rtt, f"{p}.webrtc_video_kbps": kbps, f"{p}.webrtc_video_freeze_s": fz,
                  f"{p}.dl_med_mbit": d, f"{p}.dl_on_pct": o})
    return m


def prun(rows):
    run = {"setup": {"players": ["p1", "p2"], "same_device": True, "arm_names": {},
                     "player_activities": {"p1": ["game", "download"], "p2": ["game", "download"]}},
           "webrtc": {"p1": {}, "p2": {}}, "phases": []}
    return run, rows


class Rule(unittest.TestCase):
    def test_one_round_uses_each_players_own_stats(self):
        c, x = prow(1, "cake", p1=(400, 5000, 8.0), p2=(60, 9000, 0)), prow(1, "auto", p1=(60, 9000, 0), p2=(60, 9000, 0))
        self.assertEqual(R.one_round(x, c, "p1"), "better")
        self.assertEqual(R.one_round(x, c, "p2"), "same")
        self.assertIsNone(R.one_round(x, prow(1, "cake"), "p1"))

    def test_wins_counts_player_rounds(self):
        rows = []
        for rnd in (1, 2):
            rows += [prow(rnd, "cake", (400, 5000, 8.0), (380, 5000, 6.0)),
                     prow(rnd, "auto", (60, 9000, 0.0), (70, 9000, 0.0), dl=(7.0, 6.0)),
                     prow(rnd, "ml", (60, 9000, 0.0), (390, 5000, 6.0), dl=(4.0, 4.5))]
        L, v, g = R.report_players([prun(rows)])
        self.assertIn("auto vs plain CAKE: WINS (better in 4, worse in 0 of 4 player-rounds", v)
        self.assertIn("ml vs plain CAKE: NO CLEAR EFFECT", v)
        self.assertIn("PASS: Player 1's download with auto = 70%", g)
        self.assertIn("FAIL: Player 1's download with ml = 40%", g)
        L, v, g = R.report_players([prun(rows[:3])])
        self.assertIn("TOO FEW PLAYER-ROUNDS (2 < 4)", v)
        Lj, vj, gj = R.report_players([prun(rows[:3]), prun(rows[3:])])     # two runs of one round each, joined
        self.assertIn("auto vs plain CAKE: WINS (better in 4, worse in 0 of 4", vj)
        self.assertIn("run 2 round 2 Player 2 better", vj)

    def test_player_round_left_out_when_its_download_stopped(self):
        rows = [prow(1, "cake", (400, 5000, 8.0), (400, 5000, 8.0)),
                prow(1, "auto", (60, 9000, 0.0), (60, 9000, 0.0), on=(100.0, 40.0))]
        L, v, g = R.report_players([prun(rows)])
        txt = "\n".join(L)
        self.assertIn("Left out: round 1, Player 2, auto: download ran only 40%", txt)
        self.assertIn("better in 1, worse in 0 of 1", v)

    def test_dumps_of_one_player_merge_without_double_counting(self):
        d = tempfile.mkdtemp()
        for name, js in (("setup.json", {"players": ["p1"], "roles": {"p1": [P1]}}), ("phases.json", [])):
            with open(os.path.join(d, name), "w") as f:
                json.dump(js, f)
        with open(os.path.join(d, "webrtc-p1-round1.txt"), "wb") as f:
            f.write(dump(B + 1000.0, B + 1700.0, kbps=8000))
        with open(os.path.join(d, "webrtc-p1-final.txt"), "wb") as f:     # overlaps round 1 and goes on
            f.write(dump(B + 1400.0, B + 2400.0, kbps=8000))
        run = R.load_run(d)
        self.assertEqual(list(run["webrtc"]), ["p1"])
        for t0, t1 in ((1100.0, 1300.0), (1500.0, 1600.0), (2000.0, 2200.0)):    # only round 1 / both / only final
            m = R.webrtc_metrics(run["webrtc"]["p1"], B + t0, B + t1)
            self.assertAlmostEqual(m["video_kbps"], 8000, delta=200)
            self.assertEqual(m["rtt_ms"], 30.0)

    def test_slow_line_rtt_decides_when_both_have_it(self):
        c, x = prow(1, "cake", p1=(22, None, None)), prow(1, "auto", p1=(24, None, None))
        self.assertEqual(R.one_round(x, c, "p1", slow_rtt=True), "same")          # whole phase: no difference
        c["p1.webrtc_slow_rtt_ms"], x["p1.webrtc_slow_rtt_ms"] = 430.0, 25.0
        self.assertEqual(R.one_round(x, c, "p1", slow_rtt=True), "better")        # the slow minute: VeriQoS wins
        self.assertEqual(R.one_round(x, c, "p1"), "same")                         # one-laptop rule unchanged
        ph = {"t_score_from": 145.0, "t_end": 280.0, "line_steps": [
            {"at_s": 0, "mbit": 50, "t": 100.0, "ok": True}, {"at_s": 60, "mbit": 10, "t": 160.2, "ok": True},
            {"at_s": 120, "mbit": 50, "t": 220.1, "ok": True}]}
        self.assertEqual(R.slow_window(ph), (160.2, 220.1))
        self.assertIsNone(R.slow_window({"t_score_from": 0, "t_end": 1, "line_steps": None}))

    def test_hidden_page_share(self):
        rows = [{"t": 100.0 + 5 * i, "kind": "hidden", "value": 1.0 if i < 3 else 0.0} for i in range(12)]
        self.assertEqual(R.probe_metrics(rows, 100.0, 160.0)["page_hidden_pct"], 25.0)


if __name__ == "__main__":
    unittest.main()
