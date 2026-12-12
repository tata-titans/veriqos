#!/usr/bin/env python3
"""Compare the arms of one or more "Prioritise my call" A/B runs (tools/intent_ab.py, docs/INTENT_AB_TEST.md).

    python3 tools/intent_ab_report.py RUN_DIR [RUN_DIR ...] [--out report.md]

A run folder holds what tools/intent_ab.py wrote on the gateway, plus, copied in by hand:
  probe-<role>-*.csv   from tools/ab_probe.py on each test device (role inside the file)
  webrtc-<role>.txt    optional: chrome://webrtc-internals "Create dump" from the call device (rename it)
  observations.csv     optional: the observers' blind ratings per phase number

Method (fixed before any data, see the runbook):
  * per phase: only the scored part (after --settle-s); all probe samples moved onto the gateway clock
    with the offset each probe measured against GET /health;
  * per arm: median over phases [min - max] (n phases);
  * paired by round: prio - auto (and auto - off, prio - off). Median difference, rounds better, and an
    exact two-sided sign-flip test over the rounds (small n: read it as a guide, not a proof);
  * verdict on the two PRIMARY metrics only, prio vs auto (rule revised 30 Nov 2026, before any data):
      latency: the call's own round trip (WebRTC candidate pair), or the UDP probe's p95 if no dump;
      quality: the call's received video bitrate (WebRTC);
    with the bulk-download guardrail. Everything printed is MEASURED; no number is estimated or filled in.
"""
import argparse, csv, glob, gzip, itertools, json, math, os, re, statistics
from datetime import datetime

PRIMARY_LAT = ("call.webrtc_rtt_ms", "call.udp_p95_ms", "call.http_p95_ms")   # the call's own RTT; a probe only if no dump
# (http = the browser probe of the dashboard's Test page: small HTTPS requests, TCP, so NOT in the UDP priority lane)
PRIMARY_VID = "call.webrtc_video_kbps"
PRIMARIES = set(PRIMARY_LAT) | {PRIMARY_VID}
MIN_GAIN_MS = 10.0
MIN_GAIN_RATIO = 1.15
QUEUED_OK_PCT = 20.0
GUARD_RATIO = 0.75
HELD_OK = 90.0
PAIRS = [("prio", "auto"), ("auto", "off"), ("prio", "off"), ("ml", "off"), ("ml", "rules"), ("rules", "off"),
         ("ml", "auto"), ("prio", "ml"),                    # last two: the 4-arm test (off / auto / ml / prio)
         ("auto", "cake"), ("auto", "cakelow"), ("auto", "cakemid"), ("cake", "off"),   # line-drop test
         ("ml", "cake"), ("prio", "cake")]                                               # one-laptop test
ALL_ARMS = ("off", "cake", "cakemid", "cakelow", "auto", "prio", "rules", "ml")   # rules / ml: classifier impact test
# Line-drop test rule (docs/LINE_DROP_TEST.md, fixed 9 Dec 2026 before any data)
# (revised 9 Dec 2026 after an outside review, still before any data: windows scored from the step, excess p95)
DROP_GAIN_MS = 100.0      # VeriQoS vs plain CAKE on the slow line: call excess p95 RTT at least 100 ms lower...
DROP_FREEZE_SLACK_S = 0.2  # ...and frozen video not more (0.2 s tolerance, median paired difference)
LOW_GAIN_RATIO = 1.5      # VeriQoS vs safe-low CAKE after the line returns: bulk goodput at least 1.5x...
LOW_RTT_SLACK_MS = 30.0   # ...with slow-line excess p95 RTT at most 30 ms worse
DROP_N_MIN = 4            # rounds with data in both arms
RECOVER_MARGIN_MS = 100.0  # "recovered" = RTT within 100 ms of the same phase's before-drop median...
RECOVER_HOLD_S = 10.0     # ...for 10 s in a row
REFILL_SHARE = 0.80       # download "back" = all traffic >= 80% of the normal line speed...
REFILL_HOLD_S = 5.0       # ...for 5 s in a row
# Hotspot-dip discard (added 9 Dec 2026, before any data): a second is "outside" when the gateway's own probe RTT is
# at least DIP_EXCESS_MS above the run's before-drop median while the emulated line's queue AND every CAKE queue hold
# less than DIP_QUEUE_MS: the delay then sat in the real hotspot/ISP, which no arm controls. A phase with outside
# seconds >= max(DIP_MIN_S, DIP_SHARE x its scored seconds) is spoiled, and its whole round is left out of the rule.
DIP_EXCESS_MS = 100.0
DIP_QUEUE_MS = 20.0
DIP_SHARE = 0.10
DIP_MIN_S = 6
# One-laptop test rule (docs/ONE_LAPTOP_TEST.md, fixed 9 Dec 2026 before any data): call and download on the SAME
# laptop, nothing else on the network. Each VeriQoS setup against plain CAKE, round by round, on the call's own
# WebRTC stats. A round is BETTER if at least one of these is better by its margin and none is worse by it:
# RTT >= MIN_GAIN_MS lower, received video bitrate >= MIN_GAIN_RATIO x, frozen video >= ONE_FREEZE_S less.
# WINS = better in all rounds but at most one (>= ONE_N_MIN rounds); LOSES = worse in all but at most one.
ONE_N_MIN = 4
ONE_FREEZE_S = 1.0
ONE_RUNNING_PCT = 80.0     # a phase counts only if the laptop's download/upload ran >= 80% of its scored seconds
ONE_RUNNING_MBIT = 0.2     # ...at >= 0.2 Mbit/s in that second
ONE_QUIC_MBIT = 0.5        # a prio phase with >= 0.5 Mbit/s of QUIC (UDP 443) on the laptop: download was boosted too
ONE_GUARD_RATIO = 0.5      # guardrail: the laptop's download/upload keeps >= 50% of what it had with plain CAKE
ROLE_ORDER = ["call", "p1", "p2", "p3", "p4", "game", "stream", "stream2", "stream3", "bulk", "others"]
# Two-player cloud game test (docs/CLOUD_GAME_2P_TEST.md, fixed 12 Dec 2026 before any data): two devices, each
# playing a cloud game (WebRTC in Chrome) with a background download. The one-laptop rule above, applied to each
# player's game in each round: every (round, player) is one comparison of a VeriQoS setup with plain CAKE.
PLAYER_NAME = {"p1": "Player 1", "p2": "Player 2", "p3": "Player 3", "p4": "Player 4"}
HIDDEN_WARN_PCT = 10.0     # a player's test page hidden for >= 10% of a phase's scored time: warned (not left out)


# ---------------------------------------------------------------- small statistics
def pct(xs, q):
    """Nearest-rank percentile: every value reported was really measured."""
    s = sorted(xs)
    if not s:
        return None
    return s[max(0, min(len(s) - 1, math.ceil(q / 100 * len(s)) - 1))]


def med(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def jitter(pairs):
    """pairs: [(t, rtt)] of ONE target -> mean |difference| of consecutive round trips (ms)."""
    v = [r for _, r in sorted(pairs)]
    return statistics.mean(abs(b - a) for a, b in zip(v, v[1:])) if len(v) >= 2 else None


def sign_flip_p(diffs):
    """Exact two-sided paired permutation test: share of the 2^n sign patterns whose |sum| >= observed."""
    d = [x for x in diffs if x is not None and x != 0]
    n = len(d)
    if n == 0:
        return None
    if n > 16:
        return None
    obs = abs(sum(d))
    hits = sum(1 for signs in itertools.product((1, -1), repeat=n)
               if abs(sum(s * x for s, x in zip(signs, d))) >= obs - 1e-9)
    return hits / 2 ** n


def load_json(path):
    with open(path, "rb") as f:
        data = f.read()
    if data[:2] == b"\x1f\x8b":                  # newer Chrome: "Compress result" saves the dump gzipped
        data = gzip.decompress(data)
    return json.loads(data)


def r(x, n=1):
    return None if x is None else round(x, n)


# ---------------------------------------------------------------- loading
def read_probe(path):
    meta, rows = {}, []
    with open(path, newline="") as f:
        first = f.readline()
        if first.startswith("#"):
            meta = json.loads(first[1:].strip())
        else:
            f.seek(0)
        for row in csv.DictReader(f):
            try:
                row["t"] = float(row["t"])
            except (TypeError, ValueError):
                continue
            row["lost"] = row.get("lost") in ("1", 1)
            v = row.get("value")
            row["value"] = float(v) if v not in (None, "") else None
            rows.append(row)
    return meta, rows


def probe_offset(rows):
    """Gateway clock - device clock, in s: median of the readings (and their spread in ms)."""
    offs = [x["value"] for x in rows if x["kind"] == "clock" and x["value"] is not None]
    if not offs:
        return None, None
    return statistics.median(offs) / 1000, max(offs) - min(offs)


def parse_time(s):
    if isinstance(s, (int, float)):
        return float(s) / (1000 if s > 1e11 else 1)
    s = str(s).strip()
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        pass
    m = re.match(r"\w{3} (\w{3} \d{1,2} \d{4} \d{2}:\d{2}:\d{2}) GMT([+-]\d{4})", s)   # JS Date.toString()
    if m:
        return datetime.strptime(m[1] + " " + m[2], "%b %d %Y %H:%M:%S %z").timestamp()
    raise ValueError(f"unknown time format: {s[:40]}")


def read_webrtc(path):
    """chrome://webrtc-internals dump -> {stats id: {"type", "series": {name: [(t, value)]}}}.
    Each stat is stored as startTime, endTime and a JSON list of values sampled evenly in between."""
    doc = load_json(path)
    groups = {}
    for pc_id, pc in (doc.get("PeerConnections") or {}).items():
        for key, s in (pc.get("stats") or {}).items():
            sid, _, name = key.rpartition("-")
            if not sid:
                continue
            vals = s.get("values")
            if isinstance(vals, str):
                try:
                    vals = json.loads(vals)
                except ValueError:
                    continue
            if not vals:
                continue
            try:
                t0, t1 = parse_time(s["startTime"]), parse_time(s["endTime"])
            except (KeyError, ValueError):
                continue
            n = len(vals)
            ts = [t0 + (t1 - t0) * i / (n - 1) for i in range(n)] if n > 1 else [t1]
            g = groups.setdefault(f"{pc_id}/{sid}", {"type": s.get("statsType"), "series": {}})
            g["series"][name] = list(zip(ts, vals))
            if s.get("statsType"):
                g["type"] = s["statsType"]
    for g in groups.values():
        k = g["series"].get("kind") or g["series"].get("mediaType")
        g["kind"] = k[-1][1] if k else None
    return groups


def load_run(d):
    run = {"dir": d, "warnings": []}
    run["setup"] = load_json(os.path.join(d, "setup.json"))
    run["phases"] = load_json(os.path.join(d, "phases.json"))
    run["samples"] = []
    sp = os.path.join(d, "samples.jsonl")
    if os.path.exists(sp):
        with open(sp) as f:
            run["samples"] = [json.loads(x) for x in f if x.strip()]
    run["probes"] = {}
    for path in sorted(glob.glob(os.path.join(d, "probe-*.csv"))):
        meta, rows = read_probe(path)
        role = meta.get("role") or os.path.basename(path)[6:].split("-")[0]
        off, spread = probe_offset(rows)
        if off is None:
            run["warnings"].append(f"{os.path.basename(path)}: no clock readings; assumed same clock as the gateway")
            off = 0.0
        elif spread > 500:
            run["warnings"].append(f"{os.path.basename(path)}: clock offset moved {spread:.0f} ms during the run")
        for x in rows:
            x["t"] += off
        p = run["probes"].setdefault(role, {"rows": [], "files": [], "offset_ms": []})
        p["rows"].extend(rows)
        p["files"].append(os.path.basename(path))
        p["offset_ms"].append(round(off * 1000, 1))
    run["webrtc"] = {}
    for path in sorted(glob.glob(os.path.join(d, "webrtc-*"))):
        # webrtc-<role>.txt, or several dumps of one role: webrtc-<role>-<tag>.txt (two-player test: one per round).
        # Dumps of one role are merged: each stream is kept apart (file name in its key) and webrtc_metrics picks, per
        # phase, the stream with the most packets in that phase, so overlapping dumps do not count anything twice.
        role = re.sub(r"^webrtc-|\.(json|txt)$", "", os.path.basename(path)).split("-")[0]
        try:
            g = read_webrtc(path)
        except (ValueError, OSError) as e:
            run["warnings"].append(f"{os.path.basename(path)}: not readable ({e})")
            continue
        off = run["probes"].get(role, {}).get("offset_ms")
        if not off:
            run["warnings"].append(f"{os.path.basename(path)}: no probe from role '{role}' for its clock; assumed "
                                   f"same clock as the gateway")
        shift = (off[0] / 1000) if off else 0.0
        for grp in g.values():
            for name in grp["series"]:
                grp["series"][name] = [(t + shift, v) for t, v in grp["series"][name]]
        run["webrtc"].setdefault(role, {}).update({f"{os.path.basename(path)}:{k}": v for k, v in g.items()})
    run["lineq"] = {}
    for path in sorted(glob.glob(os.path.join(d, "lineq_*.jsonl"))):
        try:
            idx = int(re.sub(r"\D", "", os.path.basename(path)))
            with open(path) as f:
                run["lineq"][idx] = [json.loads(x) for x in f if x.strip()]
        except (ValueError, OSError):
            run["warnings"].append(f"{os.path.basename(path)}: not readable")
    run["obs"] = {}
    op = os.path.join(d, "observations.csv")
    if os.path.exists(op):
        with open(op, newline="") as f:
            for row in csv.DictReader(f):
                try:
                    run["obs"][int(row["phase"])] = row
                except (KeyError, ValueError):
                    pass
    return run


# ---------------------------------------------------------------- per-phase metrics
def probe_metrics(rows, t0, t1):
    out = {}
    win = [x for x in rows if t0 <= x["t"] < t1]
    for kind in ("udp", "icmp", "hop", "http"):
        k = [x for x in win if x["kind"] == kind]
        if not k:
            continue
        ok = [x["value"] for x in k if not x["lost"] and x["value"] is not None]
        lost = sum(1 for x in k if x["lost"])
        out[f"{kind}_loss_pct"] = r(100 * lost / len(k), 2)
        out[f"{kind}_n"] = len(k)
        if ok:
            out[f"{kind}_med_ms"] = r(statistics.median(ok))
            out[f"{kind}_p95_ms"] = r(pct(ok, 95))
            if kind == "udp":
                out["udp_p99_ms"] = r(pct(ok, 99))
                out["udp_over150_pct"] = r(100 * sum(1 for v in ok if v > 150) / len(ok), 2)
                js = []
                for tgt in sorted({x["target"] for x in k}):
                    j = jitter([(x["t"], x["value"]) for x in k if x["target"] == tgt and not x["lost"]
                                and x["value"] is not None])
                    if j is not None:
                        js.append(j)
                out["udp_jitter_ms"] = r(statistics.mean(js), 2) if js else None
    hid = [x["value"] for x in win if x["kind"] == "hidden" and x["value"] is not None]
    if hid:                        # two-player test: the page reports every few seconds whether its tab is hidden
        out["page_hidden_pct"] = r(100.0 * sum(1 for v in hid if v >= 0.5) / len(hid), 1)
    for kind in ("dl", "ul"):
        v = [x["value"] for x in win if x["kind"] == kind and x["value"] is not None]
        if v:
            out[f"{kind}_med_mbit"] = r(statistics.median(v), 2)
            out[f"{kind}_p10_mbit"] = r(pct(v, 10), 2)
            if t1 > t0:            # one-laptop test: was it really running? (one reading per second, or per upload)
                secs = {int(x["t"]) for x in win if x["kind"] == kind and (x["value"] or 0) >= ONE_RUNNING_MBIT}
                if kind == "ul":   # one reading per finished upload: it covered the seconds since the previous one
                    ts = sorted(x["t"] for x in win if x["kind"] == kind and (x["value"] or 0) >= ONE_RUNNING_MBIT)
                    prev = t0
                    for t in ts:
                        secs.update(range(int(max(prev, t - 30)), int(t) + 1))
                        prev = t
                out[f"{kind}_on_pct"] = r(min(100.0, 100.0 * len(secs) / max(1.0, t1 - t0)), 1)
    return out


def webrtc_metrics(groups, t0, t1):
    """Picks, per media kind, the inbound stream that received most packets in the window."""
    def win(series):
        return [(t, v) for t, v in series if t0 <= t < t1 and isinstance(v, (int, float))]

    def delta(series):
        w = win(series)
        return (w[-1][1] - w[0][1]) if len(w) >= 2 else None

    out = {}
    for kind in ("audio", "video"):
        cands = [g for g in groups.values() if g["type"] == "inbound-rtp" and g["kind"] == kind]
        if not cands:
            continue
        g = max(cands, key=lambda g: delta(g["series"].get("packetsReceived", [])) or 0)
        s = g["series"]
        rx, lost = delta(s.get("packetsReceived", [])), delta(s.get("packetsLost", []))
        j = [v * 1000 for _, v in win(s.get("jitter", []))]
        if j:
            out[f"{kind}_jitter_ms"] = r(statistics.median(j), 1)
        if rx is not None and lost is not None and rx + lost > 0:
            out[f"{kind}_loss_pct"] = r(100 * max(0, lost) / (rx + max(0, lost)), 2)
        if kind == "audio":
            cs, ts = delta(s.get("concealedSamples", [])), delta(s.get("totalSamplesReceived", []))
            if cs is not None and ts:
                out["audio_concealed_pct"] = r(100 * cs / ts, 2)
        else:
            fps = [v for _, v in win(s.get("framesPerSecond", []))]
            if fps:
                out["video_fps"] = r(statistics.median(fps), 1)
            w = win(s.get("bytesReceived", []))
            if len(w) >= 2 and w[-1][0] > w[0][0]:
                out["video_kbps"] = r((w[-1][1] - w[0][1]) * 8 / 1000 / (w[-1][0] - w[0][0]), 0)
            hts = [v for _, v in win(s.get("frameHeight", []))]
            if hts:
                out["video_height"] = statistics.median(hts)
            fz, fd = delta(s.get("freezeCount", [])), delta(s.get("totalFreezesDuration", []))
            if fz is not None:
                out["video_freezes"] = fz
            if fd is not None:
                out["video_freeze_s"] = r(fd, 2)
    pairs = [g for g in groups.values() if g["type"] == "candidate-pair"]
    if pairs:
        g = max(pairs, key=lambda g: delta(g["series"].get("bytesReceived", [])) or 0)
        rtt = [v * 1000 for _, v in win(g["series"].get("currentRoundTripTime", []))]
        if rtt:
            out["rtt_ms"] = r(statistics.median(rtt), 1)
            out["rtt_p95_ms"] = r(pct(rtt, 95), 1)
    return out


def webrtc_rtt_series(groups, t0, t1):
    """The call's RTT samples (t, ms) from the candidate pair that carried most bytes in [t0, t1)."""
    pairs = [g for g in groups.values() if g["type"] == "candidate-pair"]
    if not pairs:
        return []

    def got(g):
        w = [(t, v) for t, v in g["series"].get("bytesReceived", []) if t0 <= t < t1 and isinstance(v, (int, float))]
        return (w[-1][1] - w[0][1]) if len(w) >= 2 else 0
    g = max(pairs, key=got)
    return [(t, v * 1000) for t, v in g["series"].get("currentRoundTripTime", [])
            if t0 <= t < t1 and isinstance(v, (int, float))]


def num(v):
    v = (v or "").strip().lower()
    if v in ("yes", "y"):
        return 1.0
    if v in ("no", "n"):
        return 0.0
    try:
        return float(v)
    except ValueError:
        return None


def tin_lane(queue_doc, t0, t1, lane_idx):
    """Mean Mbit/s and drops of the priority lane per direction, from CAKE's per-class counters."""
    out = {}
    for d, pts in ((queue_doc or {}).get("series") or {}).items():
        w = [p for p in pts if t0 <= p.get("t", 0) < t1 and not p.get("gap")]
        mb = [p["mbit"][lane_idx] for p in w if p.get("mbit") and len(p["mbit"]) > lane_idx
              and p["mbit"][lane_idx] is not None]
        dr = [p["drops"][lane_idx] for p in w if p.get("drops") and len(p["drops"]) > lane_idx
              and p["drops"][lane_idx] is not None]
        if mb:
            out[f"lane_{d}_mbit"] = r(statistics.mean(mb), 3)
        if dr:
            out[f"lane_{d}_drops"] = sum(dr)
        dl = [p["delay"][lane_idx] for p in w if p.get("delay") and len(p["delay"]) > lane_idx
              and p["delay"][lane_idx] is not None]
        other = [max(x for i, x in enumerate(p["delay"]) if i != lane_idx and x is not None) for p in w
                 if p.get("delay") and any(x is not None for i, x in enumerate(p["delay"]) if i != lane_idx)]
        if dl:
            out[f"lane_{d}_delay_ms"] = r(statistics.median(dl), 2)      # CAKE's own per-class average delay
        if other:
            out[f"other_{d}_delay_ms"] = r(statistics.median(other), 2)  # worst of the other classes
        bk = [sum(x or 0 for x in p["backlog"]) for p in w if p.get("backlog")]
        if bk:
            # share of 1 s samples where CAKE held a queue: if this is ~0, the bottleneck was elsewhere
            # (phone, ISP, Wi-Fi) and no CAKE setting, priority included, could change the delay
            out[f"cake_queued_{d}_pct"] = r(100 * sum(1 for x in bk if x > 0) / len(bk), 1)
    return out


def slow_window(ph):
    """(t from, t to) of the slow part of a phase with line steps: from the first step below the normal speed to the
    next step (or the phase end), not before scoring starts. None without steps."""
    st = [x for x in (ph.get("line_steps") or []) if x.get("ok", True)]
    if not st:
        return None
    top = max(x["mbit"] for x in st)
    i = next((k for k, x in enumerate(st) if x["mbit"] < top), None)
    if i is None:
        return None
    t0 = max(st[i]["t"], ph["t_score_from"])
    t1 = st[i + 1]["t"] if i + 1 < len(st) else ph["t_end"]
    return (t0, t1) if t1 > t0 else None


def phase_metrics(run, ph):
    t0, t1 = ph["t_score_from"], ph["t_end"]
    m = {"phase": ph["phase"], "round": ph["round"], "arm": ph["arm"], "label": ph.get("label"),
         "intent_held_pct": ph.get("intent_held_pct"),
         "intent_state": (ph.get("intent_ledger") or {}).get("state")}
    for role, p in run["probes"].items():
        for k, v in probe_metrics(p["rows"], t0, t1).items():
            m[f"{role}.{k}"] = v
    smp = [s for s in run["samples"] if s.get("phase") == ph["phase"] and t0 <= s["t"] < t1]
    roles = sorted({k for s in smp for k in (s.get("roles") or {})})
    for role in roles:
        down = [s["roles"][role].get("down_mbit") for s in smp if role in (s.get("roles") or {})]
        up = [s["roles"][role].get("up_mbit") for s in smp if role in (s.get("roles") or {})]
        down, up = [x for x in down if x is not None], [x for x in up if x is not None]
        if down:
            m[f"{role}.gw_down_med_mbit"] = r(statistics.median(down), 2)
            m[f"{role}.gw_down_p10_mbit"] = r(pct(down, 10), 2)
            m[f"{role}.gw_down_mean_mbit"] = r(sum(down) / len(down), 2)
        if up:
            m[f"{role}.gw_up_med_mbit"] = r(statistics.median(up), 2)
    for role, ips in (run["setup"].get("roles") or {}).items():     # share of samples auto-protected (rules/ml arms)
        hits = [any(str(x).split(" ")[0] in ips for x in (s.get("auto_protected") or [])) for s in smp]
        if hits:
            m[f"{role}.auto_lane_pct"] = r(100.0 * sum(hits) / len(hits), 1)
    lf = [s["laptop_flows"] for s in smp if s.get("laptop_flows")]
    if lf:                                          # one-laptop test: the call laptop's traffic by protocol
        m["call.quic_med_mbit"] = r(statistics.median(x["quic_kbps"] for x in lf) / 1000, 2)
        tot = [x["udp_kbps"] + x["tcp_kbps"] for x in lf]
        if sum(tot) > 0:
            m["call.udp_share_pct"] = r(100.0 * sum(x["udp_kbps"] for x in lf) / sum(tot), 1)
    for p in sorted({k for s in smp for k in (s.get("player_flows") or {})}):   # two-player test, per device
        pf = [s["player_flows"][p] for s in smp if p in (s.get("player_flows") or {})]
        m[f"{p}.quic_med_mbit"] = r(statistics.median(x["quic_kbps"] for x in pf) / 1000, 2)
        tot = [x["udp_kbps"] + x["tcp_kbps"] for x in pf]
        if sum(tot) > 0:
            m[f"{p}.udp_share_pct"] = r(100.0 * sum(x["udp_kbps"] for x in pf) / sum(tot), 1)
        gm = [x["game"]["label"] for x in pf if x.get("game")]     # what the detector called the game's stream
        if gm:
            m[f"{p}.game_seen_pct"] = r(100.0 * sum(lab == "interactive" for lab in gm) / len(gm), 1)
            m[f"{p}.game_rt_pct"] = r(100.0 * sum(lab in ("interactive", "video_call") for lab in gm) / len(gm), 1)
        dl = [x["dl"] for x in pf if x.get("dl")]
        if dl:
            m[f"{p}.dl_seen_pct"] = r(100.0 * sum(lab == "bulk" for lab in dl) / len(dl), 1)
    lim = [s["limits_mbit"]["down"] for s in smp if (s.get("limits_mbit") or {}).get("down") is not None]
    pol = [s.get("policy") or {} for s in smp]
    if lim and not any(p.get("experiment") == "none" for p in pol):
        m["gw.limit_down_med_mbit"] = r(statistics.median(lim), 2)
    tag = f"{ph['phase']:02d}_{ph['arm']}"
    try:
        pts = load_json(os.path.join(run["dir"], f"metrics_{tag}.json")).get("points", [])
        w = [p for p in pts if t0 <= p["t"] < t1]
        tot = [(p.get("mbit") or {}).get("down") for p in w]
        if [x for x in tot if x is not None]:
            m["gw.total_down_med_mbit"] = r(med(tot), 2)
            tv = [x for x in tot if x is not None]
            m["gw.total_down_mean_mbit"] = r(sum(tv) / len(tv), 2)
        rt = [p.get("rtt_ms") for p in w]
        if [x for x in rt if x is not None]:
            m["gw.own_probe_rtt_med_ms"] = r(med(rt), 1)
            m["gw.own_probe_rtt_p95_ms"] = r(pct([x for x in rt if x is not None], 95), 1)
    except (OSError, ValueError):
        pass
    try:
        q = load_json(os.path.join(run["dir"], f"queue_{tag}.json"))
        lane = (q.get("lane") or {}).get("tin", 2)
        for k, v in tin_lane(q, t0, t1, lane).items():
            m[f"gw.{k}"] = v
    except (OSError, ValueError):
        pass
    for role, g in run["webrtc"].items():
        for k, v in webrtc_metrics(g, t0, t1).items():
            m[f"{role}.webrtc_{k}"] = v
    sw = slow_window(ph) if run["setup"].get("players") else None
    if sw:                         # two-player test: the game's round trip while the line is slow (the drop's effect)
        for role, g in run["webrtc"].items():
            v = webrtc_metrics(g, *sw).get("rtt_ms")
            if v is not None:
                m[f"{role}.webrtc_slow_rtt_ms"] = v
    ob = run["obs"].get(ph["phase"])
    if ob:
        for k in ("call_quality_1to5", "call_freeze_or_robot_voice", "youtube_buffering", "game_lag_1to5"):
            v = num(ob.get(k))
            if v is not None:
                m[f"obs.{k}"] = v
    return m


# ---------------------------------------------------------------- metric labels
LABELS = {
    "lane_down_delay_ms": ("priority class delay, download (CAKE)", "ms", "lower"),
    "lane_up_delay_ms": ("priority class delay, upload (CAKE)", "ms", "lower"),
    "other_down_delay_ms": ("other classes' worst delay, download (CAKE)", "ms", "lower"),
    "other_up_delay_ms": ("other classes' worst delay, upload (CAKE)", "ms", "lower"),
    "auto_lane_pct": ("in the priority lane by automatic protection", "% of samples", None),
    "udp_med_ms": ("UDP to internet, median RTT", "ms", "lower"),
    "udp_p95_ms": ("UDP to internet, p95 RTT", "ms", "lower"),
    "udp_p99_ms": ("UDP to internet, p99 RTT", "ms", "lower"),
    "udp_jitter_ms": ("UDP jitter (mean change between replies)", "ms", "lower"),
    "udp_loss_pct": ("UDP loss (no reply in 2 s)", "%", "lower"),
    "udp_over150_pct": ("UDP replies over 150 ms (lag spikes)", "%", "lower"),
    "icmp_med_ms": ("ping to internet, median (NOT in the lane)", "ms", "lower"),
    "icmp_p95_ms": ("ping to internet, p95 (NOT in the lane)", "ms", "lower"),
    "icmp_loss_pct": ("ping loss (NOT in the lane)", "%", "lower"),
    "hop_med_ms": ("Wi-Fi hop to gateway, median", "ms", "lower"),
    "http_med_ms": ("HTTPS request to internet, median (browser probe)", "ms", "lower"),
    "http_p95_ms": ("HTTPS request to internet, p95 (browser probe)", "ms", "lower"),
    "http_loss_pct": ("HTTPS requests failed (browser probe)", "%", "lower"),
    "hop_p95_ms": ("Wi-Fi hop to gateway, p95", "ms", "lower"),
    "dl_med_mbit": ("download on the device, median", "Mbit/s", "higher"),
    "dl_p10_mbit": ("download on the device, p10 (slow seconds)", "Mbit/s", "higher"),
    "dl_on_pct": ("download running (in-browser)", "% of scored s", None),
    "ul_med_mbit": ("upload from the device, median", "Mbit/s", "higher"),
    "ul_p10_mbit": ("upload from the device, p10", "Mbit/s", "higher"),
    "ul_on_pct": ("upload running (in-browser)", "% of scored s", None),
    "quic_med_mbit": ("QUIC (UDP 443) traffic on the call laptop, median", "Mbit/s", None),
    "page_hidden_pct": ("test page hidden (Chrome may slow it)", "% of scored time", "lower"),
    "game_seen_pct": ("game detected as a game", "% of samples", "higher"),
    "game_rt_pct": ("game detected as real-time (game or call)", "% of samples", "higher"),
    "dl_seen_pct": ("download detected as a download", "% of samples", "higher"),
    "udp_share_pct": ("share of the call laptop's traffic on UDP", "%", None),
    "gw_down_med_mbit": ("gateway-seen download, median", "Mbit/s", "higher"),
    "gw_down_p10_mbit": ("gateway-seen download, p10", "Mbit/s", "higher"),
    "gw_up_med_mbit": ("gateway-seen upload, median", "Mbit/s", None),
    "webrtc_audio_jitter_ms": ("call audio jitter (WebRTC)", "ms", "lower"),
    "webrtc_audio_loss_pct": ("call audio packet loss (WebRTC)", "%", "lower"),
    "webrtc_audio_concealed_pct": ("call audio concealed (glitches, WebRTC)", "%", "lower"),
    "webrtc_video_jitter_ms": ("call video jitter (WebRTC)", "ms", "lower"),
    "webrtc_video_loss_pct": ("call video packet loss (WebRTC)", "%", "lower"),
    "webrtc_video_fps": ("call video frames/s received (WebRTC)", "fps", "higher"),
    "webrtc_video_kbps": ("call video bitrate received (WebRTC)", "kbit/s", "higher"),
    "webrtc_video_height": ("call video height received (WebRTC)", "px", "higher"),
    "webrtc_video_freezes": ("call video freezes (WebRTC)", "count", "lower"),
    "webrtc_video_freeze_s": ("call video frozen time (WebRTC)", "s", "lower"),
    "webrtc_rtt_ms": ("call RTT (WebRTC candidate pair)", "ms", "lower"),
    "webrtc_rtt_p95_ms": ("call RTT p95 (WebRTC candidate pair)", "ms", "lower"),
    "webrtc_slow_rtt_ms": ("call RTT while the line is slow (WebRTC)", "ms", "lower"),
    "excess_p95_ms": ("p95 RTT above the same phase's before-drop median", "ms", "lower"),
    "gw_down_mean_mbit": ("gateway-seen download, mean (goodput)", "Mbit/s", "higher"),
    "total_down_mean_mbit": ("all traffic down through gateway, mean", "Mbit/s", "higher"),
    "own_probe_rtt_p95_ms": ("gateway's own probe RTT (whole line), p95", "ms", "lower"),
    "recover_call_s": ("seconds until the call's RTT is back to normal after the drop", "s", "lower"),
    "recover_gw_s": ("seconds until the gateway's probe RTT is back to normal after the drop", "s", "lower"),
    "refill_s": ("seconds until downloads use the line again after it comes back", "s", "lower"),
    "limit_down_med_mbit": ("VeriQoS download limit, median", "Mbit/s", None),
    "total_down_med_mbit": ("all traffic down through gateway, median", "Mbit/s", None),
    "own_probe_rtt_med_ms": ("gateway's own probe RTT (whole line), median", "ms", "lower"),
    "cake_queued_down_pct": ("CAKE held a download queue (seconds)", "%", None),
    "cake_queued_up_pct": ("CAKE held an upload queue (seconds)", "%", None),
    "lane_down_mbit": ("priority lane traffic, download", "Mbit/s", None),
    "lane_up_mbit": ("priority lane traffic, upload", "Mbit/s", None),
    "lane_down_drops": ("priority lane drops, download", "packets", "lower"),
    "lane_up_drops": ("priority lane drops, upload", "packets", "lower"),
    "call_quality_1to5": ("observer: call quality (1-5)", "score", "higher"),
    "call_freeze_or_robot_voice": ("observer: call freezes / robot voice", "count", "lower"),
    "youtube_buffering": ("observer: YouTube buffering", "count", "lower"),
    "game_lag_1to5": ("observer: game lag felt (1 = none, 5 = unplayable)", "score", "lower"),
}


def label(key):
    role, _, k = key.partition(".")
    lab, unit, better = LABELS.get(k, (k, "", None))
    if role in PLAYER_NAME:        # two-player test: the WebRTC stream is the cloud game, not a call
        lab = lab.replace("call laptop", "device").replace("call ", "game ")
    who = {"gw": "gateway", "obs": "blind rating", **PLAYER_NAME}.get(role, f"{role} device")
    return f"{who} · {lab}", unit, better


def order_key(key):
    role, _, k = key.partition(".")
    ri = ROLE_ORDER.index(role) if role in ROLE_ORDER else (len(ROLE_ORDER) + (role == "gw") + 2 * (role == "obs"))
    ki = list(LABELS).index(k) if k in LABELS else 99
    return (key not in PRIMARIES, ri, role, ki)


# ---------------------------------------------------------------- comparison
def cell(vals):
    v = [x for x in vals if x is not None]
    if not v:
        return "–"
    return f"{statistics.median(v):g} [{min(v):g}–{max(v):g}] ({len(v)})"


def paired(rows, key, a, b, better):
    by = {}
    for m in rows:
        by.setdefault(m["round"], {})[m["arm"]] = m.get(key)
    diffs = [x[a] - x[b] for x in by.values() if x.get(a) is not None and x.get(b) is not None]
    if not diffs:
        return None
    if better == "lower":
        good = sum(1 for d in diffs if d < 0)
    elif better == "higher":
        good = sum(1 for d in diffs if d > 0)
    else:
        good = None
    return {"n": len(diffs), "median_diff": statistics.median(diffs), "better": good, "p": sign_flip_p(diffs),
            "diffs": diffs}


def ratio(rows, key, a, b):
    by = {}
    for m in rows:
        by.setdefault(m["round"], {})[m["arm"]] = m.get(key)
    rs = [x[a] / x[b] for x in by.values() if x.get(a) is not None and x.get(b)]
    return (statistics.median(rs), len(rs)) if rs else (None, 0)


def judge_latency(rows, n_min, a="prio", b="auto"):
    """-> (state, text) for the call's round trip; state in helps / hurts / none / few / nodata."""
    key, pr = None, None
    # The classifier protects the call's own flow (host, proto, port), never a probe's, so a probe would only
    # measure the best-effort lane: with a rules/ml arm the call's own RTT (WebRTC dump) is the only primary.
    keys = PRIMARY_LAT[:1] if {a, b} & {"rules", "ml"} else PRIMARY_LAT
    for k in keys:                              # the call's own RTT when the dump covers enough rounds
        pr = paired(rows, k, a, b, "lower")
        if pr and pr["n"] >= n_min:
            key = k
            break
    if not key:
        pr = next((x for x in (paired(rows, k, a, b, "lower") for k in keys) if x), None)
        if not pr:
            return "nodata", ("latency: no data (upload the call's webrtc-internals dump: with automatic protection "
                              "only the call's own flow is protected, so a probe cannot show it)"
                              if keys is not PRIMARY_LAT else "latency: no data")
        return "few", f"latency: too few rounds ({pr['n']} < {n_min})"
    name = {PRIMARY_LAT[0]: "call RTT (WebRTC)", PRIMARY_LAT[1]: "UDP probe p95"}.get(key, "browser HTTPS probe p95")
    gain, p, worse = -pr["median_diff"], (pr["p"] if pr["p"] is not None else 1.0), pr["n"] - pr["better"]
    txt = (f"latency, {name}: median change {pr['median_diff']:+.0f} ms, better in {pr['better']} of {pr['n']} "
           f"rounds, p = {p:.3f}")
    if gain >= MIN_GAIN_MS and pr["better"] >= pr["n"] - 1 and p <= 0.10:
        return "helps", txt
    if -gain >= MIN_GAIN_MS and worse >= pr["n"] - 1 and p <= 0.10:
        return "hurts", txt
    return "none", txt


def judge_video(rows, n_min, a="prio", b="auto"):
    pr = paired(rows, PRIMARY_VID, a, b, "higher")
    if not pr:
        return "nodata", "video: no WebRTC dump"
    if pr["n"] < n_min:
        return "few", f"video: too few rounds ({pr['n']} < {n_min})"
    rt, _ = ratio(rows, PRIMARY_VID, a, b)
    p, worse = (pr["p"] if pr["p"] is not None else 1.0), pr["n"] - pr["better"]
    nm = {"prio": "priority", "auto": "no priority"}
    txt = (f"video bitrate: {nm.get(a, a)}/{nm.get(b, b)} = {rt * 100:.0f}% (median), better in {pr['better']} of "
           f"{pr['n']} rounds, p = {p:.3f}")
    if rt >= MIN_GAIN_RATIO and pr["better"] >= pr["n"] - 1 and p <= 0.10:
        return "helps", txt
    if rt <= 1 / MIN_GAIN_RATIO and worse >= pr["n"] - 1 and p <= 0.10:
        return "hurts", txt
    return "none", txt


def verdict(rows, n_min=5, a="prio", b="auto"):
    """Arm a vs arm b on the two primary metrics. HELPS if one helps and none hurts."""
    res = [judge_latency(rows, n_min, a, b), judge_video(rows, n_min, a, b)]
    states = [s for s, _ in res]
    detail = "; ".join(t for _, t in res)
    if all(s == "nodata" for s in states):
        hint = (" (upload the call's webrtc-internals dump: automatic protection protects the call's own flow, "
                "so only the call's own stats can show it)") if {a, b} & {"rules", "ml"} else ""
        return f"NO DATA: no call measurements in both {a} and {b} phases{hint}", res
    if "hurts" in states:
        head = "HURTS"
    elif "helps" in states:
        head = "HELPS"
    elif "few" in states and "none" not in states:
        head = f"TOO FEW ROUNDS (< {n_min}): describe, do not conclude"
    else:
        head = "NO CLEAR EFFECT"
    return f"{head} ({detail})", res


def guardrail(rows, a="prio", b="auto"):
    for key in ("bulk.gw_down_med_mbit", "bulk.dl_med_mbit"):
        rt, n = ratio(rows, key, a, b)
        if rt is not None:
            ok = rt >= GUARD_RATIO
            return (f"{'PASS' if ok else 'FAIL'}: bulk download in {a} = {rt * 100:.0f}% of {b} "
                    f"(median over {n} rounds; {key}; rule >= {GUARD_RATIO * 100:.0f}%)")
    return "NO DATA: no bulk device rate (give --device bulk=<ip> or run ab_probe --download on it)"


def lane_checks(rows, arms):
    """Classifier impact test: did automatic protection pick the game (ml vs rules), and never YouTube/download?"""
    L = []
    ph = lambda arm: [m for m in rows if m["arm"] == arm]
    have = {k for m in rows for k in m}
    for role, nm in (("call", "Call"), ("game", "Game")):     # did it find them live? (shares of scored time)
        if f"{role}.auto_lane_pct" not in have:
            continue
        for arm in ("ml", "rules"):
            if arm in arms:
                v = [m.get(f"{role}.auto_lane_pct") for m in ph(arm) if m.get(f"{role}.auto_lane_pct") is not None]
                L.append(f"{nm} in the priority lane, {arm}: in {sum(x >= 50 for x in v)} of {len(v)} phases for at "
                         f"least half the scored time (median {statistics.median(v) if v else '-'}%).")
    fa = [(m["phase"], role, m[f"{role}.auto_lane_pct"]) for m in ph("ml") for role in ("stream", "bulk")
          if (m.get(f"{role}.auto_lane_pct") or 0) > 0]
    L.append("Guardrail, false alarms in ml phases: " + ("PASS (no YouTube or download flow was auto-protected)"
             if not fa else "FAIL: " + ", ".join(f"phase {p} {r} {x}%" for p, r, x in fa)))
    return L


# ---------------------------------------------------------------- line-drop test (docs/LINE_DROP_TEST.md)
def is_line_drop(run):
    """A phase whose emulated line really changes speed. A constant cap (one step, e.g. the Evaluator page's "0:10")
    is not a line drop: those phases are scored whole, as usual."""
    return any(len({x.get("mbit") for x in (p.get("line_steps") or [])}) > 1 for p in run["phases"])


def line_windows(ph):
    """A phase's line steps -> [(name, mbit, t_step, t0, t1)]: 'before' (normal line, scored after the phase's settle
    time), 'slow' and 'after' (normal again), both scored from the step itself, so a slow reaction counts."""
    st = sorted([x for x in (ph.get("line_steps") or []) if x.get("ok", True)], key=lambda x: x["t"])
    if not st:
        return []
    top, out, seen_slow = max(x["mbit"] for x in st), [], False
    for i, x in enumerate(st):
        t_next = st[i + 1]["t"] if i + 1 < len(st) else ph["t_end"]
        slow = x["mbit"] < top
        name = "slow" if slow else ("after" if seen_slow else "before")
        seen_slow = seen_slow or slow
        t0 = max(x["t"], ph["t_score_from"]) if name == "before" else x["t"]
        if t0 < t_next:
            out.append((name, x["mbit"], x["t"], t0, t_next))
    return out


def held_from(series, t_from, ok, hold_s, t_until):
    """First time >= t_from after which every sample satisfies ok() for hold_s seconds (at least 3 samples),
    as seconds after t_from; None if that never happens before t_until."""
    pts = [(t, v) for t, v in series if t_from <= t < t_until and v is not None]
    for i, (t, v) in enumerate(pts):
        if not ok(v) or t + hold_s > t_until:
            continue
        span = [w for u, w in pts[i:] if u <= t + hold_s]
        if len(span) >= 3 and all(ok(w) for w in span):
            return round(t - t_from, 1)
    return None


def line_drop_rows(run):
    """-> (window rows, recovery rows). A window row = phase_metrics over one line window (+ 'window', 'line_mbit'),
    plus the call's excess p95 RTT over its own before-drop median; a recovery row = per phase: seconds to recover
    after the drop (call RTT, gateway probe) and after the return (downloads use the line again). 'never' within the
    window is recorded as the window's length and flagged."""
    wrows, rec = [], []
    for ph in [p for p in run["phases"] if p["arm"] in ALL_ARMS and p.get("round", 0) >= 1 and p.get("line_steps")]:
        wins = line_windows(ph)
        mine = []
        for name, mbit, _, t0, t1 in wins:
            m = phase_metrics(run, dict(ph, t_score_from=t0, t_end=t1))
            m.update(window=name, line_mbit=mbit)
            mine.append(m)
        base = next((m for m in mine if m["window"] == "before"), {})
        for m in mine:
            for k_p95, k_base, k_out in (("call.webrtc_rtt_p95_ms", "call.webrtc_rtt_ms", "call.excess_p95_ms"),
                                         ("gw.own_probe_rtt_p95_ms", "gw.own_probe_rtt_med_ms", "gw.excess_p95_ms")):
                if m.get(k_p95) is not None and base.get(k_base) is not None:
                    m[k_out] = r(m[k_p95] - base[k_base], 1)
        wrows += mine
        st = sorted([x for x in ph["line_steps"] if x.get("ok", True)], key=lambda x: x["t"])
        top = max(x["mbit"] for x in st)
        drop = next((x for x in st if x["mbit"] < top), None)
        back = next((x for x in st if drop and x["t"] > drop["t"] and x["mbit"] == top), None)
        if not drop:
            continue
        t_back = back["t"] if back else ph["t_end"]
        r_ = {"phase": ph["phase"], "round": ph["round"], "arm": ph["arm"]}
        before = next((w for w in wins if w[0] == "before"), None)
        call = run["webrtc"].get("call")
        if call and before:
            b0 = med([v for _, v in webrtc_rtt_series(call, before[3], before[4])])
            ser = webrtc_rtt_series(call, drop["t"], t_back)
            if b0 is not None and ser:
                v = held_from(ser, drop["t"], lambda x: x <= b0 + RECOVER_MARGIN_MS, RECOVER_HOLD_S, t_back)
                r_["call.recover_call_s"] = v if v is not None else round(t_back - drop["t"], 1)
                r_["call.recover_call_never"] = v is None
        try:
            pts = load_json(os.path.join(run["dir"], f"metrics_{ph['phase']:02d}_{ph['arm']}.json")).get("points", [])
        except (OSError, ValueError):
            pts = []
        if pts and before:
            gw = [(p["t"], p.get("rtt_ms")) for p in pts]
            b0 = med([v for t, v in gw if before[3] <= t < before[4]])
            if b0 is not None:
                v = held_from(gw, drop["t"], lambda x: x <= b0 + RECOVER_MARGIN_MS, RECOVER_HOLD_S, t_back)
                r_["gw.recover_gw_s"] = v if v is not None else round(t_back - drop["t"], 1)
                r_["gw.recover_gw_never"] = v is None
        if pts and back:
            dn = [(p["t"], (p.get("mbit") or {}).get("down")) for p in pts]
            v = held_from(dn, back["t"], lambda x: x >= REFILL_SHARE * top, REFILL_HOLD_S, ph["t_end"])
            r_["gw.refill_s"] = v if v is not None else round(ph["t_end"] - back["t"], 1)
            r_["gw.refill_never"] = v is None
        rec.append(r_)
    return wrows, rec


def nearest(series, t, within=1.5):
    """series = [(t, value)] sorted by t -> the value nearest to t, if within `within` s, else None."""
    best = None
    for u, v in series:
        if abs(u - t) <= within and (best is None or abs(u - t) < best[0]):
            best = (abs(u - t), v)
        if u > t + within:
            break
    return best[1] if best else None


def cake_queue_ms(queue_doc):
    """queue_<phase>.json -> [(t, worst CAKE delay in ms over classes holding packets, both directions merged)]."""
    by_t = {}
    for pts in ((queue_doc or {}).get("series") or {}).values():
        for p in pts:
            if p.get("gap") or "t" not in p:
                continue
            dl, bk = p.get("delay"), p.get("backlog")
            if isinstance(dl, list):
                bk = bk if isinstance(bk, list) else [1] * len(dl)
                v = max([x for x, b in zip(dl, bk) if x is not None and b] or [0.0])
            elif isinstance(dl, (int, float)):
                v = float(dl) if (bk or 0) else 0.0
            else:
                continue
            k = round(p["t"])
            by_t[k] = max(by_t.get(k, 0.0), v)
    return sorted(by_t.items())


def dip_check(run):
    """Hotspot-dip discard rule. -> (spoiled rounds, per-phase rows, base ms). A phase without lineq data is
    'not checked' (never spoiled: the rule cannot be applied)."""
    phs = [p for p in run["phases"] if p["arm"] in ALL_ARMS and p.get("round", 0) >= 1 and p.get("line_steps")]
    pts_by, before = {}, []
    for ph in phs:
        try:
            pts = load_json(os.path.join(run["dir"], f"metrics_{ph['phase']:02d}_{ph['arm']}.json")).get("points", [])
        except (OSError, ValueError):
            pts = []
        pts_by[ph["phase"]] = sorted([(p["t"], p.get("rtt_ms")) for p in pts if p.get("rtt_ms") is not None])
        for name, _, _, t0, t1 in line_windows(ph):
            if name == "before":
                before += [v for t, v in pts_by[ph["phase"]] if t0 <= t < t1]
    base = med(before)
    rows, spoiled = [], set()
    for ph in phs:
        lq = run["lineq"].get(ph["phase"])
        row = {"phase": ph["phase"], "round": ph["round"], "arm": ph["arm"], "checked": bool(lq) and base is not None}
        if row["checked"]:
            line = sorted((x["t"], (x["backlog_b"] or 0) * 8 / (x["line"] * 1000))
                          for x in lq if x.get("backlog_b") is not None and x.get("line"))
            try:
                cq = cake_queue_ms(load_json(os.path.join(run["dir"], f"queue_{ph['phase']:02d}_{ph['arm']}.json")))
            except (OSError, ValueError):
                cq = []
            scored = [(t, v) for t, v in pts_by[ph["phase"]] if ph["t_score_from"] <= t < ph["t_end"]]
            out = 0
            for t, v in scored:
                if v < base + DIP_EXCESS_MS:
                    continue
                lms, cms = nearest(line, t), nearest(cq, t)
                if lms is not None and cms is not None and lms < DIP_QUEUE_MS and cms < DIP_QUEUE_MS:
                    out += 1
            row.update(outside_s=out, scored_s=len(scored))
            if scored and out >= max(DIP_MIN_S, DIP_SHARE * len(scored)):
                row["spoiled"] = True
                spoiled.add(ph["round"])
        rows.append(row)
    return spoiled, rows, base


def by_round(rows, key, arms):
    out = {}
    for m in rows:
        if m["arm"] in arms:
            out.setdefault(m["round"], {})[m["arm"]] = m.get(key)
    return out


def judge_drop(slow, n_min=DROP_N_MIN):
    """VeriQoS (auto) vs plain CAKE at the typed-in speed (cake), slow window. -> (state, text). A round where the
    call has data in 'cake' but none in 'auto' (call dropped or dump missing) counts against VeriQoS."""
    for key in ("call.excess_p95_ms", "gw.excess_p95_ms"):
        rounds = {k: v for k, v in by_round(slow, key, ("auto", "cake")).items() if v.get("cake") is not None}
        if len(rounds) >= n_min:
            break
    else:
        return "few", f"too few rounds with data in both arms (< {n_min})"
    diffs = {k: (v["auto"] - v["cake"]) if v.get("auto") is not None else None for k, v in rounds.items()}
    good = sum(1 for d in diffs.values() if d is not None and d <= -DROP_GAIN_MS)
    lost = sum(1 for d in diffs.values() if d is None)
    fz = paired(slow, "call.webrtc_video_freeze_s", "auto", "cake", "lower")
    fz_ok = fz is None or fz["median_diff"] <= DROP_FREEZE_SLACK_S
    ds = [d for d in diffs.values() if d is not None]
    txt = (f"{label(key)[0]}: median change {statistics.median(ds) if ds else float('nan'):+.0f} ms, at least "
           f"{DROP_GAIN_MS:.0f} ms lower in {good} of {len(rounds)} rounds"
           + (f" ({lost} with no VeriQoS call data, counted as failed)" if lost else "")
           + (f"; frozen video change {fz['median_diff']:+.2f} s" if fz else "; no freeze data"))
    if key != "call.excess_p95_ms":
        txt += " (NOT the call's own RTT: upload the WebRTC dump)"
    return ("pass" if good >= len(rounds) - 1 and fz_ok else "fail"), txt


def judge_low(slow, after, n_min=DROP_N_MIN):
    """VeriQoS (auto) vs plain CAKE at a safe low speed (cakelow): downloads over the whole window after the line
    returns, and the call's excess p95 RTT on the slow line. -> (state, text)."""
    for k in ("bulk.gw_down_mean_mbit", "gw.total_down_mean_mbit"):
        rs = [x["auto"] / x["cakelow"] for x in by_round(after, k, ("auto", "cakelow")).values()
              if x.get("auto") is not None and x.get("cakelow")]
        if len(rs) >= n_min:
            break
    else:
        return "few", f"too few rounds with download data in both arms (< {n_min})"
    good = sum(1 for x in rs if x >= LOW_GAIN_RATIO)
    pr = paired(slow, "call.excess_p95_ms", "auto", "cakelow", "lower") or \
        paired(slow, "gw.excess_p95_ms", "auto", "cakelow", "lower")
    rtt_ok = pr is not None and pr["median_diff"] <= LOW_RTT_SLACK_MS
    txt = (f"{label(k)[0]} after the line returns: VeriQoS / safe-low = {statistics.median(rs) * 100:.0f}% (median), "
           f"at least {LOW_GAIN_RATIO:g}x in {good} of {len(rs)} rounds; "
           + (f"slow-line excess p95 RTT change {pr['median_diff']:+.0f} ms" if pr else "no slow-line RTT data"))
    return ("pass" if good >= len(rs) - 1 and rtt_ok else "fail"), txt


def arm_table(rows, arms, names, title):
    keys = sorted({k for m in rows for k in m if "." in k and not k.endswith(("_n", "_never"))}, key=order_key)
    hdr = ["Metric", "unit"] + [names.get(a, a) for a in arms]
    L = ["", title, "", "| " + " | ".join(hdr) + " |", "|" + "---|" * len(hdr)]
    for k in keys:
        lab, unit, _ = label(k)
        L.append(f"| {lab} | {unit} | " + " | ".join(cell([m.get(k) for m in rows if m["arm"] == a]) for a in arms)
                 + " |")
    return L


def report_line_drop(run, rows):
    """The line-drop section of a run's report. -> (lines, verdict text, guardrail text)."""
    s = run["setup"]
    wrows, rec = line_drop_rows(run)
    spoiled, dips, base = dip_check(run)
    wrows = [m for m in wrows if m["round"] not in spoiled]
    rec = [m for m in rec if m["round"] not in spoiled]
    arms = [a for a in ALL_ARMS if any(m["arm"] == a for m in wrows)]
    names = s.get("arm_names", {})
    win = {w: [m for m in wrows if m["window"] == w] for w in ("before", "slow", "after")}
    steps = s.get("line_steps") or []
    L = [f"Line-drop test: emulated line steps every phase: " + ", ".join(f"{m:g} Mbit/s from {a:g} s" for a, m in steps)
         + ". The slow and after windows are scored from the step itself. Rule fixed 9 Dec 2026, before any data "
           "(docs/LINE_DROP_TEST.md). Excess p95 RTT = the window's p95 minus the same phase's before-drop median.", ""]
    if "cake" in arms:
        st, txt = judge_drop(win["slow"])
        v = {"pass": "VERIQOS BEATS FIXED CAKE ON THE SLOW LINE", "fail": "NOT SHOWN: VeriQoS vs fixed CAKE",
             "few": "TOO FEW ROUNDS: describe, do not conclude"}[st] + f" ({txt})"
    else:
        v = "NO 'cake' ARM: the primary comparison was not run"
    if "cakelow" in arms:
        st2, txt2 = judge_low(win["slow"], win["after"])
        g = {"pass": "VERIQOS USES THE LINE BETTER THAN SAFE-LOW CAKE", "fail": "NOT SHOWN: VeriQoS vs safe-low CAKE",
             "few": "TOO FEW ROUNDS: describe, do not conclude"}[st2] + f" ({txt2})"
    else:
        g = "NO 'cakelow' ARM: the secondary comparison was not run"
    L += [f"**Primary (slow line, VeriQoS vs plain CAKE at the typed-in speed): {v}**  ",
          f"**Secondary (VeriQoS vs plain CAKE set safely low): {g}**", ""]
    unchecked = [d["phase"] for d in dips if not d["checked"]]
    L.append(f"Hotspot-dip check (rule fixed before data): base = gateway probe RTT median before the drop, "
             f"{'-' if base is None else format(base, '.0f')} ms; a second counts when the probe is at least "
             f"{DIP_EXCESS_MS:.0f} ms above it while the emulated line and CAKE each queue under {DIP_QUEUE_MS:.0f} ms. "
             + (f"**Rounds left out (hotspot dipped): {', '.join(str(x) for x in sorted(spoiled))}** "
                "(phases: " + ", ".join("%d %s %d/%d s" % (d["phase"], d["arm"], d["outside_s"], d["scored_s"])
                                        for d in dips if d.get("spoiled")) + ")."
                if spoiled else "No round left out.")
             + (f" Not checked (no emulated-line queue data): phases {', '.join(str(x) for x in unchecked)}."
                if unchecked else ""))
    L.append("")
    if "cakemid" in arms:
        L.append("Compromise arm (descriptive, not part of the rule): see its column; if it meets the same targets "
                 "as VeriQoS, say so.")
    if "prio" in arms or "off" in arms:
        L.append("No router QoS (off) and VeriQoS + Prioritise my call (prio) are descriptive, not part of the rule: "
                 "see their columns and the paired tables (prio minus auto shows what the priority adds on top of "
                 "VeriQoS on a changing line).")
    if rec:
        L += ["", "### Recovery after each step: median [min–max] (n phases)", "",
              "| Measure | " + " | ".join(names.get(a, a) for a in arms) + " |", "|---|" + "---|" * len(arms)]
        for k, nm in (("call.recover_call_s", "call RTT back to normal after the drop, s"),
                      ("gw.recover_gw_s", "gateway probe RTT back to normal after the drop, s"),
                      ("gw.refill_s", f"downloads back to {REFILL_SHARE * 100:.0f}% of the line after it returns, s")):
            cells = []
            for a in arms:
                xs = [m for m in rec if m["arm"] == a and m.get(k) is not None]
                never = sum(1 for m in xs if m.get(k.replace("_s", "_never")))
                cells.append(cell([m[k] for m in xs]) + (f", never in {never}" if never else ""))
            L.append(f"| {nm} | " + " | ".join(cells) + " |")
        L.append("(never = not within the window; counted as the window's length. Normal = within "
                 f"{RECOVER_MARGIN_MS:.0f} ms of the same phase's before-drop median for {RECOVER_HOLD_S:g} s.)")
    for w, title in (("slow", "Slow line window (from the drop)"), ("after", "After the line returns (from the step)"),
                     ("before", "Before the drop (after the settle time)")):
        L += arm_table(win[w], arms, names, f"### {title}: median over phases [min–max] (n phases)")
    for a, b in (("auto", "cake"), ("auto", "cakelow"), ("auto", "cakemid"), ("prio", "auto"), ("prio", "cake"),
                 ("auto", "off"), ("cake", "off")):
        if a in arms and b in arms:
            for w in ("slow", "after"):
                rs = win[w]
                L += ["", f"### Paired by round, {w} window: {a} minus {b}", "",
                      "| Metric | unit | median difference | rounds better | sign-flip p | per round |",
                      "|---|---|---|---|---|---|"]
                keys = sorted({k for m in rs for k in m if "." in k and not k.endswith(("_n", "_never"))},
                              key=order_key)
                for k in keys:
                    lab, unit, better = label(k)
                    pr = paired(rs, k, a, b, better)
                    if pr:
                        L.append(f"| {lab} | {unit} | {pr['median_diff']:+.4g} | "
                                 f"{'–' if pr['better'] is None else str(pr['better']) + ' of ' + str(pr['n'])} | "
                                 f"{'–' if pr['p'] is None else format(pr['p'], '.3f')} | "
                                 f"{', '.join(format(d, '+.3g') for d in pr['diffs'])} |")
    return L, v, g


# ---------------------------------------------------------------- one-laptop test (docs/ONE_LAPTOP_TEST.md)
def is_same_device(run):
    return bool(run["setup"].get("same_device"))


def one_round(x, c, role="call", slow_rtt=False):
    """Phase metrics of a VeriQoS arm (x) and plain CAKE (c) in one round -> 'better' / 'worse' / 'same' / None.
    role: whose WebRTC stats (the call; in the two-player test each player's game). slow_rtt (two-player test): the
    RTT is the median while the line is slow, where the setups differ (over the whole phase the normal-line minutes
    would hide it); bitrate and frozen time stay whole-phase."""
    rtt, vid, frz = f"{role}.webrtc_rtt_ms", f"{role}.webrtc_video_kbps", f"{role}.webrtc_video_freeze_s"
    if slow_rtt and x.get(f"{role}.webrtc_slow_rtt_ms") is not None and c.get(f"{role}.webrtc_slow_rtt_ms") is not None:
        rtt = f"{role}.webrtc_slow_rtt_ms"
    if not any(c.get(k) is not None for k in (rtt, vid, frz)):
        return None                                   # no call data in plain CAKE: the round cannot be judged
    if not any(x.get(k) is not None for k in (rtt, vid, frz)):
        return "worse"                                # the call had data with plain CAKE but none here (dropped?)
    good = bad = False
    a, b = x.get(rtt), c.get(rtt)
    if a is not None and b is not None:
        good |= a <= b - MIN_GAIN_MS
        bad |= a >= b + MIN_GAIN_MS
    a, b = x.get(vid), c.get(vid)
    if a is not None and b:
        good |= a >= MIN_GAIN_RATIO * b
        bad |= a <= b / MIN_GAIN_RATIO
    a, b = x.get(frz), c.get(frz)
    if a is not None and b is not None:
        good |= a <= b - ONE_FREEZE_S
        bad |= a >= b + ONE_FREEZE_S
    return "better" if good and not bad else "worse" if bad and not good else "same"


def one_spoiled(m, acts, arm, role="call"):
    """Why this phase cannot be used (or None): the laptop's download/upload was not running, or, in a prio phase,
    the download/video went over QUIC (UDP) and so shared the call's priority."""
    for act, kind in (("download", "dl"), ("upload", "ul")):
        if act in acts and (m.get(f"{role}.{kind}_on_pct") or 0) < ONE_RUNNING_PCT:
            return f"{act} ran only {m.get(f'{role}.{kind}_on_pct') or 0:g}% of the scored time"
    if arm == "prio" and (m.get(f"{role}.quic_med_mbit") or 0) >= ONE_QUIC_MBIT:
        return f"{m[f'{role}.quic_med_mbit']:g} Mbit/s of QUIC (UDP 443) on the laptop: it got priority too"
    return None


def report_same_device(run, rows):
    s = run["setup"]
    acts = s.get("activities") or []
    arms = [a for a in ALL_ARMS if any(m["arm"] == a for m in rows)]
    names = s.get("arm_names") or {}
    by = {}
    for m in rows:
        by.setdefault(m["round"], {})[m["arm"]] = m
    L = [f"One laptop: {', '.join(acts) or 'call'} on the same device, nothing else on the network. "
         f"Shaping: {s.get('shaper')}. Line: {s.get('line')}.", ""]
    bad = {(m["round"], m["arm"]): why for m in rows for why in [one_spoiled(m, acts, m["arm"])] if why}
    for (rnd, arm), why in sorted(bad.items()):
        L.append(f"- Left out: round {rnd}, {names.get(arm, arm)}: {why}.")
    verdicts, guards = [], []
    fixed = s.get("args", {}).get("fixed")
    for arm in [a for a in ("ml", "prio", "auto") if a in arms]:
        if "cake" not in arms:
            verdicts.append(f"{arm}: NO 'cake' ARM, nothing to compare with")
            continue
        res = {}
        for rnd, ph in sorted(by.items()):
            if arm not in ph or "cake" not in ph or (rnd, arm) in bad or (rnd, "cake") in bad:
                continue
            o = one_round(ph[arm], ph["cake"])
            if o:
                res[rnd] = o
        n, nb, nw = len(res), sum(v == "better" for v in res.values()), sum(v == "worse" for v in res.values())
        if n < ONE_N_MIN:
            head = f"TOO FEW ROUNDS ({n} < {ONE_N_MIN}): describe, do not conclude"
        elif nb >= n - 1:
            head = "WINS"
        elif nw >= n - 1:
            head = "LOSES"
        else:
            head = "NO CLEAR EFFECT"
        per = ", ".join(f"r{k} {v}" for k, v in res.items()) or "no usable round"
        verdicts.append(f"{names.get(arm, arm)} vs plain CAKE: {head} (better in {nb}, worse in {nw} of {n} rounds: {per})")
        for act, kind in (("download", "dl"), ("upload", "ul")):
            if act not in acts:
                continue
            key = f"call.{kind}_med_mbit"
            rs = [ph[arm][key] / ph["cake"][key] for rnd, ph in by.items() if arm in ph and "cake" in ph
                  and ph[arm].get(key) is not None and ph["cake"].get(key) and (rnd, arm) not in bad
                  and (rnd, "cake") not in bad]
            if rs:
                rt = statistics.median(rs)
                guards.append(f"{'PASS' if rt >= ONE_GUARD_RATIO else 'FAIL'}: {act} with {arm} = {rt * 100:.0f}% of "
                              f"plain CAKE (median of {len(rs)} rounds; rule >= {ONE_GUARD_RATIO * 100:.0f}%)")
            else:
                guards.append(f"NO DATA: {act} speed with {arm} and plain CAKE in the same round")
    q = [m for m in rows if (m.get("call.quic_med_mbit") or 0) >= ONE_QUIC_MBIT]
    if q:
        L.append(f"- WARNING: QUIC (UDP 443) traffic on the laptop in {len(q)} of {len(rows)} phases (e.g. "
                 f"{q[0]['call.quic_med_mbit']:g} Mbit/s): turn QUIC off in Chrome (chrome://flags, 'Experimental "
                 f"QUIC protocol' = Disabled). Prioritise my call boosts all of the laptop's UDP.")
    v = "; ".join(verdicts) or "NO DATA"
    g = "; ".join(guards) or "NO DATA: no download/upload speed from the laptop"
    L += ["", f"**Primary (the call, each VeriQoS setup vs plain CAKE): {v}**  ", f"**Guardrail: {g}**", ""]
    if not run["webrtc"]:
        L.append("- WARNING: no WebRTC dump uploaded: the rule needs the call's own stats. Upload it on the Test page.")
    if fixed and not any(p.get("line_steps") for p in run["phases"]):
        L.append(f"Every shaped setup used the same fixed limit ({fixed} Mbit/s down,up), so only the protection "
                 f"differs between plain CAKE and the VeriQoS setups.")
    return L, v, g


def players_of(run):
    """Two-player cloud game test: the player roles (p1, p2), or [] for any other test."""
    return list(run["setup"].get("players") or [])


def report_players(items):
    """Two-player cloud game test (docs/CLOUD_GAME_2P_TEST.md). items = [(run, phase rows)], one or more runs.
    Every (run, round, player) is one comparison of a VeriQoS setup with plain CAKE on that player's game WebRTC
    stats (one_round). -> (lines, verdict, guardrail)."""
    s = items[0][0]["setup"]
    names = s.get("arm_names") or {}
    multi = len(items) > 1
    arms = [a for a in ALL_ARMS if any(m["arm"] == a for _, rows in items for m in rows)]
    players, by, bad, hidden = [], {}, {}, []
    for i, (run, rows) in enumerate(items):
        acts = run["setup"].get("player_activities") or {}
        for p in players_of(run):
            if p not in players:
                players.append(p)
        for m in rows:
            by.setdefault((i, m["round"]), {})[m["arm"]] = m
            for p in players_of(run):
                why = one_spoiled(m, acts.get(p) or [], m["arm"], p)
                if why:
                    bad[(i, m["round"], m["arm"], p)] = why
                if (m.get(f"{p}.page_hidden_pct") or 0) >= HIDDEN_WARN_PCT:
                    hidden.append((i, m["round"], m["arm"], p, m[f"{p}.page_hidden_pct"]))

    def tag(i, rnd):
        return (f"run {i + 1} " if multi else "") + f"round {rnd}"
    L = []
    for (i, rnd, arm, p), why in sorted(bad.items()):
        L.append(f"- Left out: {tag(i, rnd)}, {PLAYER_NAME.get(p, p)}, {names.get(arm, arm)}: {why}.")
    verdicts, guards = [], []
    for arm in [a for a in ("auto", "ml", "prio") if a in arms]:
        if "cake" not in arms:
            verdicts.append(f"{arm}: NO 'cake' SETUP, nothing to compare with")
            continue
        res = {}
        for (i, rnd), ph in sorted(by.items()):
            if arm not in ph or "cake" not in ph:
                continue
            for p in players:
                if (i, rnd, arm, p) in bad or (i, rnd, "cake", p) in bad:
                    continue
                o = one_round(ph[arm], ph["cake"], p, slow_rtt=True)
                if o:
                    res[(i, rnd, p)] = o
        n, nb, nw = len(res), sum(v == "better" for v in res.values()), sum(v == "worse" for v in res.values())
        if n < ONE_N_MIN:
            head = f"TOO FEW PLAYER-ROUNDS ({n} < {ONE_N_MIN}): describe, do not conclude"
        elif nb >= n - 1:
            head = "WINS"
        elif nw >= n - 1:
            head = "LOSES"
        else:
            head = "NO CLEAR EFFECT"
        per = ", ".join(f"{tag(i, rnd)} {PLAYER_NAME.get(p, p)} {v}" for (i, rnd, p), v in res.items()) \
            or "no usable player-round"
        verdicts.append(f"{names.get(arm, arm)} vs plain CAKE: {head} (better in {nb}, worse in {nw} of {n} "
                        f"player-rounds: {per})")
        for p in players:
            if not any("download" in ((run["setup"].get("player_activities") or {}).get(p) or []) for run, _ in items):
                continue
            key = f"{p}.dl_med_mbit"
            rs = [ph[arm][key] / ph["cake"][key] for (i, rnd), ph in by.items() if arm in ph and "cake" in ph
                  and ph[arm].get(key) is not None and ph["cake"].get(key)
                  and (i, rnd, arm, p) not in bad and (i, rnd, "cake", p) not in bad]
            who = PLAYER_NAME.get(p, p)
            if rs:
                rt = statistics.median(rs)
                guards.append(f"{'PASS' if rt >= ONE_GUARD_RATIO else 'FAIL'}: {who}'s download with {arm} = "
                              f"{rt * 100:.0f}% of plain CAKE (median of {len(rs)} rounds; rule >= "
                              f"{ONE_GUARD_RATIO * 100:.0f}%)")
            else:
                guards.append(f"NO DATA: {who}'s download speed with {arm} and plain CAKE in the same round")
    for i, rnd, arm, p, pc in hidden:
        L.append(f"- WARNING: {tag(i, rnd)}, {names.get(arm, arm)}: {PLAYER_NAME.get(p, p)}'s test page was hidden "
                 f"{pc:g}% of the scored time (Chrome may slow a hidden page and the game's stats window). Kept.")
    v = "; ".join(verdicts) or "NO DATA"
    g = "; ".join(guards) or "NO DATA: no download speed from the players' pages"
    L += ["", f"**Primary (each player's game, each VeriQoS setup vs plain CAKE): {v}**  ", f"**Guardrail: {g}**", ""]
    for i, (run, _) in enumerate(items):
        miss = [PLAYER_NAME.get(p, p) for p in players_of(run) if p not in run["webrtc"]]
        if miss:
            L.append(f"- WARNING: {'run ' + str(i + 1) + ': ' if multi else ''}no WebRTC dump from "
                     f"{' and '.join(miss)}: the rule needs each game's own stats. Upload them on the Cloud game page.")
    return L, v, g


def report_run(run):
    s = run["setup"]
    scored = [p for p in run["phases"] if p["arm"] in ALL_ARMS and p.get("round", 0) >= 1]
    idle = [p for p in run["phases"] if p.get("label") == "idle"]
    rows = [phase_metrics(run, p) for p in scored]
    idle_rows = [phase_metrics(run, p) for p in idle]
    arms = [a for a in ALL_ARMS if any(m["arm"] == a for m in rows)]
    cls = "ml" in arms                     # classifier impact test (docs/IMPACT_TEST_PLAN.md)
    ta, tb = ("ml", "off") if cls else ("prio", "auto")
    keys = sorted({k for m in rows for k in m if "." in k and not k.endswith("_n")}, key=order_key)
    L = []
    rounds = sorted({m["round"] for m in rows})
    first = min((p["t_switch"] for p in scored), default=None)
    when = datetime.fromtimestamp(first).strftime("%Y-%m-%d %H:%M") if first else "?"
    L += [f"## Network: {s['network']}", "",
          f"MEASURED ({s.get('line', 'real line')}): run `{os.path.basename(os.path.normpath(run['dir']))}`, started {when} "
          f"(gateway clock), {len(rounds)} rounds, phases of {s['args']['phase_s']} s with the first "
          f"{s['args']['settle_s']} s not scored. "
          + (f"Priority for: {', '.join(s['prioritise'])} ({', '.join(s['prio_hosts'])}). " if any(s['prioritise'])
             else "No Prioritise my call setup. ")
          + "One setup, one session: describe it, do not generalise.", ""]
    if players_of(run):                    # two-player cloud game test: each player's game vs plain CAKE
        acts = run["setup"].get("player_activities") or {}
        L += [f"Two players, each a cloud game + " + ", ".join(
                  f"{PLAYER_NAME.get(p, p)}: {', '.join(acts.get(p) or ['game only'])}" for p in players_of(run))
              + f". Shaping: {s.get('shaper')}. Line: {s.get('line')}.", ""]
        Ld, v, g = report_players([(run, rows)])
        L += Ld
        cls = False
    elif is_same_device(run):              # one-laptop test: each VeriQoS setup vs plain CAKE, whole phases
        Ld, v, g = report_same_device(run, rows)
        L += Ld
        cls = False
    elif is_line_drop(run):                # line-drop test: verdicts per line window, not per phase
        Ld, v, g = report_line_drop(run, rows)
        L += Ld + ["", "### Whole phases (all three line windows together; for reference only)"]
    else:
        v, pr = verdict(rows, a=ta, b=tb)
        g = guardrail(rows, ta, tb)
        L += [f"**Primary (the call, {ta} vs {tb}): {v}**  ", f"**Guardrail: {g}**", ""]
    if cls:
        if "rules" in arms:
            v2, _ = verdict(rows, a="ml", b="rules")
            L.append(f"Secondary (the call, ml vs rules; NO CLEAR EFFECT is expected when both protect the call): {v2}")
        if "auto" in arms:                 # 4-arm test: what each layer adds on top of CAKE alone
            L.append(f"Secondary (does ML detection add over CAKE only? the call, ml vs auto): "
                     f"{verdict(rows, a='ml', b='auto')[0]}  ")
        if "auto" in arms and "prio" in arms:
            L.append(f"Secondary (does Prioritise my call add over CAKE only? the call, prio vs auto): "
                     f"{verdict(rows, a='prio', b='auto')[0]}  ")
        L += lane_checks(rows, arms) + [""]
    shaper, line = s.get("shaper", "autorate"), s.get("line", "real")
    L.append(f"Shaper in the auto/prio arms: {shaper}. WAN line: {line}.")
    q = [m.get("gw.cake_queued_down_pct") for m in rows if m["arm"] in ("auto", "prio", "rules", "ml")]
    q = [x for x in q if x is not None]
    if q and statistics.median(q) < QUEUED_OK_PCT:
        L.append(f"- WARNING: CAKE held a download queue in only {statistics.median(q):g}% of seconds (median of the "
                 f"auto/prio phases). The bottleneck was mostly upstream of the gateway (phone, ISP or Wi-Fi), where "
                 f"priority cannot act. Rerun with --fixed below the line's real speed (docs/INTENT_AB_TEST.md).")
    held = [m for m in rows if m["arm"] == "prio"]
    notheld = [m for m in held if (m["intent_held_pct"] or 0) < HELD_OK]
    L.append(f"Priority held for >= {HELD_OK:.0f}% of the scored time in {len(held) - len(notheld)} of {len(held)} "
             f"prio phases." + (" Not held: " + ", ".join(f"phase {m['phase']} ({m['intent_held_pct']}%, "
                                                         f"{m['intent_state']})" for m in notheld) +
                                ". Results above include them (as assigned)." if notheld else ""))
    if notheld and not is_same_device(run):
        ok_rows = [m for m in rows if not (m["arm"] == "prio" and m in notheld)]
        v2, _ = verdict(ok_rows)
        L.append(f"Same rule, only rounds where priority held: {v2}")
    offs = {role: p["offset_ms"] for role, p in run["probes"].items()}
    probe_txt = ", ".join(k + " (clock offset " + ", ".join(format(x, "g") for x in v) + " ms)"
                          for k, v in offs.items()) or "none found"
    L += ["", f"Probes: {probe_txt}. "
              f"WebRTC dumps: {', '.join(run['webrtc']) or 'none'}. Observations: "
              f"{len(run['obs'])} phases rated."]
    for w in run["warnings"] + s.get("warnings", []):
        L.append(f"- WARNING: {w}")
    hdr = ["Metric", "unit"] + [s["arm_names"].get(a, a) for a in arms] + (["idle (no apps)"] if idle_rows else [])
    L += ["", "### Per arm: median over phases [min–max] (n phases)", "",
          "| " + " | ".join(hdr) + " |", "|" + "---|" * len(hdr)]
    for k in keys:
        lab, unit, _ = label(k)
        cells = [cell([m.get(k) for m in rows if m["arm"] == a]) for a in arms]
        if idle_rows:
            cells.append(cell([m.get(k) for m in idle_rows]))
        L.append(f"| {'**' + lab + '**' if k in PRIMARIES else lab} | {unit} | " + " | ".join(cells) + " |")
    for a, b in PAIRS:
        if a not in arms or b not in arms:
            continue
        L += ["", f"### Paired by round: {a} minus {b}", "",
              "| Metric | unit | median difference | rounds better | sign-flip p | per round |", "|---|---|---|---|---|---|"]
        for k in keys:
            lab, unit, better = label(k)
            pr = paired(rows, k, a, b, better)
            if not pr:
                continue
            L.append(f"| {lab} | {unit} | {pr['median_diff']:+.4g} | "
                     f"{'–' if pr['better'] is None else str(pr['better']) + ' of ' + str(pr['n'])} | "
                     f"{'–' if pr['p'] is None else format(pr['p'], '.3f')} | "
                     f"{', '.join(format(d, '+.3g') for d in pr['diffs'])} |")
    return "\n".join(L), rows, v, g


def write_report(runs, out=None):
    """Report for one or more run folders -> (markdown text, [(network, verdict, guardrail)]). Writes <out> (default
    <first run>/report.md) and <out stem>_phases.csv. Used by main() and by the dashboard's Test page (abtest.py)."""
    parts, summary, all_rows, verdicts, win_rows, items = [], [], [], [], [], []
    drop = one = two = False
    for d in runs:
        run = load_run(d)
        one = one or is_same_device(run)
        txt, rows, v, g = report_run(run)
        if players_of(run):
            two = True
            items.append((run, rows))
        if is_line_drop(run):
            drop = True
            wr, rec = line_drop_rows(run)
            for m in wr + [dict(x, window="recovery") for x in rec]:
                win_rows.append(dict(m, network=run["setup"]["network"], run=os.path.basename(os.path.normpath(d))))
        parts.append(txt)
        summary.append(f"| {run['setup']['network']} | {v} | {g} |")
        verdicts.append((run["setup"]["network"], v, g))
        for m in rows:
            all_rows.append(dict(m, network=run["setup"]["network"], run=os.path.basename(os.path.normpath(d))))
    head = ["# Prioritise my call: real-network A/B results", "",
            "All figures are MEASURED with real devices and the real internet (a line marked EMULATED had its download "
            "capped on the gateway by tools/wan_cap.sh). Rule fixed before any data (revised 30 Nov 2026, still before "
            "data): priority HELPS on a network if, against VeriQoS without priority, the call's own round trip "
            f"(WebRTC; the UDP probe's p95 if there is no dump) is at least {MIN_GAIN_MS:.0f} ms lower, OR the call's "
            f"received video bitrate is at least {(MIN_GAIN_RATIO - 1) * 100:.0f}% higher (medians of per-round "
            "results), better in all rounds but at most one, sign-flip p <= 0.10, and the other metric does not get "
            f"worse by the mirror rule. Guardrail: the bulk download keeps >= {GUARD_RATIO * 100:.0f}% of its speed.", "",
            "| Network | Primary verdict | Bulk guardrail |", "|---|---|---|"] + summary + [""]
    if drop:
        head = ["# Line drops mid-call: VeriQoS vs plain CAKE, real-network A/B results", "",
                "All figures are MEASURED with real devices and the real internet; only the line's speed and its steps "
                "were EMULATED on the gateway (tools/wan_cap.sh). Rule fixed 9 Dec 2026 before any data "
                f"(docs/LINE_DROP_TEST.md, revised the same day before data): on the slow line, VeriQoS beats plain "
                f"CAKE at the typed-in speed if the call's excess p95 RTT (WebRTC, above its own before-drop median) "
                f"is at least {DROP_GAIN_MS:.0f} ms lower in all rounds but at most one (at least {DROP_N_MIN} rounds; a "
                f"round with no VeriQoS call data counts as failed) and frozen video is not more; VeriQoS beats plain "
                f"CAKE set safely low if bulk goodput over the whole window after the line returns is at least "
                f"{LOW_GAIN_RATIO:g}x in all rounds but at most one, with slow-line excess p95 RTT at most "
                f"{LOW_RTT_SLACK_MS:.0f} ms "
                "worse.", "", "| Network | Slow line: VeriQoS vs fixed CAKE | Normal line: VeriQoS vs safe-low CAKE |",
                "|---|---|---|"] + summary + [""]
    if one:
        head = ["# One laptop: call + download on the same device, real-network A/B results", "",
                "All figures are MEASURED with a real call and the real internet. Rule fixed 9 Dec 2026 before any data "
                "(docs/ONE_LAPTOP_TEST.md): each VeriQoS setup is compared with plain CAKE, round by round, on the "
                "call's own WebRTC stats. A round is better if the call's RTT is at least "
                f"{MIN_GAIN_MS:.0f} ms lower, OR its received video bitrate at least {(MIN_GAIN_RATIO - 1) * 100:.0f}% "
                f"higher, OR its frozen video at least {ONE_FREEZE_S:g} s less, and none of the three is worse by the "
                f"same margin. WINS = better in all rounds but at most one (at least {ONE_N_MIN} rounds). Rounds where "
                f"the laptop's download/upload ran less than {ONE_RUNNING_PCT:.0f}% of the time, or (Prioritise my "
                f"call) the download went over QUIC, are left out. Guardrail: the laptop's download/upload keeps "
                f">= {ONE_GUARD_RATIO * 100:.0f}% of its plain-CAKE speed.", "",
                "| Network | Primary verdict | Guardrail |", "|---|---|---|"] + summary + [""]
    if two:
        head = ["# Two players: cloud game + download on each device, real-network A/B results", "",
                "All figures are MEASURED with real cloud games and the real internet; only the line's speed and its "
                "steps were EMULATED on the gateway (tools/wan_cap.sh). Rule fixed 12 Dec 2026 before any data "
                "(docs/CLOUD_GAME_2P_TEST.md): each VeriQoS setup is compared with plain CAKE in every round, for each "
                "player's game, on that game's own WebRTC stats. A player-round is better if the game's RTT while the "
                f"line is slow (median, from the step down to the step back up) is at least {MIN_GAIN_MS:.0f} ms lower, OR its received video bitrate at least "
                f"{(MIN_GAIN_RATIO - 1) * 100:.0f}% higher, OR its frozen video at least {ONE_FREEZE_S:g} s less (these "
                f"two over the scored part of the phase), and none of the three is worse by the same margin. WINS = better in all player-rounds but at most one (at "
                f"least {ONE_N_MIN}). A player-round is left out if that player's download ran less than "
                f"{ONE_RUNNING_PCT:.0f}% of the scored time. Guardrail: each player's download keeps >= "
                f"{ONE_GUARD_RATIO * 100:.0f}% of its plain-CAKE speed.", "",
                "| Network | Primary verdict | Guardrail |", "|---|---|---|"] + summary + [""]
        if len(items) > 1:
            Lj, vj, gj = report_players(items)
            parts.append("\n".join([f"## All {len(items)} runs together", ""] + Lj))
            verdicts.append(("all runs", vj, gj))
    out = out or os.path.join(runs[0], "report.md")
    with open(out, "w") as f:
        f.write("\n".join(head + parts) + "\n")
    keys = sorted({k for m in all_rows for k in m}, key=lambda k: (k not in ("network", "run", "phase", "round", "arm"), k))
    csv_path = os.path.splitext(out)[0] + "_phases.csv"
    with open(csv_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(all_rows)
    if win_rows:                         # line-drop test: one row per line window, plus recovery times per phase
        keys = sorted({k for m in win_rows for k in m},
                      key=lambda k: (k not in ("network", "run", "phase", "round", "arm", "window", "line_mbit"), k))
        with open(os.path.splitext(out)[0] + "_windows.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=keys)
            w.writeheader()
            w.writerows(win_rows)
    return "\n".join(head + parts), verdicts, out, csv_path


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("runs", nargs="+")
    p.add_argument("--out", help="write the markdown report here (default: <first run>/report.md)")
    a = p.parse_args()
    text, _, out, csv_path = write_report(a.runs, a.out)
    print(text)
    print(f"\nwrote {out} and {csv_path}")


if __name__ == "__main__":
    main()
