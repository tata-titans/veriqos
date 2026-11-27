"""Real-line monitor: live latency, jitter and loss of THIS machine's internet line (e.g. a phone hotspot),
shown on the VeriQoS dashboard page with 10 min / 1 hour / 1 day history.

    python3 veriqos/linemon.py [--port 8081] [--history ~/veriqos-linemon/history.sqlite] [--speedtest-every 900]

Measures (all REAL, nothing emulated, nothing shaped or changed):
  * ping every 0.2 s to 1.1.1.1 and 8.8.8.8 (internet) and to the default gateway (the phone / router)
    -> per second: median round trip, jitter (RFC 3550 style, per target), loss over the last 5 s
  * this machine's own traffic on the default interface (byte counters; shows what the Mac uses, not
    the whole hotspot)
  * optional periodic download speed test (default every 15 min, 10 s, Cloudflare; ~10-60 MB each)
  * events: network changed (different gateway / interface), speed test results
No root needed (macOS and Linux `ping`). Headers/timing only: nothing reads packet contents.
Stop with Ctrl-C; the history file stays and the graphs continue where they left off.
"""
import argparse, json, os, re, statistics, subprocess, sys, threading, time, urllib.parse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from history import History  # noqa: E402
from controller import mos_estimate  # noqa: E402  (same estimate as the router dashboard)

HERE = os.path.dirname(os.path.abspath(__file__))
DASHBOARD = os.path.join(HERE, "dashboard.html")
INTERNET = ["1.1.1.1", "8.8.8.8"]
PING_EVERY_S = 0.2
LOSS_WINDOW_S = 5.0
# a large file, cut off after --speedtest-s seconds; the next one is tried if a server refuses (HTTP error)
SPEEDTEST_URLS = ["https://proof.ovh.net/files/1Gb.dat", "https://speed.cloudflare.com/__down?bytes=90000000"]
RE_REPLY = re.compile(r"icmp_seq=(\d+).*?time=([\d.]+) ?ms")
RE_TIMEOUT = re.compile(r"(?:Request timeout for icmp_seq (\d+)|no answer yet for icmp_seq=(\d+))")


def default_route():
    """(gateway, interface) of the default route, or (None, None)."""
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["route", "-n", "get", "default"], capture_output=True, text=True, timeout=3).stdout
            gw = re.search(r"gateway: (\S+)", out); dev = re.search(r"interface: (\S+)", out)
            return (gw.group(1) if gw else None, dev.group(1) if dev else None)
        out = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True, timeout=3).stdout
        m = re.search(r"via (\S+) dev (\S+)", out)
        return (m.group(1), m.group(2)) if m else (None, None)
    except (OSError, subprocess.TimeoutExpired):
        return None, None


def if_bytes(dev):
    """(rx_bytes, tx_bytes) of an interface, or None."""
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["netstat", "-ib", "-I", dev], capture_output=True, text=True, timeout=3).stdout
            for line in out.splitlines()[1:]:
                f = line.split()
                if f and f[0] == dev and f[2].startswith("<Link"):
                    return int(f[6]), int(f[9])
            return None
        with open(f"/sys/class/net/{dev}/statistics/rx_bytes") as a, open(f"/sys/class/net/{dev}/statistics/tx_bytes") as b:
            return int(a.read()), int(b.read())
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None


class Pinger:
    """One `ping` process per target; replies are timestamped when they arrive."""

    def __init__(self, target):
        self.target, self.p = target, None
        self.lock = threading.Lock()
        self.replies = deque()     # (arrival time, rtt ms)
        self.timeouts = deque()    # arrival time of a "no reply" line
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while True:
            args = ["ping", "-n", "-i", str(PING_EVERY_S), self.target]
            if sys.platform != "darwin":
                args.insert(1, "-O")          # Linux: report missing replies too
            try:
                self.p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
                for line in self.p.stdout:
                    now = time.time()
                    m = RE_REPLY.search(line)
                    with self.lock:
                        if m:
                            self.replies.append((now, float(m.group(2))))
                        elif RE_TIMEOUT.search(line) or "unreachable" in line.lower() or "sendto:" in line:
                            self.timeouts.append(now)
            except OSError:
                pass
            time.sleep(2)                     # ping died (e.g. network change): restart it

    def take(self, since, now):
        """Replies that arrived in (since, now], and the loss % over the last LOSS_WINDOW_S."""
        with self.lock:
            while self.replies and self.replies[0][0] < now - 60:
                self.replies.popleft()
            while self.timeouts and self.timeouts[0] < now - 60:
                self.timeouts.popleft()
            new = [r for t, r in self.replies if since < t <= now]
            ok = sum(1 for t, _ in self.replies if t > now - LOSS_WINDOW_S)
            bad = sum(1 for t in self.timeouts if t > now - LOSS_WINDOW_S)
        loss = round(100 * bad / (ok + bad), 1) if ok + bad >= 5 else None
        return new, loss

    def stop(self):
        if self.p and self.p.poll() is None:
            self.p.terminate()


def jitter(series):
    d = [abs(b - a) for a, b in zip(series, series[1:])]
    return statistics.mean(d) if d else None


class Monitor:
    def __init__(self, a):
        self.a = a
        self.history = History(a.history)
        self.metrics = deque(maxlen=600)
        self.events = deque(maxlen=100)
        self.gw, self.dev = default_route()
        self.pingers = {t: Pinger(t) for t in INTERNET}
        self.gw_pinger = Pinger(self.gw) if self.gw else None
        self.last = {t: deque(maxlen=50) for t in INTERNET}   # recent RTTs per target for jitter
        self.speed = {"last": None, "running": False, "next": time.time() + 60}
        self.event("monitor_start", f"Real-line monitor started · gateway {self.gw or '?'} via {self.dev or '?'}"
                   + (" (looks like an iPhone hotspot)" if (self.gw or "").startswith("172.20.10.") else ""))

    def event(self, kind, text):
        d = {"t": round(time.time(), 3), "event": kind, "receipt": f"{time.strftime('%H:%M:%S')} {text}"}
        self.events.append(d)
        self.history.event(d["t"], kind, d["receipt"], "real-line")

    def check_route(self):
        gw, dev = default_route()
        if (gw, dev) != (self.gw, self.dev) and gw:
            self.event("network_changed", f"NETWORK CHANGED: gateway {self.gw} via {self.dev} -> {gw} via {dev}"
                       + (" (iPhone hotspot)" if gw.startswith("172.20.10.") else ""))
            self.gw, self.dev = gw, dev
            if self.gw_pinger:
                self.gw_pinger.stop()
            self.gw_pinger = Pinger(gw)
            self.prev_bytes = None

    def speedtest(self):
        self.speed["running"] = True
        t0, why = time.time(), []
        try:
            for url in SPEEDTEST_URLS:
                try:
                    r = subprocess.run(["curl", "-s", "-o", "/dev/null", "--max-time", str(self.a.speedtest_s), "-w",
                                        "%{size_download} %{time_total} %{http_code}", url],
                                       capture_output=True, text=True, timeout=self.a.speedtest_s + 10)
                    size, tt, code = r.stdout.split()
                    size, tt = int(float(size)), float(tt)
                except (OSError, ValueError, subprocess.TimeoutExpired) as e:
                    why.append(f"{url.split('/')[2]}: {e}"); continue
                if code.startswith("2") and size > 1_000_000 and tt > 0:
                    mbit = round(size * 8 / tt / 1e6, 1)
                    self.speed["last"] = {"t": t0, "done": time.time(), "mbit": mbit, "mb": round(size / 1e6, 1), "server": url.split("/")[2]}
                    self.event("speed_test", f"Speed test: {mbit} Mbit/s download ({size / 1e6:.0f} MB in {tt:.1f} s, "
                                             f"{url.split('/')[2]})")
                    return
                why.append(f"{url.split('/')[2]}: HTTP {code}, {size} bytes")
            self.event("speed_test_failed", "Speed test FAILED (" + "; ".join(why) + ")")
        finally:
            self.speed["running"] = False
            self.speed["next"] = time.time() + self.a.speedtest_every

    def run(self):
        prev_t, self.prev_bytes, n = time.time(), None, 0
        while True:
            time.sleep(1.0 - (time.time() % 1.0))
            now = time.time()
            n += 1
            if n % 10 == 0:
                self.check_route()
            rtts, losses, jits = [], [], []
            for t, pg in self.pingers.items():
                new, loss = pg.take(prev_t, now)
                self.last[t].extend(new)
                rtts += new
                if loss is not None:
                    losses.append(loss)
                j = jitter(list(self.last[t])[-(len(new) + 1):]) if new else None
                if j is not None:
                    jits.append(j)
            gw_new, _ = self.gw_pinger.take(prev_t, now) if self.gw_pinger else ([], None)
            b = if_bytes(self.dev) if self.dev else None
            mbit = {"down": None, "up": None}
            if b and self.prev_bytes:
                dt = now - prev_t
                mbit = {"down": round((b[0] - self.prev_bytes[0]) * 8 / 1e6 / dt, 2),
                        "up": round((b[1] - self.prev_bytes[1]) * 8 / 1e6 / dt, 2)}
            self.prev_bytes = b
            st = self.speed["last"]
            p = {"t": round(now, 2),
                 "rtt_ms": round(statistics.median(rtts), 1) if rtts else None,
                 "jitter_ms": round(statistics.mean(jits), 2) if jits else None,
                 "probe_loss_pct": max(losses) if losses else None,
                 "gw_rtt_ms": round(statistics.median(gw_new), 1) if gw_new else None,
                 "mbit": mbit, "limit_mbit": {"down": None, "up": None}, "queue_ms": {}, "added_ms": {},
                 "cake_drop_pct": {}, "mos": None,
                 "speedtest_down_mbit": st["mbit"] if st and 0 <= now - st["done"] < 1.0 else None,   # once, when it finished
                 "per_target_ms": {t: (round(statistics.median(list(self.last[t])[-5:]), 1) if self.last[t] else None)
                                   for t in INTERNET}}
            if p["rtt_ms"] is not None and p["jitter_ms"] is not None and p["probe_loss_pct"] is not None:
                p["mos"] = round(mos_estimate(p["rtt_ms"], p["jitter_ms"], p["probe_loss_pct"]), 2)
            self.metrics.append(p)
            self.history.record(p, "real-line")
            prev_t = now
            if self.a.speedtest_every > 0 and not self.speed["running"] and now >= self.speed["next"]:
                threading.Thread(target=self.speedtest, daemon=True).start()

    # ---------------- HTTP (same paths the dashboard page uses) ----------------
    def info(self):
        return {"mode": "monitor", "name": "real-line", "label": "REAL LINE · this Mac's internet",
                "history": True, "targets": INTERNET, "gateway": self.gw, "interface": self.dev,
                "speedtest_every_s": self.a.speedtest_every, "plan_mbit": {"down": None, "up": None}}

    def status(self):
        return {"mode": "monitor", "gateway": self.gw, "interface": self.dev,
                "hotspot": (self.gw or "").startswith("172.20.10."), "speed_test": self.speed["last"],
                "speed_test_running": self.speed["running"],
                "next_speed_test_s": max(0, round(self.speed["next"] - time.time())) if self.a.speedtest_every > 0 else None}


def serve(mon, port, bind):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, obj):
            b = json.dumps(obj).encode()
            self.send_response(code); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b))); self.send_header("Cache-Control", "no-store")
            self.end_headers(); self.wfile.write(b)

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path); q = urllib.parse.parse_qs(u.query)
            if u.path in ("/", "/dashboard"):
                page = open(DASHBOARD, "rb").read()
                self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page))); self.send_header("Cache-Control", "no-store")
                self.end_headers(); return self.wfile.write(page)
            if u.path == "/info":
                return self.reply(200, mon.info())
            if u.path == "/status":
                return self.reply(200, mon.status())
            if u.path == "/metrics":
                try:
                    since = float(q.get("since", ["0"])[0])
                except ValueError:
                    since = 0.0
                return self.reply(200, {"points": [p for p in list(mon.metrics) if p["t"] > since]})
            if u.path == "/receipts":
                return self.reply(200, {"receipts": list(mon.events)})
            if u.path == "/history":
                try:
                    return self.reply(200, mon.history.query(q.get("window", ["10m"])[0]))
                except ValueError:
                    return self.reply(400, {"error": "window must be 10m, 1h, 1d, 7d or seconds"})
            self.reply(404, {"error": "not available in real-line monitor mode"})

        def do_POST(self):
            if self.path == "/speedtest" and not mon.speed["running"]:
                threading.Thread(target=mon.speedtest, daemon=True).start()
                return self.reply(202, {"status": "started"})
            self.reply(409 if self.path == "/speedtest" else 404, {"error": "busy" if self.path == "/speedtest" else "not found"})

    ThreadingHTTPServer((bind, port), H).serve_forever()


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--port", type=int, default=8081)
    p.add_argument("--bind", default="127.0.0.1", help="0.0.0.0 to open it from a phone on the same network")
    p.add_argument("--history", default=os.path.expanduser("~/veriqos-linemon/history.sqlite"))
    p.add_argument("--speedtest-every", type=float, default=900, help="seconds between speed tests; 0 = off")
    p.add_argument("--speedtest-s", type=int, default=10, help="length of one speed test")
    a = p.parse_args()
    mon = Monitor(a)
    threading.Thread(target=serve, args=(mon, a.port, a.bind), daemon=True).start()
    print(f"Real-line monitor: open http://127.0.0.1:{a.port}/  (history: {a.history})", flush=True)
    try:
        mon.run()
    except KeyboardInterrupt:
        mon.history.close()


if __name__ == "__main__":
    main()
