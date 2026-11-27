"""Test context, diagnostics and export for the dashboard (read-only; nothing here changes shaping).

  RunContext   run id, build revision, topology, current test phase, harness events (load start, known line
               step, demand), so graphs and exports can be read later without guessing.
  adaptation() time from a known line step until the controller limit settled (method below)
  limit_changes() how often the limit moves, and whether the line was steady meanwhile
  fairness_extra() slowest 1 s rate and stalled seconds from the 1 s metrics
  process_health() CPU and memory of this process
  export_*()   CSV / JSON with units, sources, data kind, sample counts and gaps
"""
import csv, io, json, os, resource, subprocess, threading, time
from collections import deque

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVENT_KINDS = ("phase", "load_start", "load_stop", "line_step", "intent", "note", "demand")
SETTLE_S = 5.0
SETTLE_BAND = (0.70, 1.00)
ADAPT_METHOD = (f"first 1 s sample after the step where the controller limit is <= the new line speed and stays "
                f"within {int(SETTLE_BAND[0]*100)}-{int(SETTLE_BAND[1]*100)}% of it for {SETTLE_S:.0f} s; "
                f"resolution 1 s (estimated)")


def build_revision(root=ROOT):
    try:
        r = subprocess.run(["git", "-C", root, "rev-parse", "--short=12", "HEAD"], capture_output=True, text=True,
                           timeout=2)
        rev = r.stdout.strip() if r.returncode == 0 else None
        d = subprocess.run(["git", "-C", root, "status", "--porcelain", "--untracked-files=no"],
                           capture_output=True, text=True, timeout=2)
        dirty = bool(d.stdout.strip()) if d.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        rev, dirty = None, None
    if not rev:
        try:                                     # no git binary: read the checked-out commit directly
            head = open(os.path.join(root, ".git", "HEAD")).read().strip()
            if head.startswith("ref: "):
                head = open(os.path.join(root, ".git", head[5:])).read().strip()
            rev = head[:12]
        except OSError:
            rev = None
    return {"revision": rev or "unknown", "dirty": dirty}


def data_kind(cfg):
    if cfg.get("data_kind"):
        return cfg["data_kind"]
    if cfg["probe"].get("mode") == "veriqos":
        return "emulated"                        # namespace lab: emulated line, emulated internet
    if cfg.get("line_api"):
        return "real internet, emulated line cap"
    return "real"


class RunContext:
    def __init__(self, cfg, clock=time.time):
        self.clock = clock
        self.lock = threading.Lock()
        self.t0 = clock()
        self.run_id = time.strftime("run-%Y%m%d-%H%M%S", time.localtime(self.t0))
        self.build = build_revision()
        self.cfg = cfg
        self.phase = {"name": "idle", "t": round(self.t0, 2), "source": "controller start"}
        self.events = deque(maxlen=500)
        self.demand = {"hosts": [], "t": None}

    def topology(self):
        c = self.cfg
        return {"site": c.get("name"), "label": c.get("label", ""), "wan_dev": c["up_dev"], "lan_dev": c["down_dev"],
                "detector_dev": c["up_dev"] if c["detect"].get("side", "wan") == "wan" else c["lan_dev"],
                "lan_prefixes": c["lan_prefixes"], "marker": c["marker"], "probe": c["probe"].get("mode"),
                "plan_mbit": {"down": c["plan_down_mbit"], "up": c["plan_up_mbit"]}, "data_kind": data_kind(c)}

    def add(self, kind, body, source="harness"):
        """-> (event, None) or (None, error)."""
        if kind not in EVENT_KINDS:
            return None, f"kind must be one of {', '.join(EVENT_KINDS)}"
        now = self.clock()
        e = {"t": round(float(body.get("t") or now), 2), "kind": kind, "source": str(source)[:32],
             "note": str(body.get("note", ""))[:200]}
        if kind == "phase":
            e["phase"] = str(body.get("phase", ""))[:40] or "unnamed"
        if kind == "line_step":
            try:
                e["direction"] = body.get("direction", "down")
                if e["direction"] not in ("down", "up"):
                    return None, "direction must be down or up"
                e["line_mbit"] = float(body["line_mbit"])
                if not 0 < e["line_mbit"] < 100000:
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                return None, "line_step needs line_mbit > 0 (the known new line speed)"
            e["known"] = bool(body.get("known", True))
        if kind == "demand":
            hosts = body.get("hosts")
            if not isinstance(hosts, list) or len(hosts) > 32:
                return None, "demand needs hosts: [addresses of devices that are downloading]"
            e["hosts"] = [str(h)[:45] for h in hosts]
        with self.lock:
            if kind == "phase":
                self.phase = {"name": e["phase"], "t": e["t"], "source": e["source"]}
            if kind == "demand":
                self.demand = {"hosts": e["hosts"], "t": e["t"]}
            self.events.append(e)
        return e, None

    def snapshot(self):
        with self.lock:
            return {"run_id": self.run_id, "started": round(self.t0, 2), "build": self.build,
                    "topology": self.topology(), "phase": dict(self.phase), "demand": dict(self.demand),
                    "events": list(self.events)}


# ---------------------------------------------------------------- diagnostics from the 1 s metrics
def adaptation(points, steps):
    """points: metrics dicts (t, limit_mbit); steps: line_step events. -> one result per step."""
    out = []
    for i, st in enumerate(steps):
        d, line = st.get("direction", "down"), st["line_mbit"]
        end = steps[i + 1]["t"] if i + 1 < len(steps) else float("inf")
        seq = [(p["t"], (p.get("limit_mbit") or {}).get(d)) for p in points if st["t"] <= p["t"] < end]
        seq = [(t, v) for t, v in seq if v is not None]
        res = {"t": st["t"], "direction": d, "line_mbit": line, "method": ADAPT_METHOD, "settled_t": None,
               "adapt_s": None, "limit_before_mbit": None}
        before = [(p.get("limit_mbit") or {}).get(d) for p in points if p["t"] < st["t"]]
        before = [v for v in before if v is not None]
        res["limit_before_mbit"] = before[-1] if before else None
        for j, (t, v) in enumerate(seq):
            if v > line * SETTLE_BAND[1] + 1e-9:
                continue
            win = [x for tt, x in seq[j:] if tt <= t + SETTLE_S]
            if seq[-1][0] < t + SETTLE_S:
                break                           # not enough samples yet to call it settled
            if all(SETTLE_BAND[0] * line <= x <= SETTLE_BAND[1] * line + 1e-9 for x in win):
                res["settled_t"], res["adapt_s"] = t, round(t - st["t"], 1)
                break
        res["status"] = ("settled" if res["adapt_s"] is not None else
                         "not settled yet" if not seq or seq[-1][0] < st["t"] + 60 else "did not settle within the run")
        out.append(res)
    return out


def limit_changes(points, steps, now, span=300.0):
    out = {}
    for d in ("down", "up"):
        seq = [(p["t"], (p.get("limit_mbit") or {}).get(d)) for p in points if p["t"] > now - span]
        seq = [(t, v) for t, v in seq if v is not None]
        n = sum(1 for (_, a), (_, b) in zip(seq, seq[1:]) if a and abs(b - a) / a >= 0.01)
        covered = seq[-1][0] - seq[0][0] if len(seq) >= 2 else 0
        steady = not any(s["t"] > now - span and s.get("direction", "down") == d for s in steps)
        out[d] = {"changes": n, "per_min": round(n * 60 / covered, 2) if covered >= 30 else None,
                  "span_s": round(covered), "line_steady": steady,
                  "note": "no known line step in this window" if steady else "a known line step happened in this window"}
    return out


def fairness_extra(points, span=300.0, now=None):
    now = now if now is not None else (points[-1]["t"] if points else 0)
    pts = [p for p in points if p["t"] > now - span and p.get("bulk_devices", 0) >= 2]
    slow = [p.get("slowest_bulk_mbit") for p in pts if p.get("slowest_bulk_mbit") is not None]
    return {"seconds_competing": len(pts), "slowest_1s_mbit": min(slow) if slow else None,
            "stalled_s": sum(1 for v in slow if v < 0.05), "span_s": span,
            "method": "from 1 s detector samples; stalled = slowest competing download < 0.05 Mbit/s (observed)"}


class CpuMeter:
    def __init__(self):
        self.prev = None

    def read(self):
        ru = resource.getrusage(resource.RUSAGE_SELF)
        now, cpu = time.time(), ru.ru_utime + ru.ru_stime
        pct = None
        if self.prev and now - self.prev[0] >= 0.5:
            pct = round(100 * (cpu - self.prev[1]) / (now - self.prev[0]), 1)
        if not self.prev or now - self.prev[0] >= 0.5:
            self.prev = (now, cpu)
        rss = None
        try:
            for line in open("/proc/self/status"):
                if line.startswith("VmRSS:"):
                    rss = round(int(line.split()[1]) / 1024, 1)
        except OSError:
            pass
        return {"cpu_pct_one_core": pct, "rss_mb": rss, "cpu_s_total": round(cpu, 2)}


def watchdog_events(logdir, limit=20):
    path = os.path.join(logdir, "watchdog.jsonl")
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 16384))
            lines = f.read().decode(errors="replace").splitlines()[-limit:]
    except OSError:
        return None
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


# ---------------------------------------------------------------- export
def gaps(ts, expect_s=1.0, min_gap_s=2.5):
    out = []
    for a, b in zip(ts, ts[1:]):
        if b - a > min_gap_s:
            out.append([round(a, 2), round(b, 2)])
    return out


def export(meta, cols, rows, events, units, fmt="json"):
    ts = [r[0] for r in rows]
    span = meta["end"] - meta["start"]
    meta = dict(meta, samples=len(rows), expected_samples=int(span), gaps=gaps(ts),
                coverage_pct=round(100 * len(rows) / span, 1) if span > 0 else None,
                columns={c: {"unit": units.get(c, ("", "", ""))[0], "source": units.get(c, ("", "", ""))[1],
                             "kind": units.get(c, ("", "", ""))[2]} for c in cols if c != "t"},
                null_counts={c: sum(1 for r in rows if r[i] is None) for i, c in enumerate(cols) if c != "t"})
    if fmt == "csv":
        buf = io.StringIO()
        for k in ("run_id", "build", "topology", "data_kind", "window", "start", "end", "samples", "expected_samples",
                  "coverage_pct", "gaps", "store"):
            buf.write(f"# {k}: {json.dumps(meta.get(k))}\n")
        for c, u in meta["columns"].items():
            buf.write(f"# column {c}: unit={u['unit']}; kind={u['kind']}; source={u['source']}\n")
        for e in events:
            buf.write(f"# event {e[0]:.2f} {e[1]}: {str(e[2] or '').replace(chr(10), ' ')}\n")
        w = csv.writer(buf)
        w.writerow(cols)
        for r in rows:
            w.writerow(["" if v is None else v for v in r])
        return "text/csv", buf.getvalue()
    return "application/json", json.dumps({"meta": meta, "events": [{"t": e[0], "event": e[1], "detail": e[2]} for e in events],
                                           "columns": cols, "rows": rows})
