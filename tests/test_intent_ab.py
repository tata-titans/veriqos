"""Prioritise-my-call A/B tools: client probe, gateway orchestrator, report.
Offline: a local UDP echo server, a fake controller API and synthetic run folders. No network needed.
Run: python3 -m unittest tests.test_intent_ab -v"""
import contextlib, csv, io, json, os, random, socket, sys, tempfile, threading, time, unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import ab_probe as P  # noqa: E402
import intent_ab as O  # noqa: E402
import intent_ab_report as R  # noqa: E402


# ---------------------------------------------------------------- probe
class Rows:
    def __init__(self):
        self.rows = []

    def emit(self, t, kind, target, value, lost=0, extra=""):
        self.rows.append((t, kind, target, value, lost, extra))


class TestProbe(unittest.TestCase):
    def test_dns_query_roundtrip(self):
        q = P.dns_query(0xBEEF, "one.one.one.one")
        self.assertEqual(P.dns_id(q), 0xBEEF)
        self.assertIn(b"\x03one\x03one\x03one\x03one\x00", q)
        self.assertEqual(q[-4:], b"\x00\x01\x00\x01")
        self.assertIsNone(P.dns_id(b"short"))

    def test_udp_probe_replies_then_losses(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        srv.bind(("127.0.0.1", 0))
        srv.settimeout(0.1)
        port = srv.getsockname()[1]
        echo_on = threading.Event()
        echo_on.set()
        done = threading.Event()

        def echo():
            while not done.is_set():
                try:
                    data, addr = srv.recvfrom(1500)
                except socket.timeout:
                    continue
                if echo_on.is_set():
                    srv.sendto(data, addr)
        threading.Thread(target=echo, daemon=True).start()
        out, stop = Rows(), threading.Event()
        P.UdpProbe("127.0.0.1", port, "x.test", 50, 0.3, out, stop).start()
        time.sleep(1.0)
        echo_on.clear()                   # server goes silent: every later query must be counted lost
        time.sleep(1.0)
        stop.set()
        done.set()
        time.sleep(0.1)
        ok = [r for r in out.rows if not r[4]]
        lost = [r for r in out.rows if r[4]]
        self.assertGreater(len(ok), 30)
        self.assertGreater(len(lost), 20)
        self.assertTrue(all(0 <= r[3] < 300 for r in ok))
        self.assertTrue(all(r[1] == "udp" and r[2].startswith("127.0.0.1:") for r in out.rows))

    def test_ping_gaps_become_lost_rows(self):
        tr = P.SeqTracker(1000.0, 0.2, 1)
        rows = []
        for line in ["PING 1.1.1.1 (1.1.1.1) 56(84) bytes of data.",
                     "64 bytes from 1.1.1.1: icmp_seq=1 ttl=57 time=20.1 ms",
                     "64 bytes from 1.1.1.1: icmp_seq=4 ttl=57 time=31.0 ms",
                     "64 bytes from 1.1.1.1: icmp_seq=4 ttl=57 time=31.0 ms (DUP!)",
                     "64 bytes from 1.1.1.1: icmp_seq=5 ttl=57 time=22 ms"]:
            rows += tr.feed(line)
        self.assertEqual([(round(t, 1), v) for t, v in rows],
                         [(1000.0, 20.1), (1000.2, None), (1000.4, None), (1000.6, 31.0), (1000.8, 22.0)])


# ---------------------------------------------------------------- orchestrator against a fake controller
class FakeGateway:
    def __init__(self):
        self.calls, self.intent, self.mode = [], None, "auto"
        self.auto_protect, self.classifier, self.auto = False, "rules", []
        self.live_toggle = True          # gateway can switch automatic protection live (4-arm test)
        self.floor_down, self.min_down = 1.0, 1.0   # GET /settings: VeriQoS's lowest limit, config min_down_mbit
        self.flows = []                  # GET /flows "flows" (one-laptop test: the call laptop's flows)
        self.plan = None                 # GET /settings "plan_mbit" (cloud game test), e.g. {"down": 50, "up": 1.6}
        gw = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, code, js):
                b = json.dumps(js).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                path = self.path.split("?")[0]
                gw.calls.append(("GET", path, None))
                now = time.time()
                if path == "/health":
                    return self.send(200, {"t": now})
                if path == "/info":
                    return self.send(200, {"label": "fake"})
                if path == "/settings":
                    st = {"floor_mbit": {"down": gw.floor_down, "up": 0.5}, "min_mbit": {"down": gw.min_down, "up": 0.25}}
                    if gw.plan:
                        st["plan_mbit"] = gw.plan
                    return self.send(200, st)
                if path == "/status":
                    return self.send(200, {"intent": gw.intent, "speed_limits_mbit": {"down": 17.1, "up": 5.7},
                                           "policy": {"experiment": gw.mode}, "checking_change": None,
                                           "auto_protected": gw.auto, "detector": {"auto_protect": gw.auto_protect}})
                if path == "/flows":
                    return self.send(200, {"flows": gw.flows, "classifier": {"mode": gw.classifier, "ml_available": True,
                                                          "ml_model": {"file": "own_gw.json.gz", "realtime_min_conf": 0.9}}})
                if path == "/devices":
                    devs = [{"addrs": [{"ip": ip}], "rate": {"down_mbit": mb, "up_mbit": 0.5}, "active": True,
                             "status": "connected"} for ip, mb in
                            (("10.42.0.23", 2.0), ("10.42.0.12", 14.0), ("10.42.0.99", 0.4))]
                    return self.send(200, {"devices": devs})
                if path == "/metrics":
                    return self.send(200, {"points": [{"t": now, "mbit": {"down": 16.0}, "rtt_ms": 50.0}]})
                if path == "/queue-view":
                    return self.send(200, {"series": {"down": [{"t": now, "mbit": [0, 14, 2, 0], "drops": [0, 3, 0, 0]}]},
                                           "lane": {"tin": 2}})
                if path == "/priority":
                    e = [{"id": "1", "state": "active", "receipt": "kept", "stages": [{"stage": "requested"}]}]
                    return self.send(200, {"entries": e})
                return self.send(404, {"error": "not found"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                b = json.loads(self.rfile.read(n) or b"{}")
                gw.calls.append(("POST", self.path, b))
                if self.path == "/experiment":
                    gw.mode, gw.intent = b["mode"], None
                    return self.send(200, {"mode": b["mode"]})
                if self.path == "/intent":
                    if gw.intent:
                        return self.send(409, {"error": "one intent at a time"})
                    gw.intent = {"hosts": b["hosts"]}
                    return self.send(200, {"status": "applied, verifying", "ledger_id": "1"})
                if self.path == "/run/event":
                    return self.send(200, {})
                if self.path == "/classifier":
                    released = list(gw.auto) if b.get("release") else []
                    gw.classifier = b.get("mode") or gw.classifier
                    if "auto_protect" in b and gw.live_toggle:
                        gw.auto_protect = b["auto_protect"]
                    gw.auto = (["10.42.0.31 tcp:9339"] if gw.classifier == "ml" and gw.auto_protect
                               else [])                                    # the game, only under ML
                    rep = {"status": "saved", "released": released}
                    if gw.live_toggle:
                        rep["auto_protect"] = gw.auto_protect
                    return self.send(200, rep)
                return self.send(404, {})

            def do_DELETE(self):
                gw.calls.append(("DELETE", self.path, None))
                if not gw.intent:
                    return self.send(404, {"error": "no active intent"})
                gw.intent = None
                return self.send(200, {"status": "cancelled"})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"


class TestOrchestrator(unittest.TestCase):
    def test_rotation_is_latin_square(self):
        arms = ["off", "auto", "prio"]
        orders = [O.rotation(arms, r) for r in range(3)]
        for pos in range(3):
            self.assertEqual(sorted(o[pos] for o in orders), sorted(arms))

    def test_full_run_against_fake_gateway(self):
        gw = FakeGateway()
        out = os.path.join(tempfile.mkdtemp(), "run")
        argv = ["intent_ab.py", "--network", "test", "--api", gw.url, "--device", "call=10.42.0.23",
                "--device", "bulk=10.42.0.12", "--rounds", "2", "--phase-s", "2", "--settle-s", "1",
                "--idle-s", "0", "--warmup-s", "0", "--poll-s", "0.2", "--yes", "--out", out]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            O.main()
        gw.srv.shutdown()
        phases = json.load(open(os.path.join(out, "phases.json")))
        self.assertEqual([p["arm"] for p in phases], ["off", "auto", "prio", "auto", "prio", "off"])
        prio = [p for p in phases if p["arm"] == "prio"]
        self.assertTrue(all(p["intent_held_pct"] == 100.0 for p in prio))
        self.assertTrue(all(p["intent_ledger"]["state"] == "active" for p in prio))
        posts = [c[2] for c in gw.calls if c[:2] == ("POST", "/intent")]
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0]["hosts"], ["10.42.0.23"])
        writes = [c for c in gw.calls if c[0] in ("POST", "DELETE") and c[1] != "/run/event"]
        self.assertEqual(writes[-2][:2], ("DELETE", "/intent"))           # cleanup: no priority left behind
        self.assertEqual(writes[-1], ("POST", "/experiment", {"mode": "auto"}))
        smp = [json.loads(x) for x in open(os.path.join(out, "samples.jsonl"))]
        self.assertTrue(smp and all("roles" in s for s in smp))
        self.assertEqual(smp[0]["roles"]["bulk"]["down_mbit"], 14.0)
        self.assertEqual(smp[0]["roles"]["others"]["n_active"], 1)
        for p in phases:
            tag = f"{p['phase']:02d}_{p['arm']}"
            for pre in ("metrics", "queue", "priority"):
                self.assertTrue(os.path.exists(os.path.join(out, f"{pre}_{tag}.json")))
        obs = list(csv.reader(open(os.path.join(out, "observations.csv"))))
        self.assertEqual(obs[0], O.OBS_COLS)
        self.assertEqual(len(obs), 1 + 6)

    def test_fixed_limit_mode(self):
        gw = FakeGateway()
        out = os.path.join(tempfile.mkdtemp(), "run")
        argv = ["intent_ab.py", "--network", "capped", "--api", gw.url, "--device", "call=10.42.0.23",
                "--arms", "auto,prio", "--fixed", "8.5,4", "--line", "emulated 10 Mbit/s cap",
                "--rounds", "1", "--phase-s", "1", "--settle-s", "0", "--idle-s", "0", "--warmup-s", "0",
                "--poll-s", "0.2", "--yes", "--out", out]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            O.main()
        gw.srv.shutdown()
        exp = [c[2] for c in gw.calls if c[:2] == ("POST", "/experiment")]
        self.assertIn({"mode": "fixed", "down_mbit": 8.5, "up_mbit": 4.0}, exp)
        self.assertNotIn({"mode": "none"}, exp)
        self.assertEqual(exp[-1], {"mode": "auto"})                  # cleanup still returns to autorate
        setup = json.load(open(os.path.join(out, "setup.json")))
        self.assertEqual(setup["shaper"], "fixed 8.5/4 Mbit/s")
        self.assertEqual(setup["line"], "emulated 10 Mbit/s cap")
        self.assertIn("fixed 8.5/4", setup["arm_names"]["prio"])

    def test_classifier_arms_release_and_cleanup(self):
        gw = FakeGateway()
        gw.auto_protect = True
        out = os.path.join(tempfile.mkdtemp(), "run")
        argv = ["intent_ab.py", "--network", "capped", "--api", gw.url, "--device", "call=10.42.0.23",
                "--device", "game=10.42.0.31", "--arms", "off,rules,ml", "--fixed", "8.5,4",
                "--rounds", "1", "--phase-s", "1", "--settle-s", "0", "--idle-s", "0", "--warmup-s", "0",
                "--poll-s", "0.2", "--yes", "--out", out]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            O.main()
        gw.srv.shutdown()
        cls = [c[2] for c in gw.calls if c[:2] == ("POST", "/classifier")]
        self.assertEqual([c["mode"] for c in cls], ["rules", "rules", "ml", "rules"])   # warm-up, 2 arms, cleanup
        self.assertTrue(all(c["release"] is True for c in cls))
        self.assertEqual(gw.classifier, "rules")
        self.assertNotIn(("POST", "/intent"), [c[:2] for c in gw.calls])
        smp = [json.loads(x) for x in open(os.path.join(out, "samples.jsonl"))]
        ph = {p["phase"]: p["arm"] for p in json.load(open(os.path.join(out, "phases.json")))}
        self.assertTrue(any(s["auto_protected"] for s in smp if ph.get(s["phase"]) == "ml"))
        self.assertIn("automatic protection (ML)", json.load(open(os.path.join(out, "setup.json")))["arm_names"]["ml"])

    def test_preflight_for_classifier_arms(self):
        gw = FakeGateway()
        api = O.Api(gw.url)
        _, stop, _ = O.preflight(api, {"call": ["10.42.0.23"]}, [], arms=["off", "rules", "ml"])
        self.assertTrue(any("need automatic protection" in x for x in stop))       # auto_protect is off
        gw.auto_protect = True
        _, stop, warn = O.preflight(api, {"call": ["10.42.0.23"]}, [], arms=["off", "rules", "ml"])
        self.assertEqual(stop, [])
        self.assertTrue(any("realtime" in w or ">= 0.9" in w for w in warn))
        gw.auto_protect = False                                  # 4-arm test: switched live, config value unused
        _, stop, _ = O.preflight(api, {"call": ["10.42.0.23"]}, [], arms=["off", "auto", "ml", "prio"])
        self.assertEqual(stop, [])
        self.assertFalse(gw.auto_protect)                        # preflight changed nothing
        gw.live_toggle = False                                   # an older gateway: refused
        _, stop, _ = O.preflight(api, {"call": ["10.42.0.23"]}, [], arms=["off", "auto", "ml", "prio"])
        self.assertTrue(any("cannot switch automatic protection live" in x for x in stop))
        gw.srv.shutdown()

    def test_four_arm_run_switches_auto_protect_per_arm(self):
        gw = FakeGateway()
        out = os.path.join(tempfile.mkdtemp(), "run")
        argv = ["intent_ab.py", "--network", "capped", "--api", gw.url, "--device", "call=10.42.0.23",
                "--device", "game=10.42.0.31", "--arms", "off,auto,ml,prio", "--fixed", "8.5,4",
                "--rounds", "1", "--phase-s", "1", "--settle-s", "0", "--idle-s", "0", "--warmup-s", "0",
                "--poll-s", "0.2", "--yes", "--out", out]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            O.main()
        gw.srv.shutdown()
        phases = json.load(open(os.path.join(out, "phases.json")))
        for ph in phases:
            sent = [r["step"] for r in ph["replies"]]
            if ph["arm"] == "ml":
                self.assertIn("POST /classifier ml", sent)
            else:
                self.assertIn("POST /classifier auto_protect off", sent)
            self.assertEqual("POST /intent" in sent, ph["arm"] == "prio")
        cls = [c[2] for c in gw.calls if c[:2] == ("POST", "/classifier")]
        self.assertTrue(any(c.get("mode") == "ml" and c.get("auto_protect") is True for c in cls))
        self.assertEqual(cls[-1].get("auto_protect"), False)     # cleanup: back to the value before the run
        self.assertFalse(gw.auto_protect)
        self.assertEqual(gw.classifier, "rules")
        smp = [json.loads(x) for x in open(os.path.join(out, "samples.jsonl"))]
        arm = {p["phase"]: p["arm"] for p in phases}
        self.assertTrue(any(s["auto_protected"] for s in smp if arm.get(s["phase"]) == "ml"))
        self.assertFalse(any(s["auto_protected"] for s in smp if arm.get(s["phase"]) in ("auto", "prio")))

    def test_parse_fixed(self):
        self.assertEqual(O.parse_fixed("8.5,4"), (8.5, 4.0))
        self.assertIsNone(O.parse_fixed(None))
        for bad in ("8", "a,b", "0,4"):
            with self.assertRaises(SystemExit):
                O.parse_fixed(bad)

    def test_preflight_stops_on_auto_protect(self):
        gw = FakeGateway()
        api = O.Api(gw.url)
        with mock.patch.object(api, "get", side_effect=lambda p: {"/status": {"detector": {"auto_protect": True}},
                                                                    "/devices": {"devices": []}}.get(p, {})):
            _, stop, warn = O.preflight(api, {"call": ["10.42.0.23"]}, ["call"])
        gw.srv.shutdown()
        self.assertTrue(any("auto_protect" in s for s in stop))
        self.assertTrue(any("not in the gateway's device list" in w for w in warn))


# ---------------------------------------------------------------- report on a synthetic run
T0 = 1_780_000_000.0
PHASE, SETTLE = 20, 5


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def synth_run(prio_ms, auto_ms, off_ms, rounds=6, bulk_prio=13.0, offset_s=1.5, seed=1, arms=("off", "auto", "prio"),
              lane=None):
    """lane: {arm: {role: [auto_protected entries]}} for the classifier arms (rules/ml)."""
    """A run folder as intent_ab.py + ab_probe.py would leave it. offset_s: gateway clock - device clock."""
    rnd = random.Random(seed)
    d = tempfile.mkdtemp()
    arms = list(arms)
    setup = {"network": "synthetic", "args": {"phase_s": PHASE, "settle_s": SETTLE}, "prioritise": ["call"],
             "prio_hosts": ["10.42.0.23"], "arm_names": O.ARMS, "warnings": [],
             "roles": {"call": ["10.42.0.23"], "game": ["10.42.0.31"], "stream": ["10.42.0.40"], "bulk": ["10.42.0.12"]}}
    phases, samples, probe = [], [], []
    base = {"off": off_ms, "auto": auto_ms, "prio": prio_ms, "rules": auto_ms, "ml": prio_ms}
    idx = 0
    t = T0
    for r in range(1, rounds + 1):
        for arm in O.rotation(arms, r - 1):
            idx += 1
            phases.append({"phase": idx, "round": r, "arm": arm, "label": f"ab-{idx:02d}", "t_switch": t,
                           "t_score_from": t + SETTLE, "t_end": t + PHASE,
                           "intent_held_pct": 100.0 if arm == "prio" else None,
                           "intent_ledger": {"state": "active"} if arm == "prio" else None})
            for k in range(0, PHASE * 20):                      # 2 targets x 10/s
                ts = t + k / 20
                tgt = "1.1.1.1" if k % 2 else "8.8.8.8"
                lost = rnd.random() < (0.02 if arm != "prio" else 0.002)
                v = "" if lost else round(base[arm] + rnd.uniform(-5, 5) + (40 if rnd.random() < 0.06 else 0), 2)
                probe.append([round(ts - offset_s, 3), "udp", tgt, v, int(lost), ""])
            for k in range(0, PHASE, 2):
                bulk = {"off": 15.0, "auto": 14.0, "prio": bulk_prio, "rules": 14.0, "ml": bulk_prio}[arm]
                samples.append({"t": t + k, "phase": idx, "roles": {"bulk": {"down_mbit": bulk}, "call": {"down_mbit": 2.0}},
                                "limits_mbit": {"down": 17.0}, "policy": {"experiment": "none" if arm == "off" else "auto"},
                                "auto_protected": [x for v in ((lane or {}).get(arm) or {}).values() for x in v]})
            t += PHASE
    for k in range(0, int(t - T0), 15):
        probe.append([round(T0 + k - offset_s, 3), "clock", "api", offset_s * 1000, 0, 3.0])
    probe.sort(key=lambda x: x[0])
    json.dump(setup, open(os.path.join(d, "setup.json"), "w"))
    json.dump(phases, open(os.path.join(d, "phases.json"), "w"))
    with open(os.path.join(d, "samples.jsonl"), "w") as f:
        for s in samples:
            f.write(json.dumps(s) + "\n")
    with open(os.path.join(d, "probe-call-20261128-160000.csv"), "w", newline="") as f:
        f.write("# " + json.dumps({"role": "call"}) + "\n")
        w = csv.writer(f)
        w.writerow(P.Writer.COLS)
        w.writerows(probe)
    return d, phases, offset_s


def write_rtt_dump(d, phases, off, rtt_by_arm):
    """A webrtc-internals dump whose call RTT (s) follows the arm of each phase (device clock = gateway - off)."""
    t_a, t_b = phases[0]["t_switch"], phases[-1]["t_end"]
    n = int(t_b - t_a) + 1
    arm_at = lambda t: next((p["arm"] for p in phases if p["t_switch"] <= t < p["t_end"]), phases[-1]["arm"])
    rtt = [rtt_by_arm[arm_at(t_a + i)] for i in range(n)]
    stats = {"CP1-currentRoundTripTime": {"startTime": iso(t_a - off), "endTime": iso(t_a - off + n - 1),
                                          "statsType": "candidate-pair", "values": json.dumps(rtt)}}
    with open(os.path.join(d, "webrtc-call.txt"), "w") as f:
        json.dump({"PeerConnections": {"1-1": {"stats": stats}}}, f)


class TestReport(unittest.TestCase):
    def test_sign_flip(self):
        self.assertAlmostEqual(R.sign_flip_p([-5] * 6), 2 / 64)
        self.assertEqual(R.sign_flip_p([0, 0]), None)
        self.assertGreater(R.sign_flip_p([-5, 4, -3, 6]), 0.5)

    def test_helps_when_priority_lowers_call_delay(self):
        d, _, _ = synth_run(prio_ms=60, auto_ms=120, off_ms=300)
        txt, rows, v, g = R.report_run(R.load_run(d))
        self.assertTrue(v.startswith("HELPS"), v)
        self.assertTrue(g.startswith("PASS"), g)
        prio = [m for m in rows if m["arm"] == "prio"]
        self.assertTrue(all(50 <= m["call.udp_med_ms"] <= 70 for m in prio))
        self.assertTrue(all(m["call.udp_loss_pct"] < 1.5 for m in prio))
        self.assertIn("Paired by round: prio minus auto", txt)
        self.assertIn("call device · UDP to internet, p95 RTT", txt)

    def test_classifier_run_ml_vs_off_and_lane_checks(self):
        lane = {"rules": {"call": ["10.42.0.23 udp:50000"]},
                "ml": {"call": ["10.42.0.23 udp:50000"], "game": ["10.42.0.31 tcp:9339"]}}
        d, phases, off = synth_run(prio_ms=60, auto_ms=62, off_ms=300, arms=("off", "rules", "ml"), lane=lane)
        # the probe is not the call's flow, so with classifier arms it never decides: no dump, no verdict
        _, _, v, _ = R.report_run(R.load_run(d))
        self.assertTrue(v.startswith("NO DATA"), v)
        write_rtt_dump(d, phases, off, {"off": 0.300, "rules": 0.062, "ml": 0.060})
        txt, rows, v, g = R.report_run(R.load_run(d))
        self.assertTrue(v.startswith("HELPS"), v)                       # primary: ml vs off
        self.assertIn("call RTT (WebRTC)", txt)
        self.assertIn("Primary (the call, ml vs off)", txt)
        self.assertIn("Secondary (the call, ml vs rules", txt)
        self.assertIn("Game in the priority lane, ml: in 6 of 6 phases", txt)
        self.assertIn("Game in the priority lane, rules: in 0 of 6 phases", txt)
        self.assertIn("false alarms in ml phases: PASS", txt)
        self.assertIn("Paired by round: ml minus rules", txt)
        lane["ml"]["stream"] = ["10.42.0.40 udp:443"]
        d, _, _ = synth_run(prio_ms=60, auto_ms=62, off_ms=300, arms=("off", "rules", "ml"), lane=lane)
        txt, _, _, _ = R.report_run(R.load_run(d))
        self.assertIn("false alarms in ml phases: FAIL", txt)

    def test_no_effect_and_starved_bulk(self):
        d, _, _ = synth_run(prio_ms=118, auto_ms=120, off_ms=300, bulk_prio=5.0, seed=2)
        _, _, v, g = R.report_run(R.load_run(d))
        self.assertTrue(v.startswith("NO CLEAR EFFECT"), v)
        self.assertTrue(g.startswith("FAIL"), g)

    def test_too_few_rounds(self):
        d, _, _ = synth_run(prio_ms=60, auto_ms=120, off_ms=300, rounds=3)
        _, _, v, _ = R.report_run(R.load_run(d))
        self.assertTrue(v.startswith("TOO FEW ROUNDS"), v)

    def test_clock_offset_aligns_probe(self):
        # if the offset were ignored, 1.5 s of each phase would be scored against the wrong arm;
        # with clean phases the prio median must sit at its own level
        d, phases, _ = synth_run(prio_ms=60, auto_ms=200, off_ms=200)
        run = R.load_run(d)
        ph = next(p for p in phases if p["arm"] == "prio")
        rows = [x for x in run["probes"]["call"]["rows"] if ph["t_switch"] <= x["t"] < ph["t_switch"] + 1.4
                and x["kind"] == "udp" and x["value"] is not None]
        self.assertTrue(rows and max(x["value"] for x in rows) < 110)

    def test_webrtc_dump_and_observations(self):
        d, phases, off = synth_run(prio_ms=60, auto_ms=120, off_ms=300)
        stats = {}
        t_a, t_b = T0 - off, phases[-1]["t_end"] - off                 # device clock
        n = int(t_b - t_a) + 1
        def put(sid, name, typ, vals):
            stats[f"{sid}-{name}"] = {"startTime": iso(t_a), "endTime": iso(t_a + n - 1), "statsType": typ,
                                      "values": json.dumps(vals)}
        put("IT01A1", "kind", "inbound-rtp", ["audio"] * n)
        put("IT01A1", "packetsReceived", "inbound-rtp", [50 * i for i in range(n)])
        put("IT01A1", "packetsLost", "inbound-rtp", [i // 10 for i in range(n)])
        put("IT01A1", "jitter", "inbound-rtp", [0.012] * n)
        put("IT01V1", "kind", "inbound-rtp", ["video"] * n)
        put("IT01V1", "packetsReceived", "inbound-rtp", [300 * i for i in range(n)])
        put("IT01V1", "framesPerSecond", "inbound-rtp", [30] * n)
        put("IT01V1", "freezeCount", "inbound-rtp", [i // 100 for i in range(n)])
        put("CP1", "bytesReceived", "candidate-pair", [1000 * i for i in range(n)])
        put("CP1", "currentRoundTripTime", "candidate-pair", [0.08] * n)
        json.dump({"PeerConnections": {"123-1": {"stats": stats}}}, open(os.path.join(d, "webrtc-call.txt"), "w"))
        with open(os.path.join(d, "observations.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(O.OBS_COLS)
            for p in phases:
                w.writerow([p["phase"], "", 5 if p["arm"] == "prio" else 3, "no", "", "", ""])
        txt, rows, _, _ = R.report_run(R.load_run(d))
        m = rows[0]
        self.assertEqual(m["call.webrtc_audio_jitter_ms"], 12.0)
        self.assertEqual(m["call.webrtc_video_fps"], 30)
        self.assertEqual(m["call.webrtc_rtt_ms"], 80.0)
        self.assertAlmostEqual(m["call.webrtc_audio_loss_pct"], 0.2, delta=0.1)
        self.assertEqual({x["obs.call_quality_1to5"] for x in rows if x["arm"] == "prio"}, {5.0})
        self.assertIn("call audio jitter (WebRTC)", txt)
        self.assertIn("WebRTC dumps: call", txt)

    def test_video_bitrate_alone_can_show_help(self):
        # RTT and probe identical in both arms, but the call receives more video with priority
        d, phases, off = synth_run(prio_ms=120, auto_ms=120, off_ms=300)
        arm_at = [(p["t_switch"] - off, p["t_end"] - off, p["arm"]) for p in phases]
        t_a, t_b = phases[0]["t_switch"] - off, phases[-1]["t_end"] - off
        n = int(t_b - t_a) + 1
        rate = {"off": 300_000, "auto": 150_000, "prio": 250_000}       # bytes/s received
        cum, b = [], 0
        for i in range(n):
            t = t_a + i
            arm = next((a for x, y, a in arm_at if x <= t < y), "auto")
            b += rate[arm]
            cum.append(b)
        stats = {}
        def put(sid, name, typ, vals):
            stats[f"{sid}-{name}"] = {"startTime": iso(t_a), "endTime": iso(t_a + n - 1), "statsType": typ,
                                      "values": json.dumps(vals)}
        put("IT01V1", "kind", "inbound-rtp", ["video"] * n)
        put("IT01V1", "packetsReceived", "inbound-rtp", [100 * i for i in range(n)])
        put("IT01V1", "bytesReceived", "inbound-rtp", cum)
        put("CP1", "bytesReceived", "candidate-pair", cum)
        put("CP1", "currentRoundTripTime", "candidate-pair", [0.08] * n)
        json.dump({"PeerConnections": {"1-1": {"stats": stats}}}, open(os.path.join(d, "webrtc-call.txt"), "w"))
        txt, rows, v, _ = R.report_run(R.load_run(d))
        self.assertTrue(v.startswith("HELPS"), v)
        self.assertIn("video bitrate: priority/no priority = 167%", v)
        self.assertIn("latency, call RTT (WebRTC): median change +0 ms", v)
        prio = [m for m in rows if m["arm"] == "prio"]
        self.assertTrue(all(abs(m["call.webrtc_video_kbps"] - 2000) < 60 for m in prio))

    def test_warns_when_cake_never_queued(self):
        d, phases, _ = synth_run(prio_ms=118, auto_ms=120, off_ms=300)
        for p in phases:
            pts = [{"t": p["t_switch"] + k, "backlog": [0, 0, 0, 0], "mbit": [0, 5, 0.1, 0], "drops": [0, 0, 0, 0]}
                   for k in range(PHASE)]
            json.dump({"series": {"down": pts}, "lane": {"tin": 2}},
                      open(os.path.join(d, f"queue_{p['phase']:02d}_{p['arm']}.json"), "w"))
        txt, rows, _, _ = R.report_run(R.load_run(d))
        self.assertIn("CAKE held a download queue in only 0% of seconds", txt)
        self.assertEqual(rows[0]["gw.cake_queued_down_pct"], 0.0)

    def test_parse_time_formats(self):
        self.assertEqual(R.parse_time("2026-11-28T10:00:00.000Z"), datetime(2026, 11, 28, 10, tzinfo=timezone.utc).timestamp())
        self.assertEqual(R.parse_time("Sat Nov 28 2026 15:30:00 GMT+0530 (India Standard Time)"),
                         datetime(2026, 11, 28, 10, tzinfo=timezone.utc).timestamp())

    def test_main_writes_report_and_csv(self):
        d1, _, _ = synth_run(prio_ms=60, auto_ms=120, off_ms=300)
        d2, _, _ = synth_run(prio_ms=118, auto_ms=120, off_ms=150, seed=3)
        out = os.path.join(tempfile.mkdtemp(), "r.md")
        with mock.patch.object(sys, "argv", ["x", d1, d2, "--out", out]), contextlib.redirect_stdout(io.StringIO()):
            R.main()
        md = open(out).read()
        self.assertEqual(md.count("## Network: synthetic"), 2)
        rows = list(csv.DictReader(open(out[:-3] + "_phases.csv")))
        self.assertEqual(len(rows), 36)


if __name__ == "__main__":
    unittest.main()
