"""Opt-in client probe reports (tools/vq_client_probe.py runs on a test client).

The client sends RAW round-trip samples (ms, or null for no reply). The gateway computes every statistic
itself, so all devices are summarised the same way. A report is attributed to a device by the HTTP
source address of the request, never by a name inside the report.
"""
import ipaddress, statistics, threading, time
from collections import deque

MAX_SAMPLES = 120          # per report
KEEP_S = 86400             # reports kept in memory for one day (history keeps them on disk)
STALE_S = 60.0             # a summary older than this is shown as stale
TARGET_KINDS = ("gateway", "internet")


def pctl(xs, q):
    """Nearest-rank percentile (no interpolation: every value shown was really measured)."""
    s = sorted(xs)
    if not s:
        return None
    k = max(0, min(len(s) - 1, int(round(q / 100 * len(s) + 0.5)) - 1))
    return s[k]


def summarise(samples):
    """samples: list of RTT ms or None (lost). -> dict with median, p95, jitter, loss, counts."""
    got = [float(x) for x in samples if x is not None]
    n = len(samples)
    out = {"sent": n, "received": len(got), "loss_pct": round(100 * (n - len(got)) / n, 1) if n else None,
           "median_ms": None, "p95_ms": None, "jitter_ms": None, "min_ms": None}
    if got:
        out["median_ms"] = round(statistics.median(got), 2)
        out["p95_ms"] = round(pctl(got, 95), 2)
        out["min_ms"] = round(min(got), 2)
    if len(got) >= 2:
        out["jitter_ms"] = round(statistics.mean(abs(b - a) for a, b in zip(got, got[1:])), 2)
    return out


def validate(body):
    """-> (report, None) or (None, error)."""
    kind = body.get("target_kind")
    if kind not in TARGET_KINDS:
        return None, "target_kind must be gateway or internet"
    try:
        target = str(ipaddress.ip_address(str(body.get("target", ""))))
    except ValueError:
        return None, "target must be an IP address"
    raw = body.get("samples_ms")
    if not isinstance(raw, list) or not raw or len(raw) > MAX_SAMPLES:
        return None, f"samples_ms must be a list of 1-{MAX_SAMPLES} values"
    samples = []
    for x in raw:
        if x is None:
            samples.append(None)
            continue
        try:
            v = float(x)
        except (TypeError, ValueError):
            return None, "each sample is a number (ms) or null (no reply)"
        if not 0 <= v < 60000:
            return None, "sample out of range"
        samples.append(v)
    try:
        interval = float(body.get("interval_s", 1.0))
    except (TypeError, ValueError):
        return None, "interval_s must be a number"
    if not 0.05 <= interval <= 60:
        return None, "interval_s out of range"
    return {"target_kind": kind, "target": target, "samples": samples, "interval_s": interval,
            "tool": str(body.get("tool", "vq_client_probe"))[:40]}, None


class ClientProbes:
    def __init__(self, history=None, site="", clock=time.time):
        self.lock = threading.Lock()
        self.reports = {}                     # client ip -> deque of reports
        self.history, self.site, self.clock = history, site, clock

    def add(self, client_ip, report):
        now = self.clock()
        s = summarise(report["samples"])
        r = dict(report, t=round(now, 2), client=client_ip,
                 window_s=round(len(report["samples"]) * report["interval_s"], 1), **s)
        r.pop("samples")
        with self.lock:
            q = self.reports.setdefault(client_ip, deque())
            q.append(r)
            while q and q[0]["t"] < now - KEEP_S:
                q.popleft()
        if self.history:
            self.history.client_probe(r, self.site)
        return r

    def latest(self, ips):
        """Newest report per target kind among the given addresses (a device may report from v4 or v6)."""
        now = self.clock()
        best = {}
        with self.lock:
            for ip in ips:
                for r in self.reports.get(ip, ()):
                    if r["target_kind"] not in best or r["t"] > best[r["target_kind"]]["t"]:
                        best[r["target_kind"]] = r
        out = {}
        for kind in TARGET_KINDS:
            r = best.get(kind)
            if not r:
                out[kind] = {"available": False, "reason": "no client probe report from this device "
                                                            "(run tools/vq_client_probe.py on it)"}
            elif r["received"] == 0:
                out[kind] = dict(r, available=False, reason=f"all {r['sent']} probes lost")
            elif now - r["t"] > STALE_S:
                out[kind] = dict(r, available=False, stale=True,
                                 reason=f"last report {int(now - r['t'])} s ago (stale)")
            else:
                out[kind] = dict(r, available=True)
        return out

    def series(self, ips, since=0.0):
        with self.lock:
            return sorted((r for ip in ips for r in self.reports.get(ip, ()) if r["t"] > since), key=lambda r: r["t"])
