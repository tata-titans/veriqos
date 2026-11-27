"""Dashboard history: keeps the controller's once-a-second measurements on disk so the dashboard can show
the last 10 minutes, 1 hour or 1 day (and survives a controller restart).

One small SQLite file (Python standard library, no server):
  samples  one row per second: latency, jitter, loss, speeds, limits, queue, added lag, call-quality estimate
  events   decisions with a receipt (kept / rolled back / intent / safe mode) to mark on the graphs

Bounded: rows older than `keep_days` are deleted (checked every 10 min); about 2.5 MB per day of 1-s rows.
Cheap: writes are batched (one commit every `commit_every_s`), reads aggregate in SQL into at most
`max_points` time buckets per window, so a 1-day graph is ~300 points, not 86,400.
Honest: a value that was not measured is stored as NULL and stays a gap on the graph, never a 0.
Nothing here reads packets; it only stores numbers the controller already measured.
"""
import os, sqlite3, threading, time

# column name -> how to read it from a metrics point (controller.metrics_tick)
COLS = {
    "rtt_ms": lambda p: p.get("rtt_ms"),
    "jitter_ms": lambda p: p.get("jitter_ms"),
    "loss_pct": lambda p: p.get("probe_loss_pct"),
    "down_mbit": lambda p: (p.get("mbit") or {}).get("down"),
    "up_mbit": lambda p: (p.get("mbit") or {}).get("up"),
    "limit_down_mbit": lambda p: (p.get("limit_mbit") or {}).get("down"),
    "limit_up_mbit": lambda p: (p.get("limit_mbit") or {}).get("up"),
    "queue_down_ms": lambda p: (p.get("queue_ms") or {}).get("down"),
    "queue_up_ms": lambda p: (p.get("queue_ms") or {}).get("up"),
    "added_down_ms": lambda p: (p.get("added_ms") or {}).get("down"),
    "added_up_ms": lambda p: (p.get("added_ms") or {}).get("up"),
    "drop_down_pct": lambda p: (p.get("cake_drop_pct") or {}).get("down"),
    "mos": lambda p: p.get("mos"),
    "gw_rtt_ms": lambda p: p.get("gw_rtt_ms"),               # real-line monitor: Mac -> phone/router
    "speedtest_down_mbit": lambda p: p.get("speedtest_down_mbit"),   # real-line monitor: periodic test
}
# how each column is summarised inside a time bucket (worst case matters for lag, so max is kept too)
AGG = {"rtt_ms": ("avg", "max"), "jitter_ms": ("avg",), "loss_pct": ("avg", "max"), "down_mbit": ("avg",),
       "up_mbit": ("avg",), "limit_down_mbit": ("avg", "min"), "limit_up_mbit": ("avg",),
       "queue_down_ms": ("avg", "max"), "queue_up_ms": ("avg", "max"), "added_down_ms": ("avg", "max"),
       "added_up_ms": ("avg", "max"), "drop_down_pct": ("avg",), "mos": ("avg", "min"),
       "gw_rtt_ms": ("avg", "max"), "speedtest_down_mbit": ("max",)}
WINDOWS = {"10m": 600, "1h": 3600, "1d": 86400, "7d": 7 * 86400}


class History:
    def __init__(self, path, keep_days=7.0, commit_every_s=10.0, max_points=300, clock=time.time):
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, exist_ok=True)
        self.path, self.keep_s, self.commit_every_s = path, keep_days * 86400, commit_every_s
        self.max_points, self.clock = max_points, clock
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS samples (t REAL PRIMARY KEY, site TEXT, "
                        + ", ".join(f"{c} REAL" for c in COLS) + ")")
        have = {r[1] for r in self.db.execute("PRAGMA table_info(samples)")}
        for c in COLS:                       # files made by an older version get the new columns (NULL)
            if c not in have:
                self.db.execute(f"ALTER TABLE samples ADD COLUMN {c} REAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS events (t REAL, site TEXT, event TEXT, receipt TEXT)")
        self.db.execute("CREATE INDEX IF NOT EXISTS events_t ON events(t)")
        self.db.commit()
        self.last_commit = self.last_prune = 0.0
        self.pending = 0

    def record(self, p, site=""):
        """Store one metrics point (called once a second). Never raises into the control loop."""
        try:
            with self.lock:
                self.db.execute(f"INSERT OR REPLACE INTO samples (t, site, {', '.join(COLS)}) VALUES "
                                f"(?, ?, {', '.join('?' * len(COLS))})",
                                [p["t"], site] + [_num(f(p)) for f in COLS.values()])
                self.pending += 1
                self._maybe_commit(p["t"])
            return True
        except (sqlite3.Error, KeyError, TypeError):
            return False

    def event(self, t, event, receipt, site=""):
        try:
            with self.lock:
                self.db.execute("INSERT INTO events VALUES (?, ?, ?, ?)", (t, site, event, receipt))
                self.pending += 1
                self._maybe_commit(t)
        except sqlite3.Error:
            pass

    def _maybe_commit(self, now):
        if now - self.last_commit >= self.commit_every_s:
            self.db.commit()
            self.last_commit, self.pending = now, 0
        if now - self.last_prune >= 600:
            self.last_prune = now
            self.db.execute("DELETE FROM samples WHERE t < ?", (now - self.keep_s,))
            self.db.execute("DELETE FROM events WHERE t < ?", (now - self.keep_s,))
            self.db.commit()

    def flush(self):
        with self.lock:
            self.db.commit()
            self.pending = 0

    def close(self):
        with self.lock:
            self.db.commit()
            self.db.close()

    def query(self, window="10m", end=None):
        """Aggregated series for the dashboard. window: one of WINDOWS or seconds."""
        span = WINDOWS.get(window) or float(window)
        span = max(60.0, min(span, self.keep_s))
        end = self.clock() if end is None else end
        start = end - span
        bucket = max(1.0, span / self.max_points)
        sel = ", ".join(f"{fn.upper()}({c}) AS {c}_{fn}" for c, fns in AGG.items() for fn in fns)
        with self.lock:
            cur = self.db.execute(
                f"SELECT MIN(CAST((t - ?) / ? AS INTEGER), ?) AS b, COUNT(*) AS n, {sel} FROM samples "
                f"WHERE t > ? AND t <= ? GROUP BY b ORDER BY b", (start + 1e-6, bucket, int(span / bucket) - 1, start, end))
            names = [x[0] for x in cur.description]
            rows = cur.fetchall()
            ev = self.db.execute("SELECT t, event, receipt FROM events WHERE t > ? AND t <= ? ORDER BY t",
                                 (start, end)).fetchall()
            first = self.db.execute("SELECT MIN(t) FROM samples").fetchone()[0]
        pts = []
        for r in rows:
            d = dict(zip(names, r))
            d["t"] = round(start + (d.pop("b") + 0.5) * bucket, 2)   # middle of the bucket
            pts.append({k: (round(v, 2) if isinstance(v, float) else v) for k, v in d.items()})
        return {"window_s": span, "bucket_s": bucket, "start": start, "end": end, "points": pts,
                "seconds_recorded": sum(p["n"] for p in pts), "oldest_sample": first,
                "events": [{"t": t, "event": e, "receipt": r} for t, e, r in ev][-200:],
                "note": "per bucket: avg (and max/min where shown) of 1-s measurements; empty buckets = not measured"}


def _num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) != float("inf") else None
