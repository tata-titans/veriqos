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
    # dashboard v2: CAKE totals per direction (per-class detail is kept 10 min in memory), capacity, fairness
    "qbk_down": lambda p: _q(p, "down", "backlog"), "qbk_up": lambda p: _q(p, "up", "backlog"),
    "qdelay_down_ms": lambda p: _q(p, "down", "delay"), "qdelay_up_ms": lambda p: _q(p, "up", "delay"),
    "qdrops_down": lambda p: _q(p, "down", "drops"), "qdrops_up": lambda p: _q(p, "up", "drops"),
    "qecn_down": lambda p: _q(p, "down", "ecn"), "qecn_up": lambda p: _q(p, "up", "ecn"),
    "cap_down_mbit": lambda p: (p.get("capacity_mbit") or {}).get("down"),
    "line_down_mbit": lambda p: p.get("line_down_mbit"),
    "fairness": lambda p: p.get("fairness"), "slowest_bulk_mbit": lambda p: p.get("slowest_bulk_mbit"),
    "bulk_devices": lambda p: p.get("bulk_devices"),
}
# how each column is summarised inside a time bucket (worst case matters for lag, so max is kept too)
AGG = {"rtt_ms": ("avg", "max"), "jitter_ms": ("avg",), "loss_pct": ("avg", "max"), "down_mbit": ("avg",),
       "up_mbit": ("avg",), "limit_down_mbit": ("avg", "min"), "limit_up_mbit": ("avg",),
       "queue_down_ms": ("avg", "max"), "queue_up_ms": ("avg", "max"), "added_down_ms": ("avg", "max"),
       "added_up_ms": ("avg", "max"), "drop_down_pct": ("avg",), "mos": ("avg", "min"),
       "gw_rtt_ms": ("avg", "max"), "speedtest_down_mbit": ("max",),
       "qbk_down": ("avg", "max"), "qbk_up": ("avg", "max"), "qdelay_down_ms": ("avg", "max"),
       "qdelay_up_ms": ("avg", "max"), "qdrops_down": ("sum",), "qdrops_up": ("sum",), "qecn_down": ("sum",),
       "qecn_up": ("sum",), "cap_down_mbit": ("avg",), "line_down_mbit": ("avg",), "fairness": ("avg", "min"),
       "slowest_bulk_mbit": ("min",), "bulk_devices": ("max",)}
# what each column is, for exports: (unit, source, kind)
UNITS = {
    "rtt_ms": ("ms", "gateway probe round trip (reflectors or lab echo server), median per second", "measured"),
    "jitter_ms": ("ms", "gateway probe, mean change between consecutive round trips", "measured"),
    "loss_pct": ("%", "gateway probe packets not answered within 2 s", "measured"),
    "down_mbit": ("Mbit/s", "tx_bytes of the download interface (after the CAKE download queue)", "measured"),
    "up_mbit": ("Mbit/s", "tx_bytes of the upload interface (after the CAKE upload queue)", "measured"),
    "limit_down_mbit": ("Mbit/s", "controller download limit", "configured"),
    "limit_up_mbit": ("Mbit/s", "controller upload limit", "configured"),
    "queue_down_ms": ("ms", "CAKE backlog bytes / limit (download)", "estimated"),
    "queue_up_ms": ("ms", "CAKE backlog bytes / limit (upload)", "estimated"),
    "added_down_ms": ("ms", "probe one-way delay above its 60 s minimum (download)", "measured"),
    "added_up_ms": ("ms", "probe one-way delay above its 60 s minimum (upload)", "measured"),
    "drop_down_pct": ("%", "CAKE drops / packets (download, all classes)", "measured"),
    "mos": ("1-5", "simplified ITU-T G.107 E-model from rtt, jitter, loss", "estimated"),
    "gw_rtt_ms": ("ms", "monitor mode: Mac to phone/router round trip", "measured"),
    "speedtest_down_mbit": ("Mbit/s", "monitor mode: periodic speed test", "measured"),
    "qbk_down": ("bytes", "CAKE backlog, all classes, download (shared)", "measured"),
    "qbk_up": ("bytes", "CAKE backlog, all classes, upload (shared)", "measured"),
    "qdelay_down_ms": ("ms", "CAKE avg_delay of the busiest class, download (kernel EWMA)", "measured"),
    "qdelay_up_ms": ("ms", "CAKE avg_delay of the busiest class, upload (kernel EWMA)", "measured"),
    "qdrops_down": ("packets/interval", "CAKE drops in the sample interval, download", "measured"),
    "qdrops_up": ("packets/interval", "CAKE drops in the sample interval, upload", "measured"),
    "qecn_down": ("packets/interval", "CAKE ECN marks in the sample interval, download", "measured"),
    "qecn_up": ("packets/interval", "CAKE ECN marks in the sample interval, upload", "measured"),
    "cap_down_mbit": ("Mbit/s", "packet-train capacity estimate (lab only)", "estimated"),
    "line_down_mbit": ("Mbit/s", "line speed set on the line laptop (lab, emulated)", "configured"),
    "fairness": ("0-1", "Jain's index over detector-labelled downloads", "observed"),
    "slowest_bulk_mbit": ("Mbit/s", "slowest detector-labelled download", "observed"),
    "bulk_devices": ("devices", "devices with detector-labelled downloads", "observed"),
}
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
        self.db.execute("CREATE TABLE IF NOT EXISTS device_samples (t REAL, site TEXT, dev TEXT, dt REAL, "
                        "down_bytes REAL, up_bytes REAL, n INTEGER, gaps INTEGER, source TEXT)")
        self.db.execute("CREATE INDEX IF NOT EXISTS device_t ON device_samples(dev, t)")
        self.db.execute("CREATE TABLE IF NOT EXISTS client_probes (t REAL, site TEXT, client TEXT, kind TEXT, "
                        "target TEXT, median_ms REAL, p95_ms REAL, jitter_ms REAL, loss_pct REAL, sent INTEGER, "
                        "received INTEGER, window_s REAL)")
        self.db.execute("CREATE INDEX IF NOT EXISTS probes_t ON client_probes(client, t)")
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
            self.db.execute("DELETE FROM device_samples WHERE t < ?", (now - min(self.keep_s, 2 * 86400),))
            self.db.execute("DELETE FROM client_probes WHERE t < ?", (now - self.keep_s,))
            self.db.commit()

    # ---------------- devices and client probes (dashboard v2) ----------------
    def device_rows(self, t, dt, rows, site=""):
        """rows: [(device id, down bytes, up bytes, samples, gaps, source)] accumulated over dt seconds."""
        try:
            with self.lock:
                self.db.executemany("INSERT INTO device_samples VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                    [(t, site, d, dt, db, ub, n, g, src) for d, db, ub, n, g, src in rows])
                self.pending += 1
                self._maybe_commit(t)
        except sqlite3.Error:
            pass

    def client_probe(self, r, site=""):
        try:
            with self.lock:
                self.db.execute("INSERT INTO client_probes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                (r["t"], site, r["client"], r["target_kind"], r["target"], r["median_ms"],
                                 r["p95_ms"], r["jitter_ms"], r["loss_pct"], r["sent"], r["received"], r["window_s"]))
                self.pending += 1
                self._maybe_commit(r["t"])
        except sqlite3.Error:
            pass

    def device_bytes(self, dev, start, end):
        with self.lock:
            row = self.db.execute("SELECT SUM(down_bytes), SUM(up_bytes), SUM(n), SUM(gaps), MAX(source) FROM "
                                  "device_samples WHERE dev = ? AND t > ? AND t <= ?", (dev, start, end)).fetchone()
            src = row[4]
            tot = self.db.execute("SELECT SUM(down_bytes), SUM(up_bytes) FROM device_samples WHERE t > ? AND t <= ? "
                                  "AND source IS ?", (start, end, src)).fetchone()
        return {"device": {"down": row[0] or 0.0, "up": row[1] or 0.0, "samples": row[2] or 0, "gaps": row[3] or 0,
                           "source": src},
                "all_down": tot[0] or 0.0, "all_up": tot[1] or 0.0, "span_s": end - start,
                "store": "history file, 10 s rows"}

    def device_series(self, dev, window="1h", end=None):
        span = WINDOWS.get(window) or float(window)
        end = self.clock() if end is None else end
        start, bucket = end - span, max(10.0, span / self.max_points)
        with self.lock:
            rows = self.db.execute(
                "SELECT CAST((t - ?) / ? AS INTEGER) AS b, SUM(down_bytes), SUM(up_bytes), SUM(dt), SUM(n), SUM(gaps) "
                "FROM device_samples WHERE dev = ? AND t > ? AND t <= ? GROUP BY b ORDER BY b",
                (start, bucket, dev, start, end)).fetchall()
        pts = []
        for b, db, ub, dt, n, g in rows:
            ok = n and dt
            pts.append({"t": round(start + (b + 0.5) * bucket, 2), "n": n, "gaps": g,
                        "down_mbit": round(db * 8 / 1e6 / dt, 3) if ok else None,
                        "up_mbit": round(ub * 8 / 1e6 / dt, 3) if ok else None})
        return {"window_s": span, "bucket_s": bucket, "start": start, "end": end, "points": pts}

    def probe_series(self, clients, window="1h", end=None):
        span = WINDOWS.get(window) or float(window)
        end = self.clock() if end is None else end
        q = ",".join("?" * len(clients)) or "''"
        with self.lock:
            rows = self.db.execute(f"SELECT t, kind, target, median_ms, p95_ms, jitter_ms, loss_pct, sent, received "
                                   f"FROM client_probes WHERE client IN ({q}) AND t > ? AND t <= ? ORDER BY t",
                                   (*clients, end - span, end)).fetchall()
        keys = ("t", "target_kind", "target", "median_ms", "p95_ms", "jitter_ms", "loss_pct", "sent", "received")
        return {"window_s": span, "start": end - span, "end": end, "reports": [dict(zip(keys, r)) for r in rows][-2000:]}

    def export_rows(self, start, end):
        """Raw 1 s rows (not aggregated) for CSV / JSON export."""
        with self.lock:
            cur = self.db.execute(f"SELECT t, {', '.join(COLS)} FROM samples WHERE t > ? AND t <= ? ORDER BY t",
                                  (start, end))
            rows = cur.fetchall()
            ev = self.db.execute("SELECT t, event, receipt FROM events WHERE t > ? AND t <= ? ORDER BY t",
                                 (start, end)).fetchall()
        return ["t", *COLS], rows, ev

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


def _q(p, direction, key):
    return ((p.get("queue") or {}).get(direction) or {}).get(key)


def _num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) != float("inf") else None
