#!/usr/bin/env python3
"""The Evaluator page (/evaluate): the case brief's three illustrative scenarios as named tests that anyone can start
from a browser, watch round by round, and read back afterwards. Guide: docs/EVALUATOR.md.

Every test compares the NORMAL ROUTER (no queue control) with VERIQOS, side by side, in rounds. A round runs every
chosen setup once; the page fills one column per setup as soon as that setup's part of the round is measured.

  LAB   emulated line + scripted traffic (run_experiment.py: network namespaces, netem, iperf3). Runs on any Ubuntu
        machine or VM, so an evaluator can reproduce it. Every LAB number is labelled EMULATED.
  REAL  our gateway with real devices on its Wi-Fi and the real internet, driven through the Test page's runner
        (veriqos/abtest.py + tools/intent_ab.py). Where the line is capped with tools/wan_cap.sh, the cap is
        labelled emulated.

Two ways to serve it:
  * inside the gateway's dashboard (controller.py mounts /evaluate and /eval/*): LAB and REAL tests;
  * on its own, for an evaluator's machine (LAB only):  sudo ./evaluate.sh   (= sudo python3 veriqos/evaluator.py serve)

Numbers: every LAB number comes from the per-packet files of run_experiment.py, through make_report.py's functions
(computed in a child process: `python3 veriqos/evaluator.py lab-metrics TEST RUN_DIR`). Every REAL number comes
from tools/intent_ab_report.py's per-phase metrics. Nothing on this page is estimated or filled in.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import threading
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TOOLS = os.path.join(ROOT, "tools")
RUNEXP = os.path.join(ROOT, "run_experiment.py")
MAKE_REPORT = os.path.join(ROOT, "make_report.py")
LAB_SH = os.path.join(ROOT, "lab.sh")
PAGE = os.path.join(HERE, "evaluate.html")
LAB_OVERHEAD_S = 20          # per lab run: build the namespaces, start the controller, settle, tear down
POLL_S = 1.0
_ID = re.compile(r"^(eval-lab|test)-[a-z0-9-]{1,80}$")
FILES = ("summary.md", "summary.csv", "timeline.png", "household.png", "report.md", "versions.txt",
         "run_experiment.log", "setup.json")


# ------------------------------------------------------------------------------------------------ the tests
def M(key, label, unit, better, dec=0, note=""):
    return {"key": key, "label": label, "unit": unit, "better": better, "dec": dec, "note": note}


LAB_SETUPS = {"fifo": "Normal router (no queue control)", "cake_static": "Plain CAKE, fixed at 95 Mbit/s",
              "cake_low": "Plain CAKE, fixed safe-low 18 Mbit/s", "veriqos": "VeriQoS"}
REAL_SETUPS = {"off": "Normal router (no QoS)", "cake": "Plain CAKE, fixed limit", "auto": "VeriQoS",
               "prio": "VeriQoS + Prioritise my call"}
SETUP_ORDER = {"lab": ["fifo", "cake_static", "cake_low", "veriqos"], "real": ["off", "cake", "auto", "prio"]}
BASE = {"lab": "fifo", "real": "off"}       # left column
OURS = {"lab": "veriqos", "real": "auto"}   # right column (the pass rule compares these two)
EMULATION = "EMULATED: the ISP line is Linux netem (10 ms each way, 1000-packet modem buffer); traffic is scripted."

Q_LINE = M("q_line", "Queue in the line's buffer (modem / ISP side), p95", "ms", "lower", 0,
           "backlog of the emulated line's buffer x 8 / its speed")
Q_CAKE = M("q_cake", "Queue in the router (CAKE), p95", "ms", "lower", 1,
           "CAKE's own average delay, worst class; none when the router has no queue control")

TESTS = [
    {"id": "t1", "n": 1, "title": "Download starts during a video call",
     "brief": "A large ISO download starts during a video conference; the controller limits the bulk queue and "
              "protects call latency.",
     "lab": {
         "scenario": "call_dl", "duration_s": 60, "setups": ["fifo", "veriqos"], "optional": ["cake_static"],
         "rounds": 3, "line": "Steady 100 / 20 Mbit/s line (emulated)",
         "story": ["0 s: video call running (voice packets every 20 ms + 2.5 Mbit/s video)",
                   "10 s: a big download starts on another PC (8 TCP streams, like an ISO image)",
                   "60 s: end"],
         "events": [[10, "download starts"]],
         "metrics": [M("call_p95", "Call delay added by the download, p95", "ms", "lower", 0,
                       "call round trip minus the line's normal round trip, from 15 s"),
                     M("call_med", "Call delay added, median", "ms", "lower", 0),
                     M("call_jitter", "Call jitter (change between packets)", "ms", "lower", 1),
                     M("call_loss", "Call packets lost", "%", "lower", 1),
                     M("video_p95", "Video-call packets, delay p95", "ms", "lower", 0),
                     M("dl_mbit", "Download speed", "Mbit/s", "higher", 1), Q_LINE, Q_CAKE],
         "primary": ["call_p95"], "guard": {"key": "dl_mbit", "ratio": 0.8},
         "rule": "PASS if VeriQoS's call delay p95 is lower than the normal router's in every round, while its "
                 "download keeps at least 80% of the normal router's speed (bulk is limited, not starved).",
         "record": ["Nothing to set up: the page builds a pretend home network (call laptop, download PC, router, "
                    "ISP line, internet server) inside this machine, runs it, and removes it again.",
                    "Each round runs the normal router first, then VeriQoS, each from a freshly built network.",
                    "Measured: every call packet's round trip (UDP, 50 a second), the download's speed (bytes on "
                    "the home side), and the queue in the line's buffer and in the router, once a second."]},
     "real": {
         "preset": "ev_call", "setups": ["off", "auto"], "optional": ["prio"], "rounds": 3, "phase_s": 120,
         "settle_s": 30, "cap": 10, "allow_real_line": True,
         "roles": [{"role": "call", "label": "Call laptop", "need": True,
                    "do": "Join a Meet or Teams call with someone who is NOT on this Wi-Fi, keep the camera on. "
                          "Open /test on this laptop and tap Call. Open chrome://webrtc-internals in another tab "
                          "before joining."},
                   {"role": "bulk", "label": "Download device", "need": True,
                    "do": "Open /test, tap Download, then Start download. Keep the tab open."}],
         "metrics": [M("call_p95", "Call laptop: delay to the internet, p95", "ms", "lower", 0,
                       "browser probe: small HTTPS requests twice a second"),
                     M("call_med", "Call laptop: delay to the internet, median", "ms", "lower", 0),
                     M("call_jitter", "Call laptop: jitter", "ms", "lower", 1),
                     M("call_loss", "Call laptop: requests failed", "%", "lower", 1),
                     M("dl_mbit", "Download device speed (gateway-seen)", "Mbit/s", "higher", 1), Q_LINE, Q_CAKE,
                     M("webrtc_rtt", "Call's own round trip (WebRTC)", "ms", "lower", 0, "after the dump upload"),
                     M("webrtc_kbps", "Call video received (WebRTC)", "kbit/s", "higher", 0, "after the dump upload"),
                     M("webrtc_freeze", "Call video frozen (WebRTC)", "s", "lower", 1, "after the dump upload")],
         "primary": ["call_p95"], "guard": {"key": "dl_mbit", "ratio": 0.75},
         "rule": "PASS if VeriQoS's call-laptop delay p95 is lower than the normal router's in at least n-1 of n "
                 "rounds (n >= 2; a real line is noisy), while the download keeps at least 75% of the normal "
                 "router's speed in those rounds.",
         "record": ["Turn the emulated cap on first (gateway terminal): sudo tools/wan_cap.sh on 10. "
                    "Or pick 'Real line, no cap' below (noisier: the queue may sit in the phone, not the router).",
                    "Start the call and the download BEFORE pressing Start; keep both running until the test ends.",
                    "Each phase runs one setup for 2 minutes; the first 30 s after a switch are not scored.",
                    "When the test ends, before hanging up: on the call laptop, chrome://webrtc-internals -> "
                    "Create dump -> Download, then upload it on /test (Results). The call's own numbers then appear "
                    "in the rounds below."]}},

    {"id": "t2", "n": 2, "title": "Internet speed drops mid-call",
     "brief": "WAN bandwidth drops from 100 Mbps to 20 Mbps; the controller recalculates shaping rather than "
              "continuing to build a large queue.",
     "lab": {
         "scenario": "drop", "duration_s": 80, "setups": ["fifo", "veriqos"], "optional": ["cake_static", "cake_low"],
         "rounds": 3, "line": "100 Mbit/s, drops to 20 at 30 s, back to 100 at 60 s (emulated)",
         "story": ["0 s: work call running (voice packets every 20 ms)",
                   "10 s: a big download starts (8 TCP streams)",
                   "30 s: the line drops from 100 to 20 Mbit/s", "60 s: back to 100 Mbit/s", "80 s: end"],
         "events": [[10, "download starts"], [30, "line 100 -> 20"], [60, "line back to 100"]],
         "metrics": [M("call_p95_drop", "Call delay added after the drop, p95", "ms", "lower", 0),
                     M("call_p95_full", "Call delay added before the drop, p95", "ms", "lower", 0),
                     M("recover_s", "Call back to normal after the drop", "s", "lower", 1,
                       "typical delay < 15 ms above normal for 3 s; '-' = never in this run"),
                     M("call_late_drop", "Call packets > 15 ms late after the drop", "%", "lower", 1),
                     M("call_jitter", "Call jitter after the drop", "ms", "lower", 1),
                     M("call_loss", "Call packets lost", "%", "lower", 1),
                     M("dl_full", "Download, before the drop", "Mbit/s", "higher", 1),
                     M("dl_drop", "Download, during the drop", "Mbit/s", "higher", 1),
                     M("dl_after", "Download, after the line returns", "Mbit/s", "higher", 1), Q_LINE, Q_CAKE],
         "primary": ["call_p95_drop"], "guard": {"key": "dl_after", "ratio": 0.8},
         "rule": "PASS if VeriQoS's call delay p95 after the drop is lower than the normal router's in every round, "
                 "while its download after the line returns keeps at least 80% of the normal router's speed.",
         "record": ["Nothing to set up: the page builds the pretend home network, runs the story, removes it.",
                    "The line's speed changes at fixed seconds (netem), the same in every round and setup.",
                    "Queue numbers cover the slow part (30-60 s): that is where a normal router's buffer fills."]},
     "real": {
         "preset": "ev_drop", "setups": ["off", "auto"], "optional": ["prio", "cake"], "rounds": 3, "phase_s": 210,
         "settle_s": 30, "steps": "0:50,90:10,150:50", "allow_real_line": False, "fixed": "42.5,5",
         # 13 Dec (Abhi): the call laptop also runs the download. Its /test page starts the download by itself
         # dl_at_s into every phase and stops it at the phase's end, so each phase shows call alone -> download
         # -> line drop -> line back, and what VeriQoS changed in each part.
         "dl_at_s": 30,
         "events": [[30, "download starts"], [90, "line 50 -> 10"], [150, "line back to 50"]],
         "roles": [{"role": "call", "label": "Call laptop", "need": True,
                    "do": "Join a Meet or Teams call with someone who is NOT on this Wi-Fi. Open /test, tap Call. "
                          "Open chrome://webrtc-internals before joining. Turn QUIC off "
                          "(chrome://flags/#enable-quic = Disabled) if you add Prioritise my call."},
                   {"role": "bulk", "label": "Download device", "need": False, "same_as": "call",
                    "do": "Default: the call laptop itself (its /test page starts and stops the download). Or pick "
                          "another device: open /test there, tap Download, then Start download."}],
         "metrics": [M("call_p95_slow", "Call laptop: delay p95 while the line is slow", "ms", "lower", 0),
                     M("call_p95_before", "Call laptop: delay p95 before the drop (download running)", "ms", "lower", 0),
                     M("call_med_slow", "Call laptop: delay median while slow", "ms", "lower", 0),
                     M("call_loss_slow", "Call laptop: requests failed while slow", "%", "lower", 1),
                     M("dl_slow", "Download while slow (gateway-seen)", "Mbit/s", "higher", 2),
                     M("dl_after", "Download after the line returns", "Mbit/s", "higher", 1),
                     dict(Q_LINE, key="q_line", label="Queue in the emulated line's buffer while slow, p95"), Q_CAKE,
                     M("webrtc_rtt", "Call's own round trip while slow (WebRTC)", "ms", "lower", 0,
                       "after the dump upload"),
                     M("webrtc_freeze", "Call video frozen, whole phase (WebRTC)", "s", "lower", 1,
                       "after the dump upload")],
         "primary": ["call_p95_slow"], "guard": {"key": "dl_after", "ratio": 0.75},
         "rule": "PASS if VeriQoS's call-laptop delay p95 while the line is slow is lower than the normal router's "
                 "in at least n-1 of n rounds (n >= 2), while the download after the line returns keeps at least "
                 "75% of the normal router's speed.",
         "record": ["Turn the emulated line on first (gateway terminal): sudo tools/wan_cap.sh on 50. The brief's "
                    "100 -> 20 is run as 50 -> 10 -> 50 Mbit/s: the same 5x drop, well inside what the phone line carries.",
                    "Every phase (3.5 min): call alone; 30 s: the download starts on the call laptop; 90 s: the line "
                    "drops to 10 Mbit/s; 150 s: back to 50; the download stops at the phase's end.",
                    "Gateway config: plan_down_mbit 50, min_down_mbit about 1, floor_of_start 0.05; Start checks it.",
                    "Start the call before pressing Start and keep the call laptop's /test page open (Call tapped). "
                    "Upload the WebRTC dump at the end (/test)."]}},

    {"id": "t3", "n": 3, "title": "Three TVs stream while a game needs low lag",
     "brief": "Three televisions stream video while a gaming device requires low latency; the system balances "
              "service quality across the household.",
     "lab": {
         "scenario": "household", "duration_s": 80, "setups": ["fifo", "veriqos"], "optional": ["cake_static", "cake_low"],
         "rounds": 3, "line": "100 Mbit/s, drops to 20 at 30 s, back to 100 at 60 s (emulated)",
         "story": ["0 s: work call + online game (60 small packets a second each way)",
                   "5 s: three TVs start streaming 3 Mbit/s video in 4-second chunks",
                   "10 s: a PC starts a big download (8 streams)", "30 s: the line drops from 100 to 20 Mbit/s",
                   "60 s: back to 100 Mbit/s", "80 s: end. Every device has its own address."],
         "events": [[5, "TVs start"], [10, "download starts"], [30, "line 100 -> 20"], [60, "line back to 100"]],
         "metrics": [M("game_p95_drop", "Game delay added while the line is slow, p95", "ms", "lower", 0),
                     M("call_p95_drop", "Call delay added while the line is slow, p95", "ms", "lower", 0),
                     M("game_late", "Game packets > 15 ms late while slow", "%", "lower", 1),
                     M("game_loss", "Game packets lost", "%", "lower", 1),
                     M("tv_late", "TV chunks late (3 TVs, whole run)", "chunks", "lower", 0,
                       "a chunk is late if it has not arrived when the next one is due"),
                     M("tv_fair", "TV fairness while slow (Jain, 1.0 = equal)", "", "higher", 2),
                     M("pc_min", "PC download, slowest second while slow", "Mbit/s", "higher", 2,
                       "above 0 = the bulk download is never starved"),
                     M("dl_after", "Internet used after the line returns, all devices", "Mbit/s", "higher", 1),
                     Q_LINE, Q_CAKE],
         "primary": ["game_p95_drop", "call_p95_drop"], "guard": {"key": "pc_min", "above": 0.0},
         "rule": "PASS if VeriQoS's game AND call delay p95 while the line is slow are lower than the normal "
                 "router's in every round, and the PC's download never stops (slowest second above 0).",
         "record": ["Nothing to set up: the page builds a pretend home with a call laptop, a games console, three "
                    "TVs and a download PC (each its own address), runs the story, removes it.",
                    "TVs fetch real chunks over TCP; the game is UDP packets 60 times a second, both ways."]},
     "real": {
         # 13 Dec 2026 (Abhi): the real game replaces the delay meter: a cloud game laptop scored on the game's own
         # lag and frozen picture (its WebRTC dump), three 4K TVs and a download load a 50 Mbit/s line, and plain
         # CAKE gets its own column. Only the game laptop and one device that loads the line are required: the
         # rest are recommended, and the results say which devices took part.
         "preset": "ev_home", "setups": ["off", "cake", "auto"], "optional": ["prio"], "rounds": 3, "phase_s": 150,
         "settle_s": 30, "cap": 50, "allow_real_line": True, "fixed": "42.5,5",
         "need_any": ["stream", "stream2", "stream3", "bulk", "game"],
         "roles": [{"role": "call", "label": "Cloud game laptop", "need": True,
                    "do": "Play an Xbox Cloud Gaming (or GeForce NOW) game in Chrome. Open chrome://webrtc-internals "
                          "BEFORE starting the game. Open /test in a second window side by side (not a hidden tab) "
                          "and tap Call. Turn QUIC off (chrome://flags/#enable-quic) if you add Prioritise my call."},
                   {"role": "stream", "label": "TV 1 (YouTube)", "need": False, "recommended": True,
                    "do": "Play a 4K YouTube video. Open /test, tap YouTube."},
                   {"role": "stream2", "label": "TV 2 (YouTube)", "need": False, "recommended": True,
                    "do": "Play a 4K YouTube video. Open /test, tap YouTube 2."},
                   {"role": "stream3", "label": "TV 3 (YouTube)", "need": False, "recommended": True,
                    "do": "Play a 4K YouTube video. Open /test, tap YouTube 3."},
                   {"role": "bulk", "label": "Download device", "need": False, "recommended": True,
                    "do": "Open /test, tap Download, then Start download. Keep the tab open."},
                   {"role": "game", "label": "Game phone (Clash Royale)", "need": False, "recommended": True,
                    "do": "Play a Clash Royale match (or another online game). Open /test, tap Game, then go back to "
                          "the game. A phone app cannot report its own lag, so the player says how the lag felt and "
                          "someone taps it (1-5) on this page during each phase."}],
         "metrics": [M("game_rtt", "Game lag (the game's own round trip, WebRTC), typical", "ms", "lower", 0,
                       "from the game laptop's WebRTC dump; appears after the upload"),
                     M("game_rtt_p95", "Game lag at its worst moments (WebRTC, slowest 5%)", "ms", "lower", 0,
                       "after the dump upload"),
                     M("game_freeze", "Game picture frozen (WebRTC)", "s", "lower", 1, "after the dump upload"),
                     M("game_kbps", "Game video received (WebRTC)", "kbit/s", "higher", 0, "after the dump upload"),
                     M("game_probe", "Game laptop: delay to the internet, typical (browser check)", "ms", "lower", 0,
                       "small HTTPS requests from the /test window; live, before any upload"),
                     M("phone_lag", "Game phone: lag felt by the player (1 none - 5 unplayable)", "", "lower", 1,
                       "the player's rating for the phase, tapped on this page during the test (not blind)"),
                     M("phone_kbps", "Game phone traffic (gateway-seen)", "kbit/s", "higher", 0,
                       "a game sends little data: this shows it kept flowing, not its lag"),
                     M("tv1", "TV 1 speed (gateway-seen)", "Mbit/s", "higher", 1),
                     M("tv2", "TV 2 speed (gateway-seen)", "Mbit/s", "higher", 1),
                     M("tv3", "TV 3 speed (gateway-seen)", "Mbit/s", "higher", 1),
                     M("yt_fair", "TVs share fairly (1.0 = equal)", "", "higher", 2, "Jain index over the TVs; needs 2+ TVs"),
                     M("yt_min", "Slowest TV (gateway-seen)", "Mbit/s", "higher", 1),
                     M("dl_mbit", "Download speed, average (gateway-seen)", "Mbit/s", "higher", 1),
                     M("dl_min", "Download at its slowest moment", "Mbit/s", "higher", 2,
                       "above 0 = the download was never starved"),
                     Q_LINE, Q_CAKE],
         "primary": ["game_rtt", "phone_lag"], "also_vs": "cake", "tie_ok": ["phone_lag"],
         "guard": [{"key": "yt_min", "ratio": 0.75}, {"key": "dl_min", "above": 0.0}],
         "rule": "PASS if, in at least n-1 of n rounds (n >= 2), VeriQoS's cloud game lag (the game's own WebRTC round "
                 "trip) is lower than the normal router's and the game phone's lag rating is no worse, while the "
                 "slowest TV keeps at least 75% of its speed under the normal router and the download never stops. "
                 "Plain CAKE is shown beside them for comparison. A device that was not in the test is left out of "
                 "the rule.",
         "record": ["Turn the emulated cap on first (gateway terminal): sudo tools/wan_cap.sh on 50. At 50 Mbit/s three "
                    "4K TVs, the game and a download really compete, and the phone line can always carry it.",
                    "Gateway config: plan_down_mbit 50 (plain CAKE uses 42.5/5, 85% of the line).",
                    "Required: the cloud game laptop and at least one other device. Recommended: all three TVs, the "
                    "download and the game phone. Every device that takes part is scored.",
                    "During each phase, ask the game phone's player how the lag feels and tap 1-5 in the live box "
                    "(the last tap of a phase counts).",
                    "Start the game, the videos and the download BEFORE pressing Start; keep them running.",
                    "At the end, on the game laptop: chrome://webrtc-internals -> Create dump -> Download, then upload "
                    "it on /test (Results). The game's lag and frozen picture then appear in the rounds below."]}},
]
TEST_BY_ID = {t["id"]: t for t in TESTS}


# ------------------------------------------------------------------------------------------------ small helpers
def _num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and abs(x) != float("inf") else None


def _med(xs):
    v = [x for x in xs if x is not None]
    return statistics.median(v) if v else None


def _pct(xs, q):
    v = sorted(x for x in xs if x is not None)
    if not v:
        return None
    k = (len(v) - 1) * q / 100
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def _jitter(vals):
    v = [x for x in vals if x is not None]
    return statistics.mean(abs(b - a) for a, b in zip(v, v[1:])) if len(v) >= 2 else None


def _jain(xs):
    v = [x for x in xs if x is not None]
    return sum(v) ** 2 / (len(v) * sum(x * x for x in v)) if len(v) >= 2 and any(v) else None


def _round(m):
    return {k: (round(v, 3) if isinstance(v, float) else v) for k, v in m.items()}


def _bins(points, width=1.0, fn=statistics.median):
    """[(t, v)] -> [[t_mid, fn(v)]] per bin of `width` seconds (None values skipped)."""
    acc = {}
    for t, v in points:
        if v is not None:
            acc.setdefault(int(t // width), []).append(v)
    return [[round((k + 0.5) * width, 2), round(fn(vs), 2)] for k, vs in sorted(acc.items())]


def _read_lines(path):
    try:
        with open(path) as f:
            return f.read().splitlines()
    except OSError:
        return []


def capacity_at(cap, t):
    """capacity_down_mbit [(t, mbit), ...] -> the line speed at second t."""
    cur = cap[0][1] if cap else None
    for ta, c in cap:
        if t >= ta:
            cur = c
    return cur


def scenario_capacity(sc):
    cap = [(0.0, float(sc["plan"][0]))]
    for t, what in sc["events"]:
        if what.startswith("wan"):
            cap.append((float(t), float(what.split()[1])))
    return cap


def queue_rows(path, t0, cap):
    """eval_queue.jsonl (written once a second while a lab run measures) -> [(t_rel, line_ms, cake_ms)]."""
    out = []
    for ln in _read_lines(path):
        try:
            j = json.loads(ln)
        except ValueError:
            continue
        t = j["t"] - t0
        mbit = capacity_at(cap, t)
        line_ms = (j["line_b"] * 8 / (mbit * 1e6) * 1000) if (j.get("line_b") is not None and mbit) else None
        out.append((t, line_ms, j.get("cake_ms")))
    return out


def parse_tc_queue(netem_json, cake_json):
    """`tc -s -j qdisc show dev w-in` (the line's netem) and `... dev lan0` (the router) -> one sample."""
    row = {"line_b": None, "line_q": None, "cake_ms": None, "cake_b": None}
    try:
        q = next((x for x in json.loads(netem_json or "[]") if x.get("kind") == "netem"), None)
        if q:
            row["line_b"], row["line_q"] = q.get("backlog"), q.get("qlen")
    except ValueError:
        pass
    try:
        c = next((x for x in json.loads(cake_json or "[]") if x.get("kind") == "cake"), None)
        if c:
            tins = c.get("tins") or []
            d = [t.get("avg_delay_us") for t in tins if t.get("avg_delay_us") is not None]
            row["cake_ms"] = round(max(d) / 1000, 3) if d else None
            row["cake_b"] = c.get("backlog")
    except ValueError:
        pass
    return row


# ------------------------------------------------------------------------------------------------ LAB numbers
def lab_metrics(test_id, rundir):
    """One finished lab run -> {"metrics": {...}, "series": {...}}. Uses make_report.py's own functions, so the
    page and the written report agree. Runs in a child process (matplotlib stays out of the dashboard)."""
    sys.path.insert(0, ROOT)
    import make_report as MR                      # noqa: E402  (lazy: needs matplotlib)
    r = MR.load_run(rundir)
    meta = r["meta"]
    D, t0, cap = meta["duration"], meta["t0"], meta.get("capacity_down_mbit") or []
    idle = MR.idle_ms(r)
    nan = lambda x: None if (x is None or x != x) else x      # noqa: E731
    q = queue_rows(os.path.join(rundir, "eval_queue.jsonl"), t0, cap)

    def call_in(a, b):
        return [v for t, v in r["call"] if a <= t < b]

    def qp95(a, b, i):
        return _pct([x[i] for x in q if a <= x[0] < b], 95)

    m = {}
    if test_id == "t1":
        t_dl = MR.event_time(r, "download") or 10
        a, b = t_dl + 5, D - 2
        rec = [v for v in call_in(a, b) if v is not None]
        m = {"call_p95": nan(MR.added_p95(r, a, b)),
             "call_med": (statistics.median(rec) - idle) if rec else None,
             "call_jitter": _jitter(call_in(a, b)), "call_loss": nan(MR.loss_pct(r, t_dl, D)),
             "video_p95": nan(MR.video_p95(r, a, b)), "dl_mbit": nan(MR.mbit(r, a, b)),
             "q_line": qp95(a, b, 1), "q_cake": qp95(a, b, 2)}
    elif test_id == "t2":
        t_drop, t_back = MR.event_time(r, "wan 20") or 30, MR.event_time(r, "wan 100") or 60
        m = {"call_p95_drop": nan(MR.added_p95(r, t_drop, t_back)), "call_p95_full": nan(MR.added_p95(r, 15, t_drop)),
             "recover_s": MR.recovery_s(r, t_drop, t_back), "call_late_drop": nan(MR.late_pct(r, t_drop + 2, t_back)),
             "call_jitter": _jitter(call_in(t_drop, t_back)), "call_loss": nan(MR.loss_pct(r, 10, D)),
             "dl_full": nan(MR.mbit(r, 15, t_drop)), "dl_drop": nan(MR.mbit(r, t_drop + 5, t_back)),
             "dl_after": nan(MR.mbit(r, t_back + 10, D - 2)),
             "q_line": qp95(t_drop, t_back, 1), "q_cake": qp95(t_drop, t_back, 2)}
    elif test_id == "t3":
        t_drop, t_back = MR.event_time(r, "wan 20") or 30, MR.event_time(r, "wan 100") or 60
        game = r.get("game", [])
        m = {"game_p95_drop": nan(MR.s_added_p95(game, t_drop, t_back)) if game else None,
             "call_p95_drop": nan(MR.added_p95(r, t_drop, t_back)),
             "game_late": nan(MR.s_late_pct(game, t_drop + 2, t_back)) if game else None,
             "game_loss": nan(MR.s_loss_pct(game, 10, D - 1)) if game else None,
             "tv_late": MR.tv_late(r, 0, D), "tv_fair": MR.jain(MR.tv_speeds(r, t_drop, t_back)),
             "pc_min": nan(MR.series_min(r.get("pc", []), t_drop + 5, t_back)),
             "dl_after": nan(MR.mbit(r, t_back + 10, D - 2)),
             "q_line": qp95(t_drop, t_back, 1), "q_cake": qp95(t_drop, t_back, 2)}
    series = {"delay": _bins(r["call"], 1.0), "mbit": _bins(r["rate"], 1.0, statistics.mean),
              "q_line": _bins([(t, a) for t, a, _ in q], 1.0, max), "q_cake": _bins([(t, c) for t, _, c in q], 1.0, max),
              "idle_ms": round(idle, 2) if idle == idle else None}
    if r.get("game"):
        series["game"] = _bins(r["game"], 1.0)
    return {"metrics": _round({k: nan(v) if isinstance(v, float) else v for k, v in m.items()}), "series": series}


def lab_live(rundir, sc):
    """The lab run measuring now -> live series (from the probes' per-second summaries and the byte counter)."""
    lines = _read_lines(os.path.join(rundir, "call_live.csv"))
    t0 = None
    if lines and lines[0].startswith("# t0="):
        t0 = _num(lines[0][5:])
    out = {"t0": t0, "delay": [], "mbit": [], "q_line": [], "q_cake": [], "game": []}
    if t0 is None:
        return out
    for name, key in (("call_live.csv", "delay"), ("game_live.csv", "game")):
        for ln in _read_lines(os.path.join(rundir, name))[2:]:
            p = ln.split(",")
            if len(p) >= 4 and p[3]:
                out[key].append([_num(p[0]), _num(p[3])])
    cnt = []
    for ln in _read_lines(os.path.join(rundir, "download_counter.csv"))[1:]:
        p = ln.split(",")
        if len(p) >= 2 and _num(p[0]) is not None and _num(p[1]) is not None:
            cnt.append((_num(p[0]) - t0, _num(p[1])))
    rate = [((ta + tb) / 2, (bb - ba) * 8 / 1e6 / (tb - ta)) for (ta, ba), (tb, bb) in zip(cnt, cnt[1:]) if tb > ta]
    out["mbit"] = _bins(rate, 1.0, statistics.mean)
    q = queue_rows(os.path.join(rundir, "eval_queue.jsonl"), t0, scenario_capacity(sc))
    out["q_line"] = _bins([(t, a) for t, a, _ in q], 1.0, max)
    out["q_cake"] = _bins([(t, c) for t, _, c in q], 1.0, max)
    return out


# ------------------------------------------------------------------------------------------------ REAL numbers
def _probe_rows(run, role):
    return (run["probes"].get(role) or {}).get("rows") or []


def _http(rows, t0, t1):
    return [x["value"] for x in sorted(rows, key=lambda x: x["t"])
            if x["kind"] == "http" and t0 <= x["t"] < t1 and not x["lost"]]


def _dl_role(run):
    """The device whose download is measured: "bulk", or the call laptop when it runs the download itself."""
    st = run["setup"]
    return "call" if st.get("same_device") and "bulk" not in (st.get("roles") or {}) else "bulk"


def _samples_role(run, role, ph, t0, t1, key="down_mbit"):
    if role == "bulk":
        role = _dl_role(run)
    v = [((s.get("roles") or {}).get(role) or {}).get(key) for s in run["samples"]
         if s.get("phase") == ph["phase"] and t0 <= s["t"] < t1]
    v = [x for x in v if x is not None]
    return statistics.mean(v) if v else None


def _lineq_p95(run, ph, t0, t1):
    ms = []
    for row in run["lineq"].get(ph["phase"], []):
        if t0 <= row.get("t", 0) < t1 and row.get("backlog_b") is not None and row.get("line"):
            ms.append(row["backlog_b"] * 8 / (row["line"] * 1e6) * 1000)
    return _pct(ms, 95)


def real_metrics(test_id, run, ph, R):
    """One finished REAL phase -> the test's metrics. `run` = intent_ab_report.load_run(dir); R = that module."""
    m = R.phase_metrics(run, ph)
    t0, t1 = ph["t_score_from"], ph["t_end"]
    calls = _probe_rows(run, "call")
    q_cake = m.get("gw.other_down_delay_ms") if ph["arm"] != "off" else None
    out = {}
    if test_id == "t1":
        out = {"call_p95": m.get("call.http_p95_ms"), "call_med": m.get("call.http_med_ms"),
               "call_jitter": _jitter(_http(calls, t0, t1)), "call_loss": m.get("call.http_loss_pct"),
               "dl_mbit": m.get("bulk.gw_down_mean_mbit"), "q_line": _lineq_p95(run, ph, t0, t1), "q_cake": q_cake,
               "webrtc_rtt": m.get("call.webrtc_rtt_ms"), "webrtc_kbps": m.get("call.webrtc_video_kbps"),
               "webrtc_freeze": m.get("call.webrtc_video_freeze_s")}
    elif test_id == "t2":
        win = {name: (a, b) for name, _, _, a, b in R.line_windows(ph)}
        sa, sb = win.get("slow", (None, None))
        out = {"q_cake": q_cake, "webrtc_freeze": m.get("call.webrtc_video_freeze_s")}
        if sa is not None:
            pm = R.probe_metrics(calls, sa, sb)
            out.update({"call_p95_slow": pm.get("http_p95_ms"), "call_med_slow": pm.get("http_med_ms"),
                        "call_loss_slow": pm.get("http_loss_pct"), "dl_slow": _samples_role(run, "bulk", ph, sa, sb),
                        "q_line": _lineq_p95(run, ph, sa, sb)})
            g = run["webrtc"].get("call")
            if g:
                out["webrtc_rtt"] = R.webrtc_metrics(g, sa, sb).get("rtt_ms")
        if "before" in win:
            out["call_p95_before"] = R.probe_metrics(calls, *win["before"]).get("http_p95_ms")
        if "after" in win:
            out["dl_after"] = _samples_role(run, "bulk", ph, *win["after"])
    elif test_id == "t3":
        tv = {k: m.get(f"{r}.gw_down_mean_mbit") for k, r in (("tv1", "stream"), ("tv2", "stream2"), ("tv3", "stream3"))}
        tvs = [x for x in tv.values() if x is not None]
        dl = [((s.get("roles") or {}).get("bulk") or {}).get("down_mbit") for s in run["samples"]
              if s.get("phase") == ph["phase"] and t0 <= s["t"] < t1]
        dl = [x for x in dl if x is not None]
        out = dict(tv, game_rtt=m.get("call.webrtc_rtt_ms"), game_rtt_p95=m.get("call.webrtc_rtt_p95_ms"),
                   game_freeze=m.get("call.webrtc_video_freeze_s"), game_kbps=m.get("call.webrtc_video_kbps"),
                   phone_lag=m.get("obs.game_lag_1to5"),
                   phone_kbps=(m["game.gw_down_mean_mbit"] * 1000 if m.get("game.gw_down_mean_mbit") is not None else None),
                   game_probe=m.get("call.http_med_ms"), yt_fair=_jain(tvs) if len(tvs) >= 2 else None,
                   yt_min=min(tvs) if tvs else None, dl_mbit=m.get("bulk.gw_down_mean_mbit"),
                   dl_min=min(dl) if dl else None, q_line=_lineq_p95(run, ph, t0, t1), q_cake=q_cake)
    return _round(out)


def real_series(run, ph, t_end=None):
    """A REAL phase -> chart series on seconds since its switch: the call device's delay, the download's speed,
    the emulated line's queue."""
    t0 = ph["t_switch"]
    t1 = t_end or ph.get("t_end") or (t0 + 3600)
    calls = [(x["t"] - t0, x["value"]) for x in _probe_rows(run, "call")
             if x["kind"] == "http" and t0 <= x["t"] < t1 and not x["lost"]]
    dl = _dl_role(run)
    bulk = [(s["t"] - t0, ((s.get("roles") or {}).get(dl) or {}).get("down_mbit")) for s in run["samples"]
            if s.get("phase") == ph["phase"]]
    lq = [(row["t"] - t0, row["backlog_b"] * 8 / (row["line"] * 1e6) * 1000) for row in run["lineq"].get(ph["phase"], [])
          if row.get("backlog_b") is not None and row.get("line")]
    return {"delay": _bins(calls, 2.0), "mbit": _bins(bulk, 2.0, statistics.mean), "q_line": _bins(lq, 2.0, max),
            "q_cake": [], "game": []}


def real_now(run, phase, devices, window_s=10.0):
    """Live, for the running phase: each device's speed over the last ~10 s (gateway-seen, Mbit/s) and the call or
    game laptop's typical browser-check delay (ms). Only roles that are in the test."""
    smp = [x for x in run["samples"] if x.get("phase") == phase]
    if not smp:
        return {}
    t_last = smp[-1]["t"]
    out = {}
    for role in devices:
        v = [((x.get("roles") or {}).get(role) or {}).get("down_mbit") for x in smp if x["t"] >= t_last - window_s]
        v = [y for y in v if y is not None]
        if v:
            out[role] = {"mbit": round(statistics.mean(v), 2)}
    d = _http(_probe_rows(run, "call"), t_last - window_s, t_last + 5)
    if d:
        out.setdefault("call", {})["delay_ms"] = round(statistics.median(d))
    return out


NOTABLE = ("line slower", "not draining", "did not lower", "restored", "line delivers more", "recover", "jump")


def real_timeline(rundir, ph, events, run=None):
    """What VeriQoS changed in one REAL phase, part by part: events = [[second, "what happens"], ...] split the
    phase (e.g. call alone | download running | line slow | line back). Per part: the download limit at its start
    and end, how many changes, the notable ones (cuts for a slower line, restores, jumps) and every priority
    change (on, kept, rolled back, switched off). From the run's metrics_NN_arm.json and priority_NN_arm.json.
    With `run` (intent_ab_report.load_run) each part also gets the call laptop's typical delay (median of its HTTP
    probes, ms) and the download speed (gateway-seen, Mbit/s), so the normal router's column reads the same way."""
    tag = f"{ph['phase']:02d}_{ph['arm']}"
    t0, t1 = ph["t_switch"], ph.get("t_end") or (ph["t_switch"] + 3600)
    try:
        with open(os.path.join(rundir, f"metrics_{tag}.json")) as f:
            pts = (json.load(f) or {}).get("points") or []
    except (OSError, ValueError):
        pts = []
    try:
        with open(os.path.join(rundir, f"priority_{tag}.json")) as f:
            entries = (json.load(f) or {}).get("entries") or []
    except (OSError, ValueError):
        entries = []
    lim = [(p["t"] - t0, (p.get("limit_mbit") or {}).get("down")) for p in pts if t0 <= p.get("t", 0) <= t1]
    changes = []
    for p in pts:
        lc = (p.get("limit_change") or {}).get("down")
        if lc and t0 <= p.get("t", 0) <= t1:
            changes.append((p["t"] - t0, str(lc.get("trigger") or "").replace("autorate: ", ""), lc.get("from"), lc.get("to")))
    prio = []
    words = {"kept": "priority ON (checked, kept)", "rolled_back": "priority rolled back by the self-check",
             "switched_off": "priority switched OFF by a guard", "released": "priority released", "expired": "priority expired"}
    for e in entries:
        who = "the call (automatic)" if e.get("source") == "auto" else "the call (Prioritise my call)"
        for stg in e.get("stages") or []:
            if stg.get("stage") in words and t0 <= stg.get("t", 0) <= t1:
                prio.append((stg["t"] - t0, f"{words[stg['stage']]}: {who}"))
    bounds = [[0, "start of the phase"]] + [list(x) for x in events if 0 < x[0] < t1 - t0]
    out = []
    for i, (a, what) in enumerate(bounds):
        b = bounds[i + 1][0] if i + 1 < len(bounds) else t1 - t0
        inside = [x for x in lim if a <= x[0] < b and x[1] is not None]
        ch = [x for x in changes if a <= x[0] < b]
        notable = [{"s": round(x[0]), "what": x[1]} for x in ch if any(k in x[1] for k in NOTABLE)][:6]
        part = {"from_s": round(a), "to_s": round(b), "label": what,
                "limit_start": round(inside[0][1], 1) if inside else None,
                "limit_end": round(inside[-1][1], 1) if inside else None,
                "limit_min": round(min(x[1] for x in inside), 1) if inside else None,
                "n_changes": len(ch), "notable": notable,
                "priority": [{"s": round(t), "what": w} for t, w in prio if a <= t < b]}
        if run is not None:
            d = _http(_probe_rows(run, "call"), t0 + a, t0 + b)
            dl = _samples_role(run, "bulk", ph, t0 + a, t0 + b)
            part["call_ms"] = round(statistics.median(d)) if d else None
            part["dl_mbit"] = round(dl, 1) if dl is not None else None
        out.append(part)
    return out


# ------------------------------------------------------------------------------------------------ rounds -> verdict
def overall(test, kind, rounds, setups):
    """Median over the complete rounds, per setup and metric."""
    full = [r for r in sorted(rounds, key=int) if all((rounds[r].get(s) or {}).get("metrics") for s in setups)]
    out = {}
    for s in setups:
        out[s] = {}
        for mt in test[kind]["metrics"]:
            v = [_num(rounds[r][s]["metrics"].get(mt["key"])) for r in full]
            out[s][mt["key"]] = _med(v)
        out[s] = _round(out[s])
    return {"rounds": [int(r) for r in full], "metrics": out}


def verdict(test, kind, rounds):
    """The pass rule written in the test card, applied to the complete rounds: VeriQoS (right) vs the normal router."""
    spec, base, ours = test[kind], BASE[kind], OURS[kind]
    full = [r for r in sorted(rounds, key=int)
            if (rounds[r].get(base) or {}).get("metrics") and (rounds[r].get(ours) or {}).get("metrics")]
    n = len(full)
    if not n:
        return None
    need = n if kind == "lab" else max(1, n - 1)
    lines, ok = [], True
    better = {mt["key"]: mt for mt in spec["metrics"]}
    tie = set(spec.get("tie_ok") or [])
    scored = 0
    for i, k in enumerate(spec["primary"]):
        mt = better[k]
        wins = cmp_n = 0
        for r in full:
            b, o = _num(rounds[r][base]["metrics"].get(k)), _num(rounds[r][ours]["metrics"].get(k))
            if b is None or o is None:
                continue
            cmp_n += 1
            if k in tie:
                wins += (o <= b) if mt["better"] == "lower" else (o >= b)
            else:
                wins += (o < b) if mt["better"] == "lower" else (o > b)
        if i > 0 and cmp_n == 0 and spec.get("need_any"):     # e.g. no game phone in this test: left out
            lines.append(f"{mt['label']}: not measured (device not in the test, or no rating), left out")
            continue
        scored += 1
        ok = ok and cmp_n == n and wins >= need
        lines.append(f"{mt['label']}: VeriQoS {'no worse' if k in tie else 'better'} in {wins} of {cmp_n} "
                     f"round{'s' if cmp_n != 1 else ''}" + ("" if cmp_n == n else f" ({n - cmp_n} without a number)"))
    awaiting = False
    k0 = spec["primary"][0]
    if "dump" in (better[k0].get("note") or "") and \
            all(_num(rounds[r][x]["metrics"].get(k0)) is None for r in full for x in (base, ours)):
        awaiting = True        # the primary number comes from a WebRTC dump that is not uploaded yet
    guards = spec.get("guard") or []
    for g in (guards if isinstance(guards, list) else [guards]):
        mt = better[g["key"]]
        held = cmp_n = 0
        for r in full:
            b, o = _num(rounds[r][base]["metrics"].get(g["key"])), _num(rounds[r][ours]["metrics"].get(g["key"]))
            if o is None or ("ratio" in g and b is None):
                continue
            cmp_n += 1
            held += (o >= g["ratio"] * b) if "ratio" in g else (o > g["above"])
        what = (f"at least {g['ratio'] * 100:.0f}% of the normal router's" if "ratio" in g else f"above {g['above']:g}")
        if cmp_n == 0 and spec.get("need_any"):     # that device was not in the test: left out of the rule
            lines.append(f"Guardrail, {mt['label'].lower()}: not measured (device not in the test), left out")
            continue
        ok = ok and cmp_n == n and held >= need
        lines.append(f"Guardrail, {mt['label'].lower()} {what}: held in {held} of {cmp_n}")
    vs = spec.get("also_vs")
    if vs:                     # shown for comparison; not part of the pass rule
        for k in spec["primary"]:
            mt = better[k]
            wins = cmp_n = 0
            for r in full:
                c, o = (_num(((rounds[r].get(vs) or {}).get("metrics") or {}).get(k)),
                        _num(rounds[r][ours]["metrics"].get(k)))
                if c is None or o is None:
                    continue
                cmp_n += 1
                if k in tie:
                    wins += (o <= c) if mt["better"] == "lower" else (o >= c)
                else:
                    wins += (o < c) if mt["better"] == "lower" else (o > c)
            if cmp_n:
                lines.append(f"For comparison, VeriQoS vs {REAL_SETUPS.get(vs, vs).lower()}: {mt['label'].lower()} "
                             f"{'no worse' if k in tie else 'better'} in {wins} of {cmp_n}")
    status = ("PASS" if ok else "NOT MET")
    if awaiting:
        status = "WAITING FOR THE DUMP"
        lines.append("Upload the game laptop's WebRTC dump on /test (Results): the game's lag is the pass rule's number.")
    elif kind == "real" and n < 2:
        status = "INDICATIVE"
        lines.append("Only 1 complete round: the rule needs 2 or more on a real line.")
    return {"status": status, "rounds": n, "need": need, "lines": lines}


# ------------------------------------------------------------------------------------------------ jobs
class LabJob:
    """One LAB test: run_experiment.py in a child process, watched from here."""

    def __init__(self, ev, rec):
        self.ev, self.rec = ev, rec
        self.test = TEST_BY_ID[rec["test"]]
        self.sc = ev.scenarios()[self.test["lab"]["scenario"]]
        self.proc = None
        self.stop_ev = threading.Event()
        self.done_runs = set()
        self.current = None              # (round, setup, rundir)

    def start(self):
        root = self.rec["dir"]
        os.makedirs(root, exist_ok=True)
        cmd = [sys.executable, RUNEXP, self.test["lab"]["scenario"], "--root", root, "--repeats",
               str(self.rec["rounds_n"]), "--modes", *self.rec["setups"], "--no-report"]
        self.rec["command"] = " ".join(["sudo", "python3", "run_experiment.py"] + cmd[2:]).replace(root, "<this folder>")
        log = open(os.path.join(root, "run_experiment.log"), "w")
        self.proc = subprocess.Popen(cmd, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        log.close()
        threading.Thread(target=self.watch, daemon=True).start()
        threading.Thread(target=self.sample_queues, daemon=True).start()

    def rundir(self, rnd, setup):
        return os.path.join(self.rec["dir"], setup, f"run{rnd}")

    def order(self):
        return [(r, s) for r in range(1, self.rec["rounds_n"] + 1) for s in self.rec["setups"]]

    def stop(self):
        self.stop_ev.set()
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except OSError:
                pass

    def sample_queues(self):
        """Once a second while a run measures: the emulated line's buffer and the router's CAKE queue."""
        while self.proc and self.proc.poll() is None and not self.stop_ev.is_set():
            cur = self.current
            d = cur[2] if cur else None
            if d and os.path.exists(os.path.join(d, "call_live.csv")) and not os.path.exists(os.path.join(d, "meta.json")):
                outs = []
                for ns, dev in (("vq-wan", "w-in"), ("vq-rtr", "lan0")):
                    try:
                        p = subprocess.run(["ip", "netns", "exec", ns, "tc", "-s", "-j", "qdisc", "show", "dev", dev],
                                           capture_output=True, text=True, timeout=2)
                        outs.append(p.stdout if p.returncode == 0 else "")
                    except (OSError, subprocess.SubprocessError):
                        outs.append("")
                row = dict(parse_tc_queue(*outs), t=round(time.time(), 3))
                try:
                    with open(os.path.join(d, "eval_queue.jsonl"), "a") as f:
                        f.write(json.dumps(row) + "\n")
                except OSError:
                    pass
            time.sleep(1.0)

    def metrics_for(self, rundir):
        try:
            p = subprocess.run([sys.executable, os.path.abspath(__file__), "lab-metrics", self.rec["test"], rundir],
                               capture_output=True, text=True, timeout=120, cwd=ROOT)
            return json.loads(p.stdout) if p.returncode == 0 else {"error": (p.stderr or "failed").strip()[-300:]}
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            return {"error": str(e)[:300]}

    def watch(self):
        rec = self.rec
        try:
            while True:
                alive = self.proc.poll() is None
                cur = None
                for rnd, s in self.order():
                    d = self.rundir(rnd, s)
                    key = f"{rnd}/{s}"
                    if os.path.exists(os.path.join(d, "meta.json")):
                        if key not in self.done_runs:
                            self.done_runs.add(key)
                            self.ev.set_cell(rec, rnd, s, {"state": "crunching"})
                            got = self.metrics_for(d)
                            cell = {"state": "done", "metrics": got.get("metrics") or {}, "series": got.get("series")}
                            if got.get("error"):
                                cell = {"state": "error", "error": got["error"]}
                            self.ev.set_cell(rec, rnd, s, cell)
                    elif cur is None and alive and os.path.isdir(d):
                        cur = (rnd, s, d)
                self.current = cur
                if not alive:
                    break
                time.sleep(POLL_S)
            code = self.proc.returncode
            self.current = None
            if self.stop_ev.is_set():
                self.ev.finish(rec, "stopped", "stopped by the Stop button: rounds finished so far are kept")
                subprocess.run(["bash", LAB_SH, "down"], capture_output=True, timeout=60)
            elif code != 0:
                tail = _read_lines(os.path.join(rec["dir"], "run_experiment.log"))[-6:]
                self.ev.finish(rec, "failed", f"run_experiment.py exited with {code}: " + " | ".join(tail)[-400:])
                subprocess.run(["bash", LAB_SH, "down"], capture_output=True, timeout=60)
            else:
                self.ev.finish(rec, "reporting", None)
                self.report()
                self.ev.finish(rec, "done", None)
        except Exception as e:                          # noqa: BLE001  the page must say why, not hang
            self.ev.finish(rec, "failed", f"{type(e).__name__}: {e}")
        finally:
            self.ev.own_tree(rec["dir"])

    def report(self):
        """make_report.py on the results folder: summary.md, summary.csv and the scenario's figure."""
        try:
            p = subprocess.run([sys.executable, MAKE_REPORT, self.rec["dir"]], capture_output=True, text=True,
                               timeout=600, cwd=ROOT)
            if p.returncode != 0:
                self.rec["report_error"] = (p.stderr or p.stdout or "make_report failed").strip()[-300:]
        except (OSError, subprocess.SubprocessError) as e:
            self.rec["report_error"] = str(e)[:300]

    def live(self):
        cur = self.current
        if not cur:
            return None
        rnd, s, d = cur
        lv = lab_live(d, self.sc)
        el = (time.time() - lv["t0"]) if lv["t0"] else None
        return {"round": rnd, "setup": s, "phase": "measuring" if el is not None else "building",
                "elapsed_s": round(el, 1) if el is not None else None, "total_s": self.sc["duration"],
                "series": {k: lv[k] for k in ("delay", "mbit", "q_line", "q_cake", "game")}}


class RealJob:
    """One REAL test: the Test page's runner (abtest.AbTest) on the gateway, watched from here."""

    def __init__(self, ev, rec, run):
        self.ev, self.rec, self.run = ev, rec, run
        self.test = TEST_BY_ID[rec["test"]]
        self.done = set()
        self._R = None

    @property
    def R(self):
        if self._R is None:
            if TOOLS not in sys.path:
                sys.path.insert(0, TOOLS)
            import intent_ab_report as R        # noqa: E402
            self._R = R
        return self._R

    def start(self):
        threading.Thread(target=self.watch, daemon=True).start()

    def stop(self):
        return self.ev.abtest.stop()

    def watch(self):
        rec, run = self.rec, self.run
        try:
            while True:
                state = run.get("state")
                runner = run.get("runner")
                phases = list(runner.phases) if runner else []
                new = [p for p in phases if p.get("round", 0) >= 1 and p["phase"] not in self.done]
                if new:
                    for p in new:
                        self.ev.set_cell(rec, p["round"], p["arm"], {"state": "crunching"})
                    self.compute(new)
                if state in ("done", "stopped", "failed"):
                    break
                time.sleep(POLL_S)
            t_end = time.time() + 30                      # abtest writes report.md right after its state changes
            while run.get("report") is None and time.time() < t_end:
                time.sleep(0.5)
            self.compute([p for p in (run["runner"].phases if run.get("runner") else []) if p.get("round", 0) >= 1])
            self.ev.finish(rec, run["state"], run.get("error"))
        except Exception as e:                            # noqa: BLE001
            self.ev.finish(rec, "failed", f"{type(e).__name__}: {e}")

    def compute(self, phases):
        try:
            r = self.R.load_run(self.rec["dir"])
        except (OSError, ValueError) as e:
            for p in phases:
                self.ev.set_cell(self.rec, p["round"], p["arm"], {"state": "error", "error": str(e)[:200]})
            return
        for p in phases:
            try:
                cell = {"state": "done", "metrics": real_metrics(self.rec["test"], r, p, self.R),
                        "series": real_series(r, p), "phase": p["phase"]}
                if self.test["real"].get("events"):
                    cell["timeline"] = real_timeline(self.rec["dir"], p, self.rec.get("events") or [], r)
            except Exception as e:                        # noqa: BLE001
                cell = {"state": "error", "error": f"{type(e).__name__}: {e}"[:200]}
            self.done.add(p["phase"])
            self.ev.set_cell(self.rec, p["round"], p["arm"], cell)

    def live(self):
        runner = self.run.get("runner")
        cur = dict(runner.current) if (runner and runner.current) else None
        if not cur or cur.get("round", 0) < 1:
            st = self.run.get("state")
            return {"phase": "warmup" if st in ("starting", "running") else st, "round": None, "setup": None,
                    "elapsed_s": None, "total_s": None, "series": {}}
        now = None
        try:
            r = self.R.load_run(self.rec["dir"])
            ph = {"phase": cur["phase"], "t_switch": cur["t_switch"]}
            series = real_series(r, ph, t_end=time.time() + 5)
            now = real_now(r, cur["phase"], (self.rec.get("options") or {}).get("devices") or {})
        except (OSError, ValueError):
            series = {}
        el = time.time() - cur["t_switch"]
        return {"round": cur["round"], "setup": cur["arm"], "phase": "scored" if el >= cur["settle_s"] else "settling",
                "phase_n": cur["phase"], "elapsed_s": round(el, 1), "total_s": cur["phase_s"],
                "settle_s": cur["settle_s"], "series": series, "now": now,
                "rating": ((r.get("obs") or {}).get(cur["phase"]) or {}).get("game_lag_1to5") if now is not None else None}

    def refresh_if_new(self):
        pass


# ------------------------------------------------------------------------------------------------ the evaluator
class Evaluator:
    def __init__(self, base_dir, abtest=None, uid=None, gid=None, standalone=False):
        self.base, self.abtest, self.uid, self.gid = base_dir, abtest, uid, gid
        self.standalone = standalone
        self.lock = threading.Lock()
        self.job = None
        self.rec = None                 # the record of the test running now (or last)
        self._lab_check = None
        self._scenarios = None

    # -- environment
    def scenarios(self):
        if self._scenarios is None:
            if ROOT not in sys.path:
                sys.path.insert(0, ROOT)
            import run_experiment                       # noqa: E402  (no side effects at import)
            self._scenarios = run_experiment.SCENARIOS
        return self._scenarios

    def lab_check(self, fresh=False):
        """-> None when LAB tests can run here, else the reason (shown on the page)."""
        if self._lab_check is not None and not fresh:
            return self._lab_check or None
        why = []
        if not sys.platform.startswith("linux"):
            why.append("LAB tests need Linux (use an Ubuntu VM on a Mac or Windows PC)")
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            why.append("LAB tests need root: start with sudo ./evaluate.sh")
        for tool in ("ip", "tc", "iperf3", "ethtool"):
            if not shutil.which(tool):
                why.append(f"'{tool}' is missing: run sudo ./setup.sh once")
        if not why:
            ns = f"vq-evcheck{os.getpid()}"
            try:
                ok = subprocess.run(["ip", "netns", "add", ns], capture_output=True, timeout=5).returncode == 0
                if ok:
                    subprocess.run(["ip", "netns", "exec", ns, "ip", "link", "set", "lo", "up"], capture_output=True,
                                   timeout=5)
                    for q in (["cake", "bandwidth", "10mbit"], ["netem", "delay", "1ms", "rate", "10mbit"]):
                        p = subprocess.run(["ip", "netns", "exec", ns, "tc", "qdisc", "replace", "dev", "lo", "root"] + q,
                                           capture_output=True, text=True, timeout=5)
                        if p.returncode != 0:
                            why.append(f"the kernel has no '{q[0]}' queue ({p.stderr.strip()[:80]}): "
                                       "install linux-modules-extra (sudo ./setup.sh explains)")
                else:
                    why.append("cannot create network namespaces here (needs root on a normal Linux kernel)")
            except (OSError, subprocess.SubprocessError) as e:
                why.append(f"namespace check failed: {e}")
            finally:
                subprocess.run(["ip", "netns", "del", ns], capture_output=True, timeout=5)
        self._lab_check = " · ".join(why)
        return self._lab_check or None

    def real_check(self):
        if self.abtest is None:
            return "REAL tests run on the VeriQoS gateway's dashboard (http://<gateway>:8080/evaluate)."
        return getattr(self.abtest, "error", None)

    # -- files
    def _own(self, path):
        if self.uid is not None:
            try:
                os.chown(path, self.uid, self.gid if self.gid is not None else -1)
            except OSError:
                pass

    def own_tree(self, root):
        if self.uid is None:
            return
        for dp, dn, fn in os.walk(root):
            self._own(dp)
            for x in fn:
                self._own(os.path.join(dp, x))

    def save(self, rec):
        if not os.path.isdir(rec["dir"]):
            return
        path = os.path.join(rec["dir"], "eval.json")
        with self.lock:
            data = json.dumps(rec, indent=1, default=str)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write(data)
        os.replace(tmp, path)
        self._own(path)

    def set_cell(self, rec, rnd, setup, cell):
        with self.lock:
            rec["rounds"].setdefault(str(rnd), {})[setup] = cell
            if cell.get("state") == "done":
                rec["overall"] = overall(TEST_BY_ID[rec["test"]], rec["kind"], rec["rounds"], rec["setups"])
                rec["verdict"] = verdict(TEST_BY_ID[rec["test"]], rec["kind"], rec["rounds"])
        self.save(rec)

    def finish(self, rec, state, error):
        with self.lock:
            rec["state"], rec["error"] = state, error
            if state in ("done", "stopped", "failed"):
                rec["ended"] = time.time()
        self.save(rec)

    # -- start / stop
    def busy(self):
        if self.job and self.rec and self.rec["state"] in ("starting", "running", "reporting"):
            return "an evaluator test is already running: stop it first"
        t = self.abtest
        if t is not None and t.run and t.run.get("state") in ("starting", "running"):
            return "a Test page (A/B) run is going on this gateway: wait for it or stop it on /test"
        return None

    def start(self, body):
        body = body or {}
        test = TEST_BY_ID.get(body.get("test"))
        kind = body.get("kind")
        if not test or kind not in ("lab", "real"):
            return 400, {"error": "pick a test (t1, t2, t3) and lab or real"}
        why = self.busy()
        if why:
            return 409, {"error": why}
        spec = test[kind]
        want = body.get("setups") or spec["setups"]
        allowed = set(spec["setups"]) | set(spec["optional"])
        if not isinstance(want, list) or any(s not in allowed for s in want) or not set(spec["setups"]) <= set(want):
            return 400, {"error": f"setups: {', '.join(spec['setups'])} plus any of {', '.join(spec['optional'])}"}
        setups = [s for s in SETUP_ORDER[kind] if s in want]
        try:
            rounds = int(body.get("rounds", spec["rounds"]))
        except (TypeError, ValueError):
            return 400, {"error": "rounds must be a whole number"}
        if not 1 <= rounds <= 10:
            return 400, {"error": "rounds: 1 to 10"}
        stamp = time.strftime("%Y%m%d-%H%M%S")
        rec = {"id": None, "test": test["id"], "n": test["n"], "title": test["title"], "kind": kind,
               "setups": setups, "names": {s: (LAB_SETUPS if kind == "lab" else REAL_SETUPS)[s] for s in setups},
               "rounds_n": rounds, "created": time.time(), "state": "starting", "error": None, "rounds": {},
               "overall": None, "verdict": None, "rule": spec["rule"], "labels": [], "options": {}}
        if kind == "lab":
            why = self.lab_check(fresh=True)
            if why:
                return 503, {"error": why}
            rec["id"] = f"eval-lab-{test['id']}-{stamp}"
            rec["dir"] = os.path.join(self.base, rec["id"])
            rec["labels"] = ["LAB", EMULATION, spec["line"]]
            rec["est_min"] = round(rounds * len(setups) * (spec["duration_s"] + LAB_OVERHEAD_S) / 60, 1)
            os.makedirs(self.base, exist_ok=True)
            self._own(self.base)
            with self.lock:
                self.rec = rec
            os.makedirs(rec["dir"], exist_ok=True)
            self.save(rec)
            job = LabJob(self, rec)
            try:
                job.start()
            except OSError as e:
                rec["state"], rec["error"] = "failed", str(e)
                self.save(rec)
                return 500, {"error": f"could not start run_experiment.py: {e}"}
            rec["state"] = "running"
            self.job = job
            self.save(rec)
            return 200, {"id": rec["id"], "minutes": rec["est_min"]}
        # REAL: through the Test page's runner
        why = self.real_check()
        if why:
            return 503, {"error": why}
        line = body.get("line") or ("cap" if spec.get("cap") else "steps")
        ab = {"preset": spec["preset"], "arms": setups, "devices": body.get("devices") or {}, "rounds": rounds,
              "phase_s": int(body.get("phase_s") or spec["phase_s"]), "settle_s": int(spec["settle_s"]),
              "warmup_s": 30, "network": f"eval-{test['id']}", "record": False,
              "names": body.get("names") or {}, "apps": body.get("apps") or {}}
        for role in [r["role"] for r in spec["roles"] if r["need"]]:
            if not ab["devices"].get(role):
                return 400, {"error": f"pick the {next(r['label'] for r in spec['roles'] if r['role'] == role)}"}
        if spec.get("need_any") and not any(ab["devices"].get(r) for r in spec["need_any"]):
            return 400, {"error": "pick at least one of: " + ", ".join(
                r["label"] for r in spec["roles"] if r["role"] in spec["need_any"]) + " (something must load the line)"}
        one = False
        for r in spec["roles"]:          # "same as the call laptop": that device runs this part itself
            same = r.get("same_as")
            if same and ab["devices"].get(r["role"], "same") in ("same", "", ab["devices"].get(same)):
                ab["devices"].pop(r["role"], None)
                ab["names"].pop(r["role"], None)
                one = True
        if one:
            ab["same_device"] = True
            ab["activities"] = ["download"]
            ab["dl_at_s"] = int(spec.get("dl_at_s") or 0)
        rec["events"] = [e for e in (spec.get("events") or []) if one or "download" not in e[1]]
        if spec.get("steps"):
            ab["line_steps"] = spec["steps"]
            ab["line"] = f"emulated line stepping {spec['steps']} (wan_cap.sh)"
        elif line == "cap":
            cap = _num(body.get("cap")) or spec["cap"]
            ab["line_steps"] = f"0:{cap:g}"
            ab["line"] = f"emulated {cap:g} Mbit/s down cap (wan_cap.sh)"
        else:
            ab["line"] = "real line, no cap"
        if "cake" in setups:
            ab["fixed"] = str(body.get("fixed") or spec.get("fixed") or "")
            if not ab["fixed"]:
                return 400, {"error": "plain CAKE needs a fixed limit, e.g. 17,3"}
            REAL_name = f"Plain CAKE, fixed {ab['fixed'].replace(',', ' / ')} Mbit/s"
            rec["names"]["cake"] = REAL_name
        code, rep = self.abtest.start(ab)
        if code != 200:
            return code, rep
        run = self.abtest.run
        rec["id"], rec["dir"] = run["name"], run["dir"]
        rec["labels"] = ["REAL", "Real devices on the gateway's Wi-Fi, real internet",
                         ab["line"].replace("wan_cap.sh", "line cap EMULATED with tools/wan_cap.sh")]
        rec["options"] = {"line": ab["line"], "phase_s": ab["phase_s"], "settle_s": ab["settle_s"],
                          "devices": ab["devices"], "one_device": one}
        took = [r["label"] for r in spec["roles"] if ab["devices"].get(r["role"])]
        left = [r["label"] for r in spec["roles"] if not ab["devices"].get(r["role"]) and not r.get("same_as")]
        rec["labels"].append("Devices in this test: " + ", ".join(took) + (" (not in it: " + ", ".join(left) + ")" if left else ""))
        if one:
            rec["labels"].append("Call and download on the same laptop; the download starts "
                                 f"{ab['dl_at_s']} s into every phase")
        rec["est_min"] = rep.get("minutes")
        rec["state"] = "running"
        with self.lock:
            self.rec = rec
        t_end = time.time() + 10
        while not os.path.isdir(rec["dir"]) and time.time() < t_end:   # abtest creates it in its own thread
            time.sleep(0.1)
        self.save(rec)
        self.job = RealJob(self, rec, run)
        self.job.start()
        return 200, {"id": rec["id"], "minutes": rec["est_min"], "warnings": rep.get("warnings")}

    def stop(self, body=None):
        if not self.job or not self.rec or self.rec["state"] not in ("starting", "running"):
            return 409, {"error": "no evaluator test is running"}
        self.job.stop()
        return 200, {"status": "stopping"}

    # -- views
    def catalogue(self):
        out = []
        for t in TESTS:
            c = json.loads(json.dumps(t))
            for kind, names in (("lab", LAB_SETUPS), ("real", REAL_SETUPS)):
                c[kind]["names"] = {s: names[s] for s in c[kind]["setups"] + c[kind]["optional"]}
            c["lab"]["est_min_each"] = round((t["lab"]["duration_s"] + LAB_OVERHEAD_S) / 60, 2)
            out.append(c)
        return out

    def view(self, rec, live=None):
        v = {k: rec.get(k) for k in ("id", "test", "n", "title", "kind", "setups", "names", "rounds_n", "created",
                                     "ended", "state", "error", "rounds", "overall", "verdict", "rule", "labels",
                                     "options", "est_min", "report_error", "command", "events")}
        v["files"] = [f for f in FILES if rec.get("dir") and os.path.exists(os.path.join(rec["dir"], f))]
        if live is not None:
            v["live"] = live
        return v

    def state(self):
        with self.lock:
            rec = self.rec
        live = None
        if rec and rec.get("kind") == "real" and rec.get("state") in ("done", "stopped"):
            rec = self.refresh_real(rec)              # a dump or rating that arrived after the end
        if rec and self.job and rec["state"] in ("running", "starting"):
            try:
                live = self.job.live()
            except Exception as e:                       # noqa: BLE001
                live = {"error": str(e)[:200]}
        return {"now": time.time(), "lab_error": self.lab_check(), "real_error": self.real_check(),
                "standalone": self.standalone, "tests": self.catalogue(),
                "active": self.view(rec, live) if rec else None}

    def runs(self):
        out = []
        try:
            names = sorted(os.listdir(self.base), reverse=True)
        except OSError:
            names = []
        for n in names:
            p = os.path.join(self.base, n, "eval.json")
            if not _ID.match(n) or not os.path.exists(p):
                continue
            try:
                with open(p) as f:
                    rec = json.load(f)
            except (OSError, ValueError):
                continue
            out.append({k: rec.get(k) for k in ("id", "test", "n", "title", "kind", "setups", "names", "rounds_n",
                                                "created", "state", "verdict")})
            if len(out) >= 50:
                break
        return out

    def load(self, rid):
        if not rid or not _ID.match(rid):
            return None
        with self.lock:
            cur = self.rec if (self.rec and self.rec.get("id") == rid) else None
        if cur:
            return self.refresh_real(cur)
        p = os.path.join(self.base, rid, "eval.json")
        try:
            with open(p) as f:
                rec = json.load(f)
        except (OSError, ValueError):
            return None
        rec["dir"] = os.path.join(self.base, rid)
        return self.refresh_real(rec)

    def refresh_real(self, rec):
        """A finished REAL run whose folder changed since (e.g. the WebRTC dump was uploaded later): recompute."""
        if rec.get("kind") != "real" or rec.get("state") not in ("done", "stopped"):
            return rec
        try:
            t_rec = os.path.getmtime(os.path.join(rec["dir"], "eval.json"))
            newest = max(os.path.getmtime(os.path.join(rec["dir"], f)) for f in os.listdir(rec["dir"])
                         if f.startswith(("webrtc-", "probe-", "observations")))
        except (OSError, ValueError):
            return rec
        if newest <= t_rec:
            return rec
        job = RealJob(self, rec, {})
        try:
            r = job.R.load_run(rec["dir"])
            for p in r["phases"]:
                if p.get("round", 0) >= 1 and p["arm"] in rec["setups"]:
                    cell = {"state": "done", "metrics": real_metrics(rec["test"], r, p, job.R),
                            "series": real_series(r, p), "phase": p["phase"]}
                    if rec.get("events") and TEST_BY_ID[rec["test"]]["real"].get("events"):
                        cell["timeline"] = real_timeline(rec["dir"], p, rec["events"], r)
                    rec["rounds"].setdefault(str(p["round"]), {})[p["arm"]] = cell
            rec["overall"] = overall(TEST_BY_ID[rec["test"]], "real", rec["rounds"], rec["setups"])
            rec["verdict"] = verdict(TEST_BY_ID[rec["test"]], "real", rec["rounds"])
            self.save(rec)
        except Exception:                                # noqa: BLE001  keep the saved numbers
            pass
        return rec

    def zip_bytes(self, rid):
        rec = self.load(rid)
        if not rec or not os.path.isdir(rec["dir"]):
            return None
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for root, _, files in os.walk(rec["dir"]):
                for fn in sorted(files):
                    p = os.path.join(root, fn)
                    if not os.path.islink(p):
                        z.write(p, os.path.join(rid, os.path.relpath(p, rec["dir"])))
        return buf.getvalue()

    # -- HTTP (shared by the dashboard and the stand-alone server)
    def http_get(self, path, query):
        """-> (code, content_type, body bytes, download filename or None)."""
        def js(code, obj):
            return code, "application/json", json.dumps(obj, default=str).encode(), None
        rid = (query.get("id") or [""])[0]
        if path == "/evaluate":
            try:
                with open(PAGE, "rb") as f:
                    return 200, "text/html; charset=utf-8", f.read(), None
            except OSError:
                return js(404, {"error": "evaluate.html missing"})
        if path == "/eval/state":
            return js(200, self.state())
        if path == "/eval/runs":
            return js(200, {"runs": self.runs()})
        if path == "/eval/run":
            rec = self.load(rid)
            return js(200, self.view(rec)) if rec else js(404, {"error": "no such run"})
        if path == "/eval/file":
            name = (query.get("name") or [""])[0]
            rec = self.load(rid)
            if not rec or name not in FILES:
                return js(404, {"error": "no such file"})
            try:
                with open(os.path.join(rec["dir"], name), "rb") as f:
                    data = f.read()
            except OSError:
                return js(404, {"error": "no such file"})
            ctype = "image/png" if name.endswith(".png") else "text/plain; charset=utf-8"
            return 200, ctype, data, None
        if path == "/eval/zip":
            data = self.zip_bytes(rid)
            return (200, "application/zip", data, f"{rid}.zip") if data else js(404, {"error": "no such run"})
        return js(404, {"error": "not found"})

    def http_post(self, path, body):
        fn = {"/eval/start": self.start, "/eval/stop": self.stop}.get(path)
        if not fn:
            return 404, {"error": "not found"}
        return fn(body)


# ------------------------------------------------------------------------------------------------ stand-alone server
def serve(port, bind, base):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import urllib.parse
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    ev = Evaluator(base, None, int(uid) if uid else None, int(gid) if gid else None, standalone=True)
    theme = os.path.join(HERE, "theme.css")

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, ctype, data, filename=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            if u.path in ("/", "/test", "/dashboard"):
                self.send_response(302)
                self.send_header("Location", "/evaluate")
                self.end_headers()
                return
            if u.path == "/theme.css":
                with open(theme, "rb") as f:
                    return self.send(200, "text/css; charset=utf-8", f.read())
            self.send(*ev.http_get(u.path, urllib.parse.parse_qs(u.query)))

        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0) or 0)
            try:
                body = json.loads(self.rfile.read(min(n, 65536)) or b"{}") if n <= 65536 else None
            except ValueError:
                body = None
            if body is None:
                return self.send(400, "application/json", b'{"error": "bad JSON"}')
            code, rep = ev.http_post(urllib.parse.urlsplit(self.path).path, body)
            self.send(code, "application/json", json.dumps(rep).encode())

    srv = ThreadingHTTPServer((bind, port), H)
    why = ev.lab_check()
    print(f"VeriQoS Evaluator: http://{'localhost' if bind in ('0.0.0.0', '') else bind}:{port}/evaluate")
    print(f"Results are saved in {base}")
    if why:
        print(f"LAB tests cannot run yet: {why}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if ev.job and ev.rec and ev.rec["state"] == "running":
            ev.job.stop()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="the Evaluator page on its own (LAB tests), for an evaluator's machine")
    s.add_argument("--port", type=int, default=8080)
    s.add_argument("--bind", default="0.0.0.0")
    s.add_argument("--dir", default=os.path.join(ROOT, "results", "evaluator"), help="where results are saved")
    m = sub.add_parser("lab-metrics", help="one finished lab run -> the test's numbers (JSON)")
    m.add_argument("test", choices=list(TEST_BY_ID))
    m.add_argument("rundir")
    a = p.parse_args()
    if a.cmd == "lab-metrics":
        print(json.dumps(lab_metrics(a.test, a.rundir)))
    else:
        serve(a.port, a.bind, os.path.abspath(a.dir))


if __name__ == "__main__":
    main()
