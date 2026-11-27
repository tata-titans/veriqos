#!/usr/bin/env python3
"""VeriQoS traffic classifier - metadata only, no payload.

What it reads, per packet, on the router's home-side interface:
  arrival time, direction (to / from the home), IP version, protocol number
  (TCP/UDP), addresses, ports and the length field of the IP header.
It never reads or stores payload. Ports are used ONLY to keep flows apart,
never as a classification feature (so it cannot "cheat" with known ports).

  capture  record packet headers for N seconds into a small CSV
           (run inside the router namespace: ip netns exec vq-rtr ...)
  The rest is a library used by make_report.py:
  flow_windows()  turn packets into per-flow 2-second feature windows
  rules_classify() deterministic, explainable rules + confidence
  knn_classify()   a small learned model (k nearest neighbours) for comparison

Classes: interactive (voice / game: small packets, steady, both ways),
         video_call (UDP media: medium rate, sent in frame bursts),
         bulk (downloads, sync, backup: rate-led, large packets).
A window whose best rule score is too low is labelled "unknown"
(low confidence) instead of being forced into a class. A user can correct a
device or flow with an override (see apply_overrides).
"""
import argparse, csv, ipaddress, math, os, resource, socket, statistics, struct, time
from collections import defaultdict

WINDOW_S = 2.0
MIN_PKTS = 10                       # fewer packets than this in a window: not classified
CLASSES = ["interactive", "video_call", "bulk"]
LAN = [ipaddress.ip_network("10.0.1.0/24"), ipaddress.ip_network("fd00:1::/64")]
UNKNOWN_BELOW = 0.70                # rule score below this -> "unknown"


# ---------------------------------------------------------------- capture
def capture(dev, duration, out):
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.ntohs(0x0003))
    s.bind((dev, 0))
    s.settimeout(0.5)
    buf = bytearray(80)             # copy only the first 80 bytes: headers, never payload
    n_rows, stop = 0, time.time() + duration
    with open(out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["t", "dir", "proto", "src", "sport", "dst", "dport", "length"])
        while time.time() < stop:
            try:
                n, addr = s.recvfrom_into(buf, 80)
            except socket.timeout:
                continue
            t = time.time()
            direction = "down" if addr[2] == socket.PACKET_OUTGOING else "up"
            rec = parse(bytes(buf[:n]))
            if rec:
                w.writerow([f"{t:.6f}", direction, *rec]); n_rows += 1
    ru = resource.getrusage(resource.RUSAGE_SELF)
    return n_rows, (ru.ru_utime + ru.ru_stime) / duration * 100


def parse(b):
    if len(b) < 14:
        return None
    eth = struct.unpack_from("!H", b, 12)[0]
    if eth == 0x0800 and len(b) >= 34:
        ihl = (b[14] & 0x0F) * 4
        length, proto = struct.unpack_from("!H", b, 16)[0], b[23]
        src, dst = socket.inet_ntop(socket.AF_INET, b[26:30]), socket.inet_ntop(socket.AF_INET, b[30:34])
        off = 14 + ihl
    elif eth == 0x86DD and len(b) >= 54:
        length, proto = struct.unpack_from("!H", b, 18)[0] + 40, b[20]
        src, dst = socket.inet_ntop(socket.AF_INET6, b[22:38]), socket.inet_ntop(socket.AF_INET6, b[38:54])
        off = 54
    else:
        return None
    if proto not in (6, 17) or len(b) < off + 4:
        return None
    sport, dport = struct.unpack_from("!HH", b, off)
    return ["udp" if proto == 17 else "tcp", src, sport, dst, dport, length]


# ---------------------------------------------------------------- features
def is_home(ip, lan=None):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(a in n for n in (lan or LAN))


def flow_windows(packets_csv, t0=None, lan=None):
    """Yields dicts: {key, remote_port, window, features...} per flow per 2 s window."""
    return flow_windows_rows(csv.DictReader(open(packets_csv)), t0, lan)


def flow_windows_rows(rows, t0=None, lan=None):
    """Same, from rows already in memory (the live detector inside the controller).
    Each row: {"t", "dir", "proto", "src", "sport", "dst", "dport", "length"}."""
    flows = defaultdict(list)
    for r in rows:
        src_home = is_home(r["src"], lan)
        home, hport, rem, rport = ((r["src"], r["sport"], r["dst"], r["dport"]) if src_home
                                   else (r["dst"], r["dport"], r["src"], r["sport"]))
        key = (r["proto"], home, int(hport), rem, int(rport))
        flows[key].append((float(r["t"]), r["dir"], int(r["length"])))
    out = []
    for key, pk in flows.items():
        pk.sort()
        start = t0 if t0 is not None else pk[0][0]
        wins = defaultdict(list)
        for p in pk:
            wins[int((p[0] - start) // WINDOW_S)].append(p)
        for wi, ps in sorted(wins.items()):
            if len(ps) < MIN_PKTS:
                continue
            f = features(ps, key[0])
            f.update({"key": key, "remote_port": key[4], "window": wi})
            out.append(f)
    return out


def features(ps, proto):
    down = [p for p in ps if p[1] == "down"]
    up = [p for p in ps if p[1] == "up"]
    dom = down if len(down) >= len(up) else up
    def kbps(x):
        return sum(p[2] for p in x) * 8 / 1000 / WINDOW_S
    lens = [p[2] for p in ps]
    mean_len = statistics.mean(lens)
    dom_lens = [p[2] for p in dom] or [0]
    # bursts in the dominant direction: packets less than 2 ms apart belong to one burst
    times = [p[0] for p in dom]
    bursts, cur = [], 1
    for a, b in zip(times, times[1:]):
        if b - a < 0.002:
            cur += 1
        else:
            bursts.append(cur); cur = 1
    bursts.append(cur)
    starts, acc = [times[0]] if times else [], 0
    for a, b in zip(times, times[1:]):
        if b - a >= 0.002:
            starts.append(b)
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    gap_cv = (statistics.pstdev(gaps) / statistics.mean(gaps)) if len(gaps) > 2 and statistics.mean(gaps) > 0 else 1.0
    total_pps = len(ps) / WINDOW_S
    return {
        "udp": 1.0 if proto == "udp" else 0.0,
        "kbps": kbps(down) + kbps(up),
        "down_kbps": kbps(down), "up_kbps": kbps(up),
        "dom_kbps": kbps(dom),
        "pps": total_pps,
        "mean_len": mean_len,
        "dom_mean_len": statistics.mean(dom_lens),
        "small_frac": sum(1 for x in lens if x < 300) / len(lens),
        "sym": min(len(up), len(down)) / max(len(up), len(down), 1),
        "burst_rate": len(bursts) / WINDOW_S,
        "burst_pkts": statistics.mean(bursts),
        "gap_cv": gap_cv,
    }


# ---------------------------------------------------------------- deterministic rules
RULES = {
    "interactive": [
        ("small packets (avg < 300 B)",       lambda f: f["mean_len"] < 300),
        ("low rate (< 600 kbit/s)",           lambda f: f["kbps"] < 600),
        ("steady 15-200 packets/s",           lambda f: 15 <= f["pps"] <= 200),
        ("both directions active",            lambda f: f["sym"] > 0.5),
    ],
    "video_call": [
        ("UDP",                               lambda f: f["udp"] == 1.0),
        ("medium rate (0.3-8 Mbit/s)",        lambda f: 300 <= f["dom_kbps"] <= 8000),
        ("large packets (avg >= 500 B)",      lambda f: f["dom_mean_len"] >= 500),
        ("frame bursts 10-65 per second",     lambda f: 10 <= f["burst_rate"] <= 65),
        ("regular frame timing",              lambda f: f["gap_cv"] < 0.6),
    ],
    "bulk": [
        ("high or elastic rate (>= 1 Mbit/s)", lambda f: f["dom_kbps"] >= 1000),
        ("large packets (avg >= 900 B)",      lambda f: f["dom_mean_len"] >= 900),
        ("one direction dominates",           lambda f: f["sym"] < 0.6 or f["udp"] == 0.0),
        ("no regular frame timing",           lambda f: not (10 <= f["burst_rate"] <= 65 and f["gap_cv"] < 0.6
                                                             and f["udp"] == 1.0)),
    ],
}


def rules_classify(f):
    """Returns (label, confidence, reasons). Confidence = share of the winning
    class's checks that passed, reduced if a second class also fits well."""
    scores = {c: sum(1 for _, test in RULES[c] if test(f)) / len(RULES[c]) for c in CLASSES}
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    (best, s1), (_, s2) = ranked[0], ranked[1]
    conf = s1 * (1 - 0.5 * s2)          # 1.0 = all checks pass and no other class fits at all
    reasons = [name for name, test in RULES[best] if test(f)]
    if s1 < UNKNOWN_BELOW:
        return "unknown", conf, reasons
    return best, conf, reasons


# ---------------------------------------------------------------- learned model (for comparison)
FEATS = ["udp", "kbps", "dom_kbps", "pps", "mean_len", "dom_mean_len", "small_frac", "sym",
         "burst_rate", "burst_pkts", "gap_cv"]
LOG_FEATS = {"kbps", "dom_kbps", "pps", "burst_rate", "burst_pkts"}


def vec(f):
    return [math.log1p(f[k]) if k in LOG_FEATS else f[k] for k in FEATS]


class KNN:
    def __init__(self, k=5):
        self.k = k

    def fit(self, X, y):
        cols = list(zip(*X))
        self.mu = [statistics.mean(c) for c in cols]
        self.sd = [statistics.pstdev(c) or 1.0 for c in cols]
        self.X = [self._z(x) for x in X]
        self.y = y
        return self

    def _z(self, x):
        return [(a - m) / s for a, m, s in zip(x, self.mu, self.sd)]

    def predict(self, x):
        z = self._z(x)
        d = sorted(((sum((a - b) ** 2 for a, b in zip(z, xi)), yi) for xi, yi in zip(self.X, self.y)))[:self.k]
        votes = defaultdict(int)
        for _, yi in d:
            votes[yi] += 1
        lab, n = max(votes.items(), key=lambda kv: kv[1])
        return lab, n / self.k


# ---------------------------------------------------------------- user correction
def apply_overrides(label, f, overrides):
    """overrides: {"10.0.1.30": "bulk", "10.0.1.30/udp": "video_call"} - the user's corrections win."""
    home, proto = f["key"][1], f["key"][0]
    return overrides.get(f"{home}/{proto}", overrides.get(home, label))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("capture")
    c.add_argument("--dev", default="lan0"); c.add_argument("--duration", type=float, required=True)
    c.add_argument("--out", required=True)
    a = p.parse_args()
    if a.cmd == "capture":
        n, cpu = capture(a.dev, a.duration, a.out)
        with open(os.path.splitext(a.out)[0] + "_cpu.txt", "w") as f:
            f.write(f"{cpu:.2f}\n")
        print(f"captured {n} packet headers; capture CPU {cpu:.1f}% of one core")


if __name__ == "__main__":
    main()
