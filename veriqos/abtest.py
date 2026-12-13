"""The dashboard's Test page (/test): run the A/B test from a browser, with no terminal on any client device.

The gateway runs the same orchestrator as tools/intent_ab.py (Runner, prepare, execute) in a thread, talking to
its own API, and builds the same report (tools/intent_ab_report.py) when the run ends. Client devices open /test in
a browser and pick a role; the page measures there and posts here:
  /abtest/probe    raw measurements, written as probe-<role>-web.csv (the same columns as tools/ab_probe.py;
                   "http" = small HTTPS requests to the internet, "hop" = requests to the gateway, "dl" = Mbit/s of
                   the in-browser download). Each batch also gives a clock reading (gateway clock - device clock).
  /abtest/rate     blind ratings per phase -> observations.csv
  /abtest/upload   the call's chrome://webrtc-internals dump -> webrtc-<role>.txt (the report is rebuilt)
Everything of one run stays in one folder (~/veriqos-runs/test-<network>-<time>/ of the config file's owner), and
/abtest/zip hands it out as one file. The arms stay hidden on the page while the run is going (blind ratings).
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import sys
import statistics
import threading
import time
import types
import zipfile
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.join(os.path.dirname(HERE), "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)
import intent_ab as O              # noqa: E402
import intent_ab_report as R       # noqa: E402

ROLES = ("call", "game", "stream", "bulk", "stream2", "stream3",   # stream2/3: the Evaluator's "3 TVs" test
         "p1", "p2", "p3", "p4")                                     # p1..p4: the players of the cloud game test
HISTORY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_history.json")
PRESETS = {"classifier": ["off", "rules", "ml"], "intent": ["off", "auto", "prio"],
           "full": ["off", "auto", "ml", "prio"],   # 4-arm: off / CAKE only / ML detection / Prioritise my call
           "linedrop": ["off", "cake", "cakelow", "auto", "prio"],  # line drops mid-call: no shaping, plain CAKE
           # (typed-in, safe-low), VeriQoS, VeriQoS + Prioritise my call (docs/LINE_DROP_TEST.md)
           "onelaptop": ["off", "cake", "ml", "prio"],   # one laptop: call + download in the same browser, nothing
           # else on the network (docs/ONE_LAPTOP_TEST.md); the page may pick any 2+ of ONE_LAPTOP_ARMS
           "cloudgame2": ["off", "cake", "auto", "ml"],  # players, each a cloud game + download, on a changing
           # line (docs/CLOUD_GAME_2P_TEST.md; its own page /cloudgame)
           # Evaluator page (veriqos/evaluator.py, docs/EVALUATOR.md): the brief's three scenarios. The page picks a
           # subset ("arms" in the start body); normal router (off) and VeriQoS (auto) are always in it.
           "ev_call": ["off", "auto", "prio"], "ev_drop": ["off", "cake", "auto", "prio"],
           "ev_home": ["off", "cake", "auto", "prio"]}
EV_PRESETS = ("ev_call", "ev_drop", "ev_home")
ONE_LAPTOP_ARMS = ("off", "cake", "auto", "ml", "prio")
ONE_LAPTOP_ACTS = ("download", "upload", "youtube")   # besides the call; the page runs download/upload itself
LINE_STEPS = "0:20,60:3,120:20"    # line-drop default (docs/LINE_DROP_TEST.md): 2.5-minute phases, 20 -> 3 -> 20
# Two-player cloud game test (docs/CLOUD_GAME_2P_TEST.md): Player 1 and Player 2 each play a cloud game in Chrome
# (WebRTC) while their /cloudgame page runs a background download; the line steps 50 -> 10 -> 50 in every phase.
PLAYERS = ("p1", "p2", "p3", "p4")          # the page shows Player 1 and adds more with "Add player"
PLAYER_NAME = {"p1": "Player 1", "p2": "Player 2", "p3": "Player 3", "p4": "Player 4"}
CG_ARMS = ("off", "cake", "auto", "ml")       # no router QoS, plain CAKE (fixed), VeriQoS autorate, + automatic protection
CG_ACTS = ("download", "youtube")             # besides the game; the page runs the download itself
CG_STEPS = "0:50,60:10,120:50"
CG_FIXED = "42.5,5"                           # plain CAKE: 85% of the 50 line (as 17 for 20); up 5 = VeriQoS floor up
# (12 Dec: plan_up 6 / min_up 5 on the gateway, so ping fallback cannot cut the upload to 0.5)
DL_STALE_S = 8.0                              # a player's download with no reading for this long = not running
PAGE_STALE_S = 15.0                           # a player's page that sent nothing for this long = closed or asleep
LOBBY_S = 30.0                                # a joined device not seen for this long is shown as gone
RATE_FIELDS = {"call_quality_1to5": "1-5", "call_freeze_or_robot_voice": "yn", "youtube_quality": "1-5",
               "youtube_buffering": "yn", "game_lag_1to5": "1-5", "notes": "text"}
MAX_PROBE_ROWS = 2000            # per batch
MAX_UPLOAD = 40 * 2 ** 20        # a long call's webrtc-internals dump is a few MB
MAX_UNPACKED = 400 * 2 ** 20     # a gzipped dump, unpacked
PROBE_KINDS = ("http", "hop", "dl", "ul", "hidden")   # ul = the one-laptop test's in-browser upload (Mbit/s);
# hidden = the cloud game page's tab is hidden (1) or visible (0), sent every few seconds
# "Also record as dataset": each role's device is recorded once per scored phase, as a dataset session
REC_USE_CASE = {"call": "video_call", "game": "game", "stream": "streaming", "bulk": "download",
                "stream2": "streaming", "stream3": "streaming", "p1": "game", "p2": "game", "p3": "game", "p4": "game"}
REC_APP = {"call": "meet", "game": "clash-royale", "stream": "youtube-chrome", "bulk": "browser-download",
           "stream2": "youtube-chrome", "stream3": "youtube-chrome",
           "p1": "xbox-cloud", "p2": "xbox-cloud", "p3": "xbox-cloud", "p4": "xbox-cloud"}
REC_COLS = ["recording", "run", "phase", "round", "role", "device", "use_case", "app", "start", "status", "arm"]
MIN_PHASE_S = 30                 # tests lower these two
POLL_S = 2.0
_SAFE = re.compile(r"[^a-z0-9_-]+")


def slug(text, n=24):
    return _SAFE.sub("-", str(text or "").lower()).strip("-")[:n] or "x"


class AbTest:
    def __init__(self, base_dir, api_url, uid=None, gid=None, error=None, clock=time.time, datarec=None,
                 aliases=None):
        self.base, self.api_url, self.uid, self.gid = base_dir, api_url, uid, gid
        self.datarec, self.aliases = datarec, aliases      # dataset recorder (datarec.py); aliases() -> {ip: name}
        self.error, self.clock = error, clock
        self.wan_cap = O.WAN_CAP     # line-drop test: tools/wan_cap.sh (the controller runs as root)
        self.lock = threading.Lock()
        self.run = None              # {"dir", "name", "runner", "args", "arms", "roles", "started", "state", ...}
        self.thread = None
        self.writers = {}            # role -> csv file handle (probe-<role>-web.csv)
        self.obs = {}                # phase -> {field: value}
        self.log_lines = []
        self._cmp_cache, self._cmp_lock = {}, threading.Lock()   # cloud game comparisons (dumps are slow to read)
        self.lobby = {}              # cloud game test: player -> {"ip", "acts", "t"}: devices that joined on /cloudgame

    # ---------------------------------------------------------------- files
    def _own(self, path):
        if self.uid is not None:
            try:
                os.chown(path, self.uid, self.gid if self.gid is not None else -1)
            except OSError:
                pass

    def _mkdirs(self, path):
        os.makedirs(path, exist_ok=True)
        p = path
        while p.startswith(self.base) and p != os.path.dirname(p):
            self._own(p)
            if p == self.base:
                break
            p = os.path.dirname(p)

    def _log(self, msg):
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        with self.lock:
            self.log_lines = (self.log_lines + [line])[-40:]

    # ---------------------------------------------------------------- start / stop
    def start(self, body):
        """body: {"preset": classifier|intent, "devices": {role: ip}, "fixed": "8.5,3" or "", "rounds", "phase_s",
        "settle_s", "warmup_s", "network", "line"} -> (code, reply)."""
        if self.error:
            return 503, {"error": self.error}
        with self.lock:
            if self.run and self.run["state"] in ("starting", "running"):
                return 409, {"error": "a test is already running: stop it first"}
        preset = body.get("preset", "classifier")
        if preset not in PRESETS:
            return 400, {"error": f"preset must be one of {', '.join(PRESETS)}"}
        arms = list(PRESETS[preset])
        if preset in EV_PRESETS:          # the Evaluator page: a subset of the preset's arms, in the preset's order
            want = body.get("arms") or ["off", "auto"]
            if not isinstance(want, list) or any(x not in arms for x in want) or not {"off", "auto"} <= set(want):
                return 400, {"error": f"arms: a subset of {', '.join(arms)} with off and auto"}
            arms = [x for x in arms if x in want]
        devices = {r: str(ip).strip() for r, ip in (body.get("devices") or {}).items() if r in ROLES and str(ip).strip()}
        one, cg = preset == "onelaptop", preset == "cloudgame2"
        pacts = {}
        if cg:                        # two players: the devices that joined on /cloudgame (or the ones given)
            with self.lock:
                lobby = {p: dict(v) for p, v in self.lobby.items()}
            devices = {p: devices.get(p) or (lobby.get(p) or {}).get("ip") for p in PLAYERS}
            devices = {p: ip for p, ip in devices.items() if ip}
            if not devices:
                return 400, {"error": "no player has joined yet: open http://10.42.0.1:8080/cloudgame on each gaming "
                                      "device and tap its Player button"}
            want = body.get("arms") or arms
            if not isinstance(want, list) or any(x not in CG_ARMS for x in want) or "cake" not in want \
                    or not any(x in ("auto", "ml") for x in want):
                return 400, {"error": "keep Plain CAKE and at least one VeriQoS setup (VeriQoS is compared with plain CAKE)"}
            arms = [x for x in CG_ARMS if x in want]
            given = body.get("player_activities") or {}
            for p in devices:
                got = given.get(p) if isinstance(given.get(p), list) else (lobby.get(p) or {}).get("acts") or []
                pacts[p] = ["game"] + [x for x in CG_ACTS if x in got]
        elif "call" not in devices:
            return 400, {"error": "pick the call device"}
        acts = []
        ev_one = preset in EV_PRESETS and body.get("same_device") is True   # Evaluator: the call laptop also downloads
        if ev_one:
            devices = {"call": devices["call"]}
            acts = [x for x in ONE_LAPTOP_ACTS if x in (body.get("activities") or [])] or ["download"]
        if one:                       # only the call laptop is in the test; everything runs on it
            devices = {"call": devices["call"]}
            want = body.get("arms") or arms
            if not isinstance(want, list) or any(x not in ONE_LAPTOP_ARMS for x in want) or len(set(want)) < 2:
                return 400, {"error": f"pick at least 2 setups from {', '.join(ONE_LAPTOP_ARMS)}"}
            arms = [x for x in ONE_LAPTOP_ARMS if x in want]
            acts = [x for x in ONE_LAPTOP_ACTS if x in (body.get("activities") or [])]
            if not acts:
                return 400, {"error": "pick at least one thing to run on the call laptop besides the call "
                                      "(download, upload or YouTube)"}
        if len(set(devices.values())) != len(devices):
            return 400, {"error": "each player needs their own device" if cg else "each role needs its own device"}
        try:
            rounds = int(body.get("rounds", 6))
            phase_s = int(body.get("phase_s", 180))
            settle_s = int(body.get("settle_s", 45))
            warmup_s = int(body.get("warmup_s", 30))
        except (TypeError, ValueError):
            return 400, {"error": "rounds, phase and settle must be whole numbers"}
        if not (1 <= rounds <= 12 and MIN_PHASE_S <= phase_s <= 900 and 0 <= settle_s < phase_s and 0 <= warmup_s <= 600):
            return 400, {"error": f"rounds 1-12, phase {MIN_PHASE_S}-900 s, settle shorter than the phase, warm-up <= 600 s"}
        fixed = str(body.get("fixed") or "").strip() or None
        fixed_low = str(body.get("fixed_low") or "").strip() or None
        fixed_mid = str(body.get("fixed_mid") or "").strip() or None
        if cg:
            fixed = fixed or CG_FIXED
        steps = ((str(body.get("line_steps") or "").strip() or LINE_STEPS) if preset == "linedrop" else
                 (str(body.get("line_steps") or "").strip() or CG_STEPS) if cg else
                 (str(body.get("line_steps") or "").strip() or None))   # one laptop / Evaluator: "0:10" or a drop
        if one and ("cake" in arms or not steps) and not O.parse_fixed(fixed):
            return 400, {"error": "give the speed limit (down,up): the plain CAKE setup"
                                  + ("" if steps else " and, with a constant line, every VeriQoS setup") + " uses it"}
        if one and steps and "auto" not in arms and "ml" not in arms and "prio" not in arms:
            return 400, {"error": "a changing line needs at least one VeriQoS setup (it follows the line)"}
        try:
            O.parse_fixed(fixed)
            O.parse_fixed(fixed_low)
            O.parse_fixed(fixed_mid)
            O.parse_steps(steps, phase_s)
        except SystemExit as e:
            return 400, {"error": str(e)}
        network = slug(body.get("network") or "lab")
        a = types.SimpleNamespace(
            network=network, api=self.api_url, device=[f"{r}={ip}" for r, ip in devices.items()],
            prioritise="" if cg else "call", arms=",".join(arms), arms_list=arms, rounds=rounds, phase_s=phase_s,
            settle_s=settle_s, idle_s=0, warmup_s=warmup_s, poll_s=POLL_S, show_arms=False, fixed=fixed,
            fixed_low=fixed_low, fixed_mid=fixed_mid, line_steps=steps, wan_cap=self.wan_cap,
            line=str(body.get("line") or "real")[:120], allow_auto_protect=False, yes=True, out=None,
            same_device=one or cg or ev_one, activities=["call"] + acts if (one or ev_one) else [],
            players=list(devices) if cg else [], player_activities=pacts)
        api = O.Api(self.api_url, timeout=10)
        roles = O.parse_devices(a.device)
        try:
            info, stop, warn = O.preflight(api, roles, ["call"] if "prio" in arms else [], False, arms)
        except OSError as e:
            return 503, {"error": f"the gateway's own API did not answer: {e}"}
        if not stop:                      # line-drop test: limits given, wan_cap.sh works (sets the normal line)
            O.default_mid(a)
            stop += O.check_line_drop(a, arms)
            if not stop and (O.line_drop(arms) or steps):
                try:
                    settings = api.get("/settings")
                    stop += O.check_floor(settings, a, arms, force=bool(steps))
                    if cg:
                        stop += self._cg_plan_check(settings, a, warn)
                except OSError as e:
                    stop.append(f"could not read the gateway's limits (GET /settings): {e}")
        if stop:
            return 400, {"error": "cannot start: " + " · ".join(stop), "warnings": warn}
        record = body.get("record") is True and self.datarec is not None and not getattr(self.datarec, "error", None)
        if cg:                        # each player's device runs a game AND a download: one label would be wrong
            record = False
        if one and record:            # a device-level recording would label the laptop's download as "video call"
            record = False
            warn.append("dataset recording is off for the one-laptop test: the laptop runs a call AND a download, "
                        "so a per-device label would be wrong")
        apps = {r: slug(((body.get("apps") or {}).get(r) or REC_APP[r]), 32) for r in devices}
        names = {r: " ".join(str((body.get("names") or {}).get(r) or "").split())[:40] for r in devices}
        name = f"test-{network}-{time.strftime('%Y%m%d-%H%M%S')}"
        out = os.path.join(self.base, name)
        self._mkdirs(self.base)
        run = {"dir": out, "name": name, "args": a, "arms": arms, "roles": devices, "preset": preset,
               "started": self.clock(), "state": "starting", "warnings": warn, "runner": None, "report": None,
               "stop": threading.Event(), "n_phases": rounds * len(arms), "record": record, "apps": apps, "names": names,
               "rec": [], "rec_live": {}, "activities": acts,
               # Evaluator, one laptop: the call laptop's page starts its download this many s into every phase
               "dl_at_s": max(0, int(body.get("dl_at_s") or 0)) if ev_one else None,
               # cloud game test: players, their activities, live download/page checks, uploaded dumps
               "players": list(devices) if cg else [], "player_acts": pacts, "dl_seen": {}, "page": {},
               "checks": [], "dumps": {}}
        with self.lock:
            self.run, self.writers, self.obs, self.log_lines = run, {}, {}, []
        self.thread = threading.Thread(target=self._work, args=(run, api, info, warn, roles), daemon=True)
        self.thread.start()
        return 200, {"status": "starting", "run": name, "warnings": warn, "recording": record,
                     "minutes": round((warmup_s + rounds * len(arms) * phase_s) / 60)}

    def _work(self, run, api, info, warn, roles):
        a = run["args"]
        final = None
        try:
            runner, _ = O.prepare(a, api, run["arms"], run["dir"], info, warn, a.prioritise.split(","), roles,
                                  log=self._log)
            runner.log = self._log
            runner.stop = run["stop"]
            if run["record"]:
                runner.on_phase = lambda ev, idx, rnd, phase_s: self._record(run, ev, idx, rnd, phase_s)
            elif run["players"]:
                runner.on_phase = lambda ev, idx, rnd, phase_s: self._phase_check(run, ev, idx, rnd)
            with self.lock:
                run["runner"], run["state"] = runner, "running"
            self._own(run["dir"])
            O.execute(runner, a, run["arms"], ask=lambda msg: self._log(msg.split("\n")[0]))
            self._flush_obs(run)
            final = "stopped" if run["stop"].is_set() else "done"
        except Exception as e:                          # noqa: BLE001  the page must show why, not hang
            with self.lock:
                run["state"], run["error"] = "failed", f"{type(e).__name__}: {e}"
            self._log(f"test failed: {e}")
        finally:
            self._close_writers()
            self._record_stop_all(run, "test ended")
            self._write_rec(run, with_arms=True)
            self.build_report(run)
            if final:                                   # "done" only once report.md exists (a reader may open it at once)
                with self.lock:
                    run["state"] = final

    # ---------------------------------------------------------------- cloud game test (two players)
    @staticmethod
    def _cg_plan_check(settings, a, warn):
        """VeriQoS's own speeds must match the emulated line, or its setups are not comparable with plain CAKE:
        it starts at 95% of plan_down_mbit and never goes above 99% of it. -> list of problems that stop the run."""
        stop = []
        plan = settings.get("plan_mbit") or {}
        top = max(m for _, m in O.parse_steps(a.line_steps))
        fx = O.parse_fixed(a.fixed)
        pd, pu = plan.get("down"), plan.get("up")
        if pd is None:
            warn.append("could not read VeriQoS's plan speed (GET /settings): check plan_down_mbit = the line's "
                        f"normal speed ({top:g}) by hand")
        elif not 0.9 * top <= pd <= 1.25 * top:
            stop.append(f"VeriQoS's plan download speed is {pd:g} Mbit/s but the line's normal speed is {top:g}: set "
                        f"plan_down_mbit to {top:g} in the gateway config and restart VeriQoS")
        if pu is not None and fx and pu > 1.25 * fx[1]:
            warn.append(f"VeriQoS's plan upload speed is {pu:g} Mbit/s, above plain CAKE's {fx[1]:g}: VeriQoS's "
                        f"upload may queue in the phone. Set plan_up_mbit to about {fx[1] / 0.95:.1f} next time")
        return stop

    def _player_problems(self, run, now):
        """Cloud game test, live: what is wrong on the players' devices right now (call with self.lock held)."""
        out = []
        for p in run.get("players") or []:
            who = PLAYER_NAME[p]
            seen = (run.get("probe_seen") or {}).get(p)
            if not seen or now - seen["t"] > PAGE_STALE_S:
                out.append(f"{who}'s page is not sending (closed, asleep or another device?)")
                continue
            if "download" in run["player_acts"].get(p, []):
                dl = run["dl_seen"].get(p)
                if not dl or now - dl["t"] > DL_STALE_S:
                    out.append(f"{who}'s download is NOT running"
                               + (f" (last reading {now - dl['t']:.0f} s ago)" if dl else " (no reading yet)"))
            if (run["page"].get(p) or {}).get("hidden"):
                out.append(f"{who}'s test page is hidden: bring that window back (Chrome slows hidden windows)")
        return out

    def _phase_check(self, run, ev, idx, rnd):
        """Runner hook at every scored phase start: are both players' downloads and pages running? Logged on the
        page and saved in phase_checks.jsonl (the report's 'download ran >= 80%' rule decides later)."""
        if ev != "start":
            return
        now = self.clock()
        with self.lock:
            probs = self._player_problems(run, now)
            row = {"t": round(now, 2), "phase": idx, "round": rnd, "problems": probs,
                   "download_mbit": {p: (run["dl_seen"].get(p) or {}).get("mbit") for p in run["players"]}}
            run["checks"].append(row)
        try:
            with open(os.path.join(run["dir"], "phase_checks.jsonl"), "a") as f:
                f.write(json.dumps(row) + "\n")
        except OSError:
            pass
        self._log(f"phase {idx} start check: " + ("; ".join(probs) if probs else "every player's download running"))

    def join(self, ip, body):
        """Cloud game page: this device is Player 1..4 (body {"role": p1..p4|"leave", "activities": [...]})."""
        if not ip:
            return 400, {"error": "this device is not on VeriQoS-Lab (the gateway sees no home address)"}
        role = body.get("role")
        if role not in PLAYERS + ("leave",):
            return 400, {"error": "role must be p1, p2, p3, p4 or leave"}
        acts = [x for x in CG_ACTS if x in (body.get("activities") or [])]
        with self.lock:
            for p in [p for p, v in self.lobby.items() if v["ip"] == ip and p != role]:
                del self.lobby[p]
            if role != "leave":
                self.lobby[role] = {"ip": ip, "acts": acts, "t": self.clock()}
        return 200, {"status": "left" if role == "leave" else "joined", "role": role}

    # ---------------------------------------------------------------- dataset recording
    def _record(self, run, ev, idx, rnd, phase_s):
        """Runner hook: start one dataset session per role device when a scored phase starts, stop them at its end.
        The recorder never learns the arm; the arm is added to dataset_sessions.csv only when the run is over."""
        if ev == "end":
            return self._record_stop_all(run, f"A/B test {run['name']} phase {idx}")
        names = (self.aliases() if self.aliases else {}) or {}
        for role, ip in run["roles"].items():
            body = {"use_case": REC_USE_CASE[role], "device": ip, "app": run["apps"][role], "condition": "busy",
                    "minutes": round(phase_s / 60 + 0.25, 2), "skip_gap": True,
                    "alias": run["names"].get(role) or names.get(ip) or ""}   # the same names as the Dataset page
            code, rep = self.datarec.start(body)
            row = {"run": run["name"], "phase": idx, "round": rnd, "role": role, "device": ip,
                   "use_case": body["use_case"], "app": body["app"], "start": round(self.clock(), 3), "arm": ""}
            if code == 200:
                ses = rep["session"]
                row.update(recording=ses["recording"], status="recorded")
                run["rec_live"][role] = ses["id"]
            else:
                row.update(recording="", status=f"not recorded: {rep.get('error')}")
                self._log(f"dataset recording, phase {idx} {role}: {rep.get('error')}")
            run["rec"].append(row)
        self._write_rec(run)

    def _record_stop_all(self, run, note):
        if not self.datarec:
            return
        for role, sid in list(run.get("rec_live", {}).items()):
            self.datarec.stop({"id": sid, "note": note})
            run["rec_live"].pop(role, None)

    def _write_rec(self, run, with_arms=False):
        """dataset_sessions.csv in the run folder: the 'recording' column is what ml/own_cv.py --lockbox-list reads,
        so these sessions can be scored once as fresh, held-out data before they ever join training."""
        if not run.get("rec") or not os.path.isdir(run["dir"]):
            return
        if with_arms:
            r = run.get("runner")
            arm = {p["phase"]: p["arm"] for p in (r.phases if r else [])}
            for row in run["rec"]:
                row["arm"] = arm.get(row["phase"], "")
        path = os.path.join(run["dir"], "dataset_sessions.csv")
        with open(path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=REC_COLS)
            w.writeheader()
            w.writerows(run["rec"])
        self._own(path)

    def stop(self, body=None):
        with self.lock:
            run = self.run
            if not run or run["state"] not in ("starting", "running"):
                return 409, {"error": "no test is running"}
            run["stop"].set()
        self._log("stop pressed: finishing the current phase's files and cleaning up")
        return 200, {"status": "stopping"}

    # ---------------------------------------------------------------- client reports
    def _run_for_writes(self):
        """The run that may still receive client files: the running one, or the last one (late dumps/ratings)."""
        with self.lock:
            return self.run

    def probe(self, ip, body):
        """body: {"role", "rows": [[t, kind, target, value, lost, extra], ...], "sent_t": device clock}."""
        run = self._run_for_writes()
        if not run or run["state"] not in ("starting", "running"):
            return 409, {"error": "no test is running"}
        role = body.get("role")
        if role not in ROLES:
            return 400, {"error": f"role must be one of {', '.join(ROLES)}"}
        rows = body.get("rows") or []
        if not isinstance(rows, list) or len(rows) > MAX_PROBE_ROWS:
            return 400, {"error": f"at most {MAX_PROBE_ROWS} rows per report"}
        now = self.clock()
        clean = []
        for x in rows:
            try:
                t, kind, target, value, lost = float(x[0]), str(x[1]), str(x[2])[:40], x[3], int(bool(x[4]))
            except (TypeError, ValueError, IndexError):
                continue
            if kind not in PROBE_KINDS:
                continue
            value = None if (value is None or lost) else round(float(value), 3)
            clean.append([round(t, 3), kind, target, "" if value is None else value, lost, ""])
        try:
            sent = float(body.get("sent_t"))
            clean.append([round(sent, 3), "clock", "gateway", round((now - sent) * 1000, 1), 0, ""])
        except (TypeError, ValueError):
            pass
        with self.lock:
            w = self.writers.get(role)
            if w is None:
                path = os.path.join(run["dir"], f"probe-{role}-web.csv")
                os.makedirs(run["dir"], exist_ok=True)
                f = open(path, "a", newline="")
                if f.tell() == 0:
                    f.write("# " + json.dumps({"role": role, "source": "browser (dashboard /test)", "ip": ip}) + "\n")
                    csv.writer(f).writerow(["t", "kind", "target", "value", "lost", "extra"])
                w = self.writers[role] = f
                self._own(path)
            csv.writer(w).writerows(clean)
            w.flush()
            run.setdefault("probe_seen", {})[role] = {"t": now, "ip": ip, "rows": len(clean)}
            if role in (run.get("players") or []):        # cloud game test: live download and page checks
                pg = run["page"].setdefault(role, {"hidden": False, "since": None, "hidden_s": 0.0})
                for x in clean:
                    if x[1] == "dl" and x[3] != "" and x[3] >= 0.2:
                        run["dl_seen"][role] = {"t": now, "mbit": x[3]}
                    elif x[1] == "hidden" and x[3] != "":
                        if x[3] >= 0.5 and not pg["hidden"]:
                            pg["hidden"], pg["since"] = True, now
                        elif x[3] < 0.5 and pg["hidden"]:
                            pg["hidden_s"] += now - (pg["since"] or now)
                            pg["hidden"], pg["since"] = False, None
        return 200, {"status": "saved", "rows": len(clean)}

    def _close_writers(self):
        with self.lock:
            for f in self.writers.values():
                try:
                    f.close()
                except OSError:
                    pass
            self.writers = {}

    def rate(self, body):
        """body: {"phase": n, <field>: value}. Ratings are blind: the page shows phase numbers only."""
        run = self._run_for_writes()
        if not run:
            return 409, {"error": "no test yet"}
        try:
            ph = int(body.get("phase"))
        except (TypeError, ValueError):
            return 400, {"error": "phase must be a number"}
        if not 1 <= ph <= run["n_phases"]:
            return 400, {"error": f"phase must be 1-{run['n_phases']}"}
        got = {}
        for k, kind in RATE_FIELDS.items():
            if k not in body:
                continue
            v = str(body[k]).strip()[:200]
            if kind == "1-5" and v not in ("", "1", "2", "3", "4", "5"):
                return 400, {"error": f"{k} must be 1-5"}
            if kind == "yn" and v not in ("", "yes", "no"):
                return 400, {"error": f"{k} must be yes or no"}
            got[k] = v
        with self.lock:
            cur = self.obs.setdefault(ph, {})
            if body.get("append") and got.get("notes") and cur.get("notes"):   # cloud game page: both players' notes
                got["notes"] = (cur["notes"] + " | " + got["notes"])[-1000:]
            cur.update(got)
        self._flush_obs(run)
        if run["state"] in ("done", "stopped"):
            self.build_report(run)
        return 200, {"status": "saved", "phase": ph, "rating": self.obs.get(ph)}

    def _flush_obs(self, run):
        path = os.path.join(run["dir"], "observations.csv")
        if not os.path.isdir(run["dir"]):
            return
        old = {}
        if os.path.exists(path):
            with open(path, newline="") as f:
                for row in csv.DictReader(f):
                    try:
                        old[int(row["phase"])] = row
                    except (KeyError, ValueError):
                        pass
        with self.lock:
            obs = {k: dict(v) for k, v in self.obs.items()}
        with open(path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=O.OBS_COLS)
            w.writeheader()
            for ph in range(1, run["n_phases"] + 1):
                row = {k: "" for k in O.OBS_COLS}
                row.update({k: v for k, v in (old.get(ph) or {}).items() if k in O.OBS_COLS})
                row.update(obs.get(ph, {}))
                row["phase"] = ph
                w.writerow(row)
        self._own(path)

    def _past_run(self, name):
        """A finished cloud game run on disk, for a late dump from the Results list: a stand-in run dict."""
        if not name or "/" in name or name.startswith(".") or not name.startswith("test-"):
            return None
        d = os.path.join(self.base, name)
        try:
            with open(os.path.join(d, "setup.json")) as f:
                players = json.load(f).get("players") or []
        except (OSError, ValueError, AttributeError):
            return None
        if not players and not name.startswith("test-eval-"):     # Evaluator REAL runs: the call/game laptop's dump
            return None
        return {"dir": d, "name": name, "state": "done", "players": list(players), "dumps": {}, "past": True}

    def upload(self, role, data, tag=None, run_name=None):
        """The call's chrome://webrtc-internals dump (raw bytes). Cloud game test: each player's dump of each round,
        kept side by side as webrtc-<player>-<tag>.txt (a dump holds only the last ~16 minutes). run_name: a
        finished cloud game run from the Results list (its report and comparison are rebuilt)."""
        run = self._run_for_writes()
        if run_name and not (run and run["name"] == run_name):
            run = self._past_run(run_name)
            if not run:
                return 404, {"error": "no such test run"}
        if not run:
            return 409, {"error": "no test yet"}
        if run_name and run.get("state") in ("starting", "running"):
            return 409, {"error": "this test is still running: upload its game stats when it ends"}
        if role not in ROLES:
            return 400, {"error": f"role must be one of {', '.join(ROLES)}"}
        if not data or len(data) > MAX_UPLOAD:
            return 400, {"error": f"empty file, or larger than {MAX_UPLOAD // 2 ** 20} MB"}
        if data[:2] == b"\x1f\x8b":                 # newer Chrome's "Compress result" (gzip): store it unpacked
            try:
                d = zlib.decompressobj(16 + zlib.MAX_WBITS)
                data = d.decompress(data, MAX_UNPACKED)
                if d.unconsumed_tail:
                    return 400, {"error": f"the unpacked dump is larger than {MAX_UNPACKED // 2 ** 20} MB"}
            except zlib.error:
                return 400, {"error": "the compressed dump is damaged: download it again"}
        try:
            doc = json.loads(data.decode("utf-8", "replace"))
        except ValueError:
            return 400, {"error": "not a webrtc-internals dump (expected the JSON file from 'Create dump')"}
        if run.get("players") and isinstance(doc, dict) and not any(
                (pc or {}).get("stats") for pc in (doc.get("PeerConnections") or {}).values()):
            return 400, {"error": "this dump holds no game connection (empty stats): save it again from the "
                                  "chrome://webrtc-internals window while the game's tab is still open"}
        del doc
        name = f"webrtc-{role}.txt"
        if run.get("players"):
            if role not in run["players"]:
                return 400, {"error": "this test's players are " + ", ".join(PLAYER_NAME.get(p, p) for p in run["players"])}
            tag = slug(tag or time.strftime("%H%M%S"), 16)
            name = f"webrtc-{role}-{tag}.txt"
            if os.path.exists(os.path.join(run["dir"], name)):     # the same round twice: keep both
                name = f"webrtc-{role}-{tag}-{time.strftime('%H%M%S')}.txt"
        path = os.path.join(run["dir"], name)
        os.makedirs(run["dir"], exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        self._own(path)
        if run.get("players") and not run.get("past"):
            with self.lock:
                run["dumps"].setdefault(role, []).append({"tag": tag, "file": name, "kb": len(data) // 1024,
                                                          "t": round(self.clock(), 1)})
        self._log(f"WebRTC dump saved for {PLAYER_NAME.get(role, role)} as {name} ({len(data) // 1024} KB)")
        if run["state"] in ("done", "stopped"):
            self.build_report(run)
            with self._cmp_lock:
                self._cmp_cache.pop(run["name"], None)
        return 200, {"status": "saved", "bytes": len(data), "file": name,
                     "report": (run.get("report") or {}).get("lines") or []}

    # ---------------------------------------------------------------- results
    def build_report(self, run):
        try:
            if not os.path.exists(os.path.join(run["dir"], "phases.json")):
                return
            text, verdicts, out, _ = R.write_report([run["dir"]])
            self._own(out)
            self._own(os.path.splitext(out)[0] + "_phases.csv")
            keep = ("**Primary", "**Guardrail", "Secondary", "Call in the priority lane", "Game in the priority lane", "Guardrail, false alarms",
                    "- WARNING", "Priority held", "- Left out")
            lines = [ln.strip().replace("**", "") for ln in text.splitlines() if ln.strip().startswith(keep)
                     and ("in 0 of 0 " not in ln or ln.strip().startswith("**Primary"))]
            lines.sort(key=lambda ln: 0 if ln.startswith(("Primary", "Guardrail")) else 1)   # the verdict first
            with self.lock:
                run["report"] = {"t": self.clock(), "lines": lines[:14]}
        except Exception as e:                           # noqa: BLE001
            with self.lock:
                run["report"] = {"t": self.clock(), "error": f"report failed: {type(e).__name__}: {e}"}

    def runs(self):
        out = []
        try:
            names = sorted((n for n in os.listdir(self.base) if n.startswith(("test-", "intent-ab-"))),
                           key=lambda n: (n[-15:], n), reverse=True)      # newest first: names end in YYYYMMDD-HHMMSS
        except OSError:
            names = []
        for n in names[:20]:
            d = os.path.join(self.base, n)
            rep = os.path.join(d, "report.md")
            head = None
            if os.path.exists(rep):
                with open(rep) as f:
                    for ln in f:
                        if ln.startswith("**Primary"):
                            head = ln.strip().replace("**", "")
                            break
            row = {"name": n, "report": os.path.exists(rep), "primary": head}
            try:                           # the cloud game page lists its own runs with name, players and start time
                with open(os.path.join(d, "setup.json")) as f:
                    su = json.load(f)
                row.update(network=su.get("network"), started=su.get("started_local"),
                           players=su.get("players") or [], arms=su.get("arms") or [])
            except (OSError, ValueError, AttributeError):
                pass
            out.append(row)
        return out

    def zip_bytes(self, name):
        if not name or "/" in name or name.startswith(".") or not name.startswith(("test-", "intent-ab-")):
            return None
        d = os.path.join(self.base, name)
        if not os.path.isdir(d):
            return None
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for root, _, files in os.walk(d):
                for fn in sorted(files):
                    p = os.path.join(root, fn)
                    if os.path.islink(p):
                        continue
                    z.write(p, os.path.join(name, os.path.relpath(p, d)))
        return buf.getvalue()

    def report_text(self, name):
        if not name or "/" in name or not name.startswith(("test-", "intent-ab-")):
            return None
        p = os.path.join(self.base, name, "report.md")
        try:
            with open(p) as f:
                return f.read()
        except OSError:
            return None

    def compare(self, name):
        """One finished run's per-phase numbers (report_phases.csv) for the dashboard's Comparison graphs: baseline
        (off) against VeriQoS's arms, round by round. A run still going is refused: its arms stay hidden until it
        ends (blind ratings)."""
        if not name or "/" in name or name.startswith(".") or not name.startswith(("test-", "intent-ab-")):
            return 404, {"error": "no such run"}
        with self.lock:
            run = self.run
            if run and run["name"] == name and run["state"] not in ("done", "stopped", "failed"):
                return 409, {"error": "the arms stay hidden while this test runs (blind ratings); "
                                      "the comparison appears when it ends"}
        d = os.path.join(self.base, name)
        try:
            with open(os.path.join(d, "report_phases.csv"), newline="") as f:
                raw = list(csv.DictReader(f))
        except OSError:
            return 404, {"error": "no comparison for this run yet: its report has not been built"}

        def num(v):
            try:
                x = float(v)
            except (TypeError, ValueError):
                return None
            return x if x == x and abs(x) != float("inf") else None
        rows = []
        for r in raw:
            row = {"arm": r.get("arm"), "phase": num(r.get("phase")), "round": num(r.get("round"))}
            row.update({k: num(v) for k, v in r.items() if "." in k and not k.endswith("_n")})
            rows.append(row)
        setup, notes, lines = {}, None, []
        try:
            with open(os.path.join(d, "setup.json")) as f:
                s = json.load(f)
            a = s.get("args") or {}
            setup = {"network": s.get("network"), "line": s.get("line"), "shaper": s.get("shaper"),
                     "fixed": a.get("fixed"), "rounds": a.get("rounds"), "phase_s": a.get("phase_s"),
                     "settle_s": a.get("settle_s")}
        except (OSError, ValueError, AttributeError):
            pass
        try:
            with open(os.path.join(d, "RUN_NOTES.txt")) as f:
                notes = f.read(4000)
        except OSError:
            pass
        try:
            with open(os.path.join(d, "report.md")) as f:
                lines = [ln.strip().replace("**", "") for ln in f
                         if ln.strip().startswith(("**Primary", "**Guardrail"))][:4]
        except OSError:
            pass
        arms = [a for a in ("off", "cake", "auto", "rules", "ml", "prio") if any(r["arm"] == a for r in rows)]
        out = {"name": name, "arms": arms, "rows": rows, "setup": setup, "notes": notes, "report": lines}
        try:
            with open(os.path.join(d, "setup.json")) as f:
                s = json.load(f)
        except (OSError, ValueError):
            s = {}
        names = s.get("arm_names") if isinstance(s.get("arm_names"), dict) else {}
        out["arm_names"] = {a: names[a] for a in arms if isinstance(names.get(a), str)}
        if s.get("players"):          # cloud game test: lag and download through a phase, per setup, for the charts
            out["players"] = s["players"]
            out["started"] = s.get("started_local")
            out["fixed"] = (s.get("args") or {}).get("fixed")
            out["dumps"] = sorted(n for n in os.listdir(d) if n.startswith("webrtc-"))
            try:
                out.update(self._cg_series(d))
            except Exception as e:     # noqa: BLE001  (the table still shows without the charts)
                out["series_error"] = f"{type(e).__name__}: {e}"
        return 200, out

    def _cg_series(self, d, bin_s=5.0):
        """Cloud game run: per setup, the median game delay (each player's WebRTC round trip) and the players'
        total download (gateway) in 5-s steps through a phase, over every phase of that setup. Cached until a
        file in the run folder changes (a late dump)."""
        key = os.path.basename(d)
        stamp = max((os.path.getmtime(os.path.join(d, n)) for n in os.listdir(d)), default=0.0)
        with self._cmp_lock:
            hit = self._cmp_cache.get(key)
            if hit and hit[0] == stamp:
                return hit[1]
        run = R.load_run(d)
        players = run["setup"].get("players") or []
        rtt, dl, steps, length = {}, {}, None, 0.0
        for ph in run["phases"] or []:
            t0, t1, arm = ph.get("t_switch"), ph.get("t_end"), ph.get("arm")
            if t0 is None or t1 is None:
                continue
            length = max(length, t1 - t0)
            if steps is None and ph.get("line_steps"):
                steps = [[x.get("at_s"), x.get("mbit")] for x in ph["line_steps"] if isinstance(x, dict)]
            for p in players:
                g = run["webrtc"].get(p)
                for t, v in (R.webrtc_rtt_series(g, t0, t1) if g else []):
                    rtt.setdefault(arm, {}).setdefault(int((t - t0) // bin_s), []).append(v)
            for smp in run["samples"]:
                if smp.get("phase") != ph.get("phase") or not t0 <= smp.get("t", 0) < t1:
                    continue
                tot = [((smp.get("roles") or {}).get(p) or {}).get("down_mbit") for p in players]
                tot = [x for x in tot if isinstance(x, (int, float))]
                if tot:
                    dl.setdefault(arm, {}).setdefault(int((smp["t"] - t0) // bin_s), []).append(sum(tot))

        def line(acc):
            return {arm: [[round(b * bin_s + bin_s / 2, 1), round(statistics.median(v), 1)]
                          for b, v in sorted(bins.items()) if v] for arm, bins in acc.items()}
        settle = (run["setup"].get("args") or {}).get("settle_s")
        res = {"rtt_series": line(rtt), "dl_series": line(dl), "line_steps": steps or [],
               "phase_s": round(length), "settle_s": settle}
        with self._cmp_lock:
            self._cmp_cache[key] = (stamp, res)
        return res

    def history(self):
        """The Test page's "Tests so far" table: every run analysed so far (veriqos/test_history.json, kept by hand)."""
        try:
            with open(HISTORY) as f:
                return 200, json.load(f)
        except (OSError, ValueError) as e:
            return 404, {"error": f"no test history: {e}"}

    # ---------------------------------------------------------------- state for the page
    def state(self, you=None):
        now = self.clock()
        with self.lock:
            run = self.run
            log = list(self.log_lines[-12:])
            out = {"available": self.error is None, "error": self.error, "now": now, "you": you,
                   "can_record": self.datarec is not None and not getattr(self.datarec, "error", None),
                   "rec_apps": REC_APP,
                   "presets": PRESETS, "roles": list(ROLES), "rate_fields": RATE_FIELDS, "log": log}
            if run:
                r = run["runner"]
                cur = dict(r.current) if (r and r.current) else None
                a = run["args"]
                st = {"name": run["name"], "state": run["state"], "preset": run["preset"], "roles": run["roles"],
                      "n_phases": run["n_phases"], "rounds": a.rounds, "phase_s": a.phase_s, "settle_s": a.settle_s,
                      "warmup_s": a.warmup_s, "fixed": a.fixed, "line": a.line, "network": a.network,
                      "started": run["started"], "warnings": run["warnings"], "error": run.get("error"),
                      "report": run["report"], "phases_done": len(r.phases) if r else 0,
                      "your_role": next((k for k, v in run["roles"].items() if v == you), None),
                      "probe_seen": {k: {"age_s": round(now - v["t"], 1), "rows": v["rows"]}
                                     for k, v in (run.get("probe_seen") or {}).items()},
                      "rated": sorted(self.obs), "record": run.get("record", False),
                      "recorded": sum(1 for x in run.get("rec", []) if x.get("recording")),
                      "activities": run.get("activities") or [], "dl_at_s": run.get("dl_at_s")}
                if run.get("players"):            # cloud game test: each player's live state (never the arm)
                    pl = {}
                    for p in run["players"]:
                        seen, dl = (run.get("probe_seen") or {}).get(p), run["dl_seen"].get(p)
                        pg = run["page"].get(p) or {}
                        hid = pg.get("hidden_s", 0.0) + ((now - pg["since"]) if pg.get("hidden") and pg.get("since") else 0)
                        pl[p] = {"ip": run["roles"].get(p), "acts": run["player_acts"].get(p, []),
                                 "page_age_s": round(now - seen["t"], 1) if seen else None,
                                 "dl_mbit": dl["mbit"] if dl and now - dl["t"] <= DL_STALE_S else 0.0,
                                 "dl_age_s": round(now - dl["t"], 1) if dl else None,
                                 "hidden": bool(pg.get("hidden")), "hidden_s": round(hid),
                                 "dumps": [d["tag"] for d in run["dumps"].get(p, [])]}
                    st["players"] = pl
                    st["n_arms"] = len(run["arms"])
                    st["line_mbit"] = r.line_now if r else None
                    st["line_top"] = max((m for _, m in O.parse_steps(a.line_steps)), default=None)
                    st["problems"] = self._player_problems(run, now) if run["state"] == "running" else []
                    st["checks"] = run["checks"][-3:]
                lf = ((r.last_row or {}).get("laptop_flows") if r else None)
                if lf and run["state"] == "running":     # one-laptop test: show it live, never the arm
                    st["laptop"] = {"quic_mbit": round(lf["quic_kbps"] / 1000, 2)}   # not the UDP/TCP split: blind
                if cur:
                    el = now - cur["t_switch"]
                    st["phase"] = {"phase": cur["phase"], "round": cur["round"],
                                   "left_s": max(0, round(cur["phase_s"] - el)), "elapsed_s": round(el),
                                   "phase_s": cur["phase_s"], "scored": el >= cur["settle_s"]}
                    if run["state"] in ("done", "stopped", "failed"):
                        st.pop("phase")
                out["run"] = st
            out["lobby"] = {p: {"ip": v["ip"], "acts": v["acts"], "age_s": round(now - v["t"], 1)}
                            for p, v in self.lobby.items() if now - v["t"] <= LOBBY_S}
        out["runs"] = self.runs()
        return out
