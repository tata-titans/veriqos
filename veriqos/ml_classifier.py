#!/usr/bin/env python3
"""VeriQoS learned traffic classifier (EXPERIMENTAL) - metadata only, no payload, standard library only.

What it is
  A tree ensemble trained offline on our own gateway recordings (ml/own_steps.py, ml/own_cv.py; see
  docs/DATASET_AND_MODEL.md) and saved as plain JSON (veriqos/models/*.json.gz). This file walks those trees
  itself, so the gateway needs no numpy / scikit-learn and never unpickles anything.

What it reads
  The same packet rows the rules detector uses (time, direction, protocol, IP length). It computes
  the training features on 1-second windows: each 2-second detector step is split into two 1-second
  halves, each half with >= MIN_PKTS packets is scored, and the class probabilities are averaged.
  Ports and addresses are never features.

Labels
  The model knows call / streaming / bulk / interactive. The controller knows interactive / video_call /
  bulk, so: call -> video_call, streaming -> bulk (no priority lane, same as the rules), bulk -> bulk,
  interactive -> interactive. Below UNKNOWN_BELOW the answer is "unknown". A model file can carry its own,
  stricter confidence gate for call/game votes (meta "rt_min_conf"; own_gw2 = 0.90).

Limits (read before trusting it)
  Trained and tested on recordings from one home and one mobile line (docs/OWN_MODEL.md). Rules stay the
  default; the dashboard switches between them live.
"""
import gzip, json, math, os, struct

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_MODEL = os.path.join(HERE, "models", "own_gw2.json.gz")
SUB_WINDOW_S = 1.0          # the model was trained on 1-second windows
MIN_PKTS = 5                # same minimum as in training (ml/features.py)
IDLE_GAP, LARGE_PKT, SMALL_PKT = 0.1, 1200, 200
UNKNOWN_BELOW = 0.60        # merged-class probability below this -> "unknown"
TO_CONTROLLER = {"call": "video_call", "streaming": "bulk", "bulk": "bulk", "interactive": "interactive"}
CTRL_CLASSES = ["interactive", "video_call", "bulk"]
SHOWN = {"call": "call", "streaming": "streaming", "bulk": "download", "interactive": "interactive"}


# ---------------------------------------------------------------- features (pure-Python copy of ml/features.py)
def _mean(x):
    return sum(x) / len(x)


def _std(x):                                   # population std, as numpy's x.std()
    m = _mean(x)
    return math.sqrt(sum((v - m) ** 2 for v in x) / len(x))


def _pct(sorted_x, q):                         # numpy.percentile, method="linear"
    n = len(sorted_x)
    pos = q / 100.0 * (n - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, n - 1)
    t = pos - lo
    a, b = sorted_x[lo], sorted_x[hi]
    d = b - a
    return b - d * (1 - t) if t >= 0.5 else a + d * t


def _size_stats(x, p):
    keys = ("mean", "std", "min", "max", "p25", "p50", "p75", "frac_large", "frac_small")
    if not x:
        return {f"{p}_size_{k}": 0.0 for k in keys}
    s = sorted(x)
    n = len(x)
    return {f"{p}_size_mean": _mean(x), f"{p}_size_std": _std(x), f"{p}_size_min": float(s[0]),
            f"{p}_size_max": float(s[-1]), f"{p}_size_p25": _pct(s, 25), f"{p}_size_p50": _pct(s, 50),
            f"{p}_size_p75": _pct(s, 75), f"{p}_size_frac_large": sum(1 for v in x if v >= LARGE_PKT) / n,
            f"{p}_size_frac_small": sum(1 for v in x if v <= SMALL_PKT) / n}


def _iat_stats(t, p):
    out = {f"{p}_iat_{k}": 0.0 for k in ("mean", "std", "cv", "max", "frac_10_40ms")}
    if len(t) < 2:
        return out
    g = [b - a for a, b in zip(t, t[1:])]
    m, sd = _mean(g), _std(g)
    out.update({f"{p}_iat_mean": m, f"{p}_iat_std": sd, f"{p}_iat_cv": sd / m if m > 0 else 0.0,
                f"{p}_iat_max": max(g), f"{p}_iat_frac_10_40ms": sum(1 for v in g if 0.010 <= v <= 0.040) / len(g)})
    return out


def window_features(ts, size, dirn, proto_udp):
    """ts sorted ascending; size = IP lengths; dirn +1 = up (from the home device), -1 = down."""
    n = len(ts)
    size = [float(v) for v in size]
    up = [i for i in range(n) if dirn[i] > 0]
    dn = [i for i in range(n) if dirn[i] < 0]
    dur = float(ts[-1] - ts[0]) if n > 1 else 0.0
    rd = max(dur, 1e-3)
    b_up, b_dn = sum(size[i] for i in up), sum(size[i] for i in dn)
    f = {"proto_udp": 1.0 if proto_udp else 0.0, "duration": dur,
         "pkts": float(n), "pkts_up": float(len(up)), "pkts_dn": float(len(dn)),
         "bytes_up": b_up, "bytes_dn": b_dn, "pkt_rate": n / rd, "byte_rate": sum(size) / rd,
         "byte_rate_up": b_up / rd, "byte_rate_dn": b_dn / rd,
         "up_byte_frac": b_up / max(b_up + b_dn, 1.0), "up_pkt_frac": len(up) / n,
         "dir_change_frac": (sum(1 for a, b in zip(dirn, dirn[1:]) if a != b) / (n - 1)) if n > 1 else 0.0}
    f.update(_size_stats(size, "all"))
    f.update(_size_stats([size[i] for i in up], "up"))
    f.update(_size_stats([size[i] for i in dn], "dn"))
    f.update(_iat_stats(list(ts), "all"))
    f.update(_iat_stats([ts[i] for i in up], "up"))
    f.update(_iat_stats([ts[i] for i in dn], "dn"))
    gaps = [b - a for a, b in zip(ts, ts[1:])]
    idle = [g for g in gaps if g > IDLE_GAP]
    f.update({"n_bursts": float(len(idle) + 1), "idle_count": float(len(idle)),
              "idle_mean": _mean(idle) if idle else 0.0, "idle_max": max(idle) if idle else 0.0,
              "idle_frac": sum(idle) / rd if idle else 0.0})
    return f


# ---------------------------------------------------------------- the forest
def _f32(x):
    """scikit-learn compares features as float32; do the same so the trees take the same branches."""
    try:
        return struct.unpack("f", struct.pack("f", x))[0]
    except OverflowError:
        return math.copysign(math.inf, x)


class Forest:
    def __init__(self, path=DEFAULT_MODEL):
        opener = gzip.open if path.endswith(".gz") else open
        with opener(path, "rt") as fh:
            m = json.load(fh)
        if m.get("format") != "veriqos-forest-1":
            raise ValueError(f"{path}: not a VeriQoS forest file")
        self.path, self.meta = path, m.get("meta", {})
        self.features, self.classes, self.trees = m["features"], m["classes"], m["trees"]
        for t in self.trees:
            if not (len(t["f"]) == len(t["t"]) == len(t["l"]) == len(t["r"]) == len(t["v"])):
                raise ValueError(f"{path}: damaged tree")

    def proba(self, feats):
        x = [_f32(float(feats.get(c, -1.0) if feats.get(c) is not None else -1.0)) for c in self.features]
        acc = [0.0] * len(self.classes)
        for t in self.trees:
            f, th, left, right, val = t["f"], t["t"], t["l"], t["r"], t["v"]
            i = 0
            while left[i] != -1:
                i = left[i] if x[f[i]] <= th[i] else right[i]
            for k, v in enumerate(val[i]):
                acc[k] += v
        n = len(self.trees)
        return {c: acc[k] / n for k, c in enumerate(self.classes)}


# ---------------------------------------------------------------- live use
def sub_windows(pkts, t0, width=SUB_WINDOW_S, span=2.0):
    """pkts = [(t, dir, length)] of one flow in one detector step. Yields the 1-second halves with enough packets."""
    for k in range(int(round(span / width))):
        a, b = t0 + k * width, t0 + (k + 1) * width
        ps = sorted(p for p in pkts if a <= p[0] < b)
        if len(ps) >= MIN_PKTS:
            yield ps


def classify(model, pkts, proto, t0, span=2.0):
    """Returns (label, confidence, reasons, detail) like classifier.rules_classify plus a detail dict,
    or None when no 1-second half has enough packets."""
    probs, n = None, 0
    for ps in sub_windows(pkts, t0, span=span):
        f = window_features([p[0] for p in ps], [p[2] for p in ps], [1 if p[1] == "up" else -1 for p in ps],
                            proto == "udp")
        pr = model.proba(f)
        probs = pr if probs is None else {c: probs[c] + pr[c] for c in pr}
        n += 1
    if not n:
        return None
    probs = {c: v / n for c, v in probs.items()}
    merged = {c: 0.0 for c in CTRL_CLASSES}
    for c, v in probs.items():
        merged[TO_CONTROLLER[c]] += v
    best = max(merged, key=merged.get)
    conf = merged[best]
    top = max(probs, key=probs.get)
    reasons = [f"random forest ({len(model.trees)} trees, {n} x 1 s window{'s' if n > 1 else ''})",
               f"model says {SHOWN[top]} {probs[top]:.0%}"]
    if top == "streaming":
        reasons.append("streaming is treated as a download (no priority lane)")
    label = best if conf >= UNKNOWN_BELOW else "unknown"
    return label, conf, reasons, {"probs": {c: round(v, 3) for c, v in probs.items()}, "windows": n}


def flow_packets(rows, lan, is_home):
    """Group detector rows by the same flow key classifier.flow_windows_rows uses."""
    flows = {}
    for r in rows:
        src_home = is_home(r["src"], lan)
        home, hport, rem, rport = ((r["src"], r["sport"], r["dst"], r["dport"]) if src_home
                                   else (r["dst"], r["dport"], r["src"], r["sport"]))
        key = (r["proto"], home, int(hport), rem, int(rport))
        flows.setdefault(key, []).append((float(r["t"]), r["dir"], int(r["length"])))
    return flows


def rt_min_conf(model, default):
    """The confidence an ML call/game vote needs to count towards protection: the model file's own gate
    (meta "rt_min_conf") if it has one and it is stricter, else the detector's default."""
    try:
        v = float((model.meta or {}).get("rt_min_conf", default)) if model else default
    except (TypeError, ValueError):
        return default
    return v if default <= v < 1.0 else default


def load(path=None):
    """(model, error): never raises, so a missing or broken model file cannot stop the controller."""
    path = path or DEFAULT_MODEL
    try:
        return Forest(path), None
    except (OSError, ValueError, KeyError, TypeError, EOFError) as e:
        return None, f"ML model not loaded ({os.path.basename(path)}): {e}"
