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
         ("ml", "auto"), ("prio", "ml")]                     # last two: the 4-arm test (off / auto / ml / prio)
ALL_ARMS = ("off", "auto", "prio", "rules", "ml")      # rules / ml: automatic protection, classifier impact test
ROLE_ORDER = ["call", "game", "stream", "bulk", "others"]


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
        role = re.sub(r"^webrtc-|\.(json|txt)$", "", os.path.basename(path))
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
        run["webrtc"][role] = g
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
    dl = [x["value"] for x in win if x["kind"] == "dl" and x["value"] is not None]
    if dl:
        out["dl_med_mbit"] = r(statistics.median(dl), 2)
        out["dl_p10_mbit"] = r(pct(dl, 10), 2)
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
    return out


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
        if up:
            m[f"{role}.gw_up_med_mbit"] = r(statistics.median(up), 2)
    for role, ips in (run["setup"].get("roles") or {}).items():     # share of samples auto-protected (rules/ml arms)
        hits = [any(str(x).split(" ")[0] in ips for x in (s.get("auto_protected") or [])) for s in smp]
        if hits:
            m[f"{role}.auto_lane_pct"] = r(100.0 * sum(hits) / len(hits), 1)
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
        rt = [p.get("rtt_ms") for p in w]
        if [x for x in rt if x is not None]:
            m["gw.own_probe_rtt_med_ms"] = r(med(rt), 1)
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
    who = {"gw": "gateway", "obs": "blind rating"}.get(role, f"{role} device")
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
          f"{s['args']['settle_s']} s not scored. Priority for: {', '.join(s['prioritise'])} "
          f"({', '.join(s['prio_hosts'])}). One setup, one session: describe it, do not generalise.", ""]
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
    if notheld:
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
    parts, summary, all_rows, verdicts = [], [], [], []
    for d in runs:
        run = load_run(d)
        txt, rows, v, g = report_run(run)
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
    out = out or os.path.join(runs[0], "report.md")
    with open(out, "w") as f:
        f.write("\n".join(head + parts) + "\n")
    keys = sorted({k for m in all_rows for k in m}, key=lambda k: (k not in ("network", "run", "phase", "round", "arm"), k))
    csv_path = os.path.splitext(out)[0] + "_phases.csv"
    with open(csv_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(all_rows)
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
