#!/usr/bin/env python3
"""Client probe for the "Prioritise my call" A/B test (docs/INTENT_AB_TEST.md). Runs on a TEST device.

Start it BEFORE the test and leave it running until the orchestrator (tools/intent_ab.py) says it is done.
It writes one CSV with raw, timestamped samples. Nothing is summarised here: tools/intent_ab_report.py does that.

What it measures (all small, about 25 packets/s in total, well under 0.1 Mbit/s):
  udp   UDP round trip to public DNS servers (default 1.1.1.1 and 8.8.8.8, 10 queries/s each).
        UDP on purpose: the priority intent moves the device's UDP traffic (calls, games) into the
        priority lane, so a UDP probe is treated exactly like the call. A DNS query is a ~40-byte
        UDP packet; only its 2-byte id is read back.
  icmp  ping to 1.1.1.1 (5/s): same device, same internet target, but NOT in the priority lane
        (the intent matches UDP only). Control: shows what the lane changed and what it did not.
  hop   ping to the gateway (2/s): the Wi-Fi hop only. Separates Wi-Fi airtime trouble from the internet side.
  clock the offset between this device's clock and the gateway's (GET /health every 15 s), so the report
        can put every sample on the gateway's timeline (phases are timed by the gateway).
  dl    optional (--download URL): keeps a download running and logs its speed once a second.
        Use this on the bulk-download device so the load is the same in every run.

  python3 tools/ab_probe.py --role call                       # on the call laptop
  python3 tools/ab_probe.py --role bulk --download https://proof.ovh.net/files/10Gb.dat --streams 4
  python3 tools/ab_probe.py --role call --duration 20         # 20 s self-check, then exit

Standard library only; Python 3.8+. Linux, macOS; on Windows the ping parts are skipped (udp/clock/dl work).
"""
import argparse, csv, json, os, platform, queue, random, re, shutil, socket, struct, subprocess, sys, threading, time
import urllib.request

VERSION = "ab_probe/1"
TIME_RE = re.compile(r"time[=<]\s*([0-9.]+)\s*ms", re.I)
SEQ_RE = re.compile(r"icmp_seq=(\d+)")


# ---------------------------------------------------------------- DNS packets (pure helpers, tested)
def dns_query(qid, name):
    """A minimal standard query (A record, recursion desired)."""
    hdr = struct.pack("!HHHHHH", qid & 0xFFFF, 0x0100, 1, 0, 0, 0)
    labels = b"".join(bytes([len(p)]) + p.encode("ascii") for p in name.strip(".").split(".") if p)
    return hdr + labels + b"\x00" + struct.pack("!HH", 1, 1)


def dns_id(pkt):
    return struct.unpack("!H", pkt[:2])[0] if len(pkt) >= 12 else None


# ---------------------------------------------------------------- output
class Writer(threading.Thread):
    """One CSV, one writer thread. Rows: t (this device's clock, s), kind, target, value, lost, extra."""
    COLS = ["t", "kind", "target", "value", "lost", "extra"]

    def __init__(self, path, meta):
        super().__init__(daemon=True)
        self.q = queue.Queue()
        self.f = open(path, "w", newline="")
        self.f.write("# " + json.dumps(meta) + "\n")
        self.w = csv.writer(self.f)
        self.w.writerow(self.COLS)
        self.counts = {}
        self.done = threading.Event()

    def emit(self, t, kind, target, value, lost=0, extra=""):
        self.q.put((round(t, 3), kind, target, value, lost, extra))

    def run(self):
        last_flush = time.monotonic()
        while not (self.done.is_set() and self.q.empty()):
            try:
                row = self.q.get(timeout=0.2)
            except queue.Empty:
                row = None
            if row:
                self.w.writerow(row)
                k = row[1] + ("_lost" if row[4] else "")
                self.counts[k] = self.counts.get(k, 0) + 1
            if time.monotonic() - last_flush >= 1.0:
                self.f.flush()
                last_flush = time.monotonic()
        self.f.flush()
        self.f.close()


# ---------------------------------------------------------------- UDP (DNS) round trips
class UdpProbe:
    def __init__(self, host, port, qname, hz, timeout, out, stop, kind="udp"):
        self.host, self.port, self.qname, self.hz, self.timeout = host, port, qname, hz, timeout
        self.out, self.stop, self.kind = out, stop, kind
        self.pending, self.lock = {}, threading.Lock()
        fam = socket.AF_INET6 if ":" in host else socket.AF_INET
        self.sock = socket.socket(fam, socket.SOCK_DGRAM)
        self.sock.connect((host, port))
        self.sock.settimeout(0.05)
        self.label = host if port == 53 else f"{host}:{port}"

    def start(self):
        for fn in (self._rx, self._tx):
            threading.Thread(target=fn, daemon=True).start()

    def _rx(self):
        while not self.stop.is_set():
            try:
                data = self.sock.recv(1500)
            except socket.timeout:
                continue
            except OSError:              # e.g. ICMP port unreachable on a connected UDP socket
                time.sleep(0.01)
                continue
            now = time.monotonic()
            qid = dns_id(data)
            with self.lock:
                p = self.pending.pop(qid, None)
            if p:
                self.out.emit(p[0], self.kind, self.label, round((now - p[1]) * 1000, 2))

    def _tx(self):
        seq, nxt = random.randrange(0x10000), time.monotonic()
        gap = 1.0 / self.hz
        while not self.stop.is_set():
            now = time.monotonic()
            if now < nxt:
                time.sleep(min(nxt - now, 0.05))
                continue
            qid = seq & 0xFFFF
            seq += 1
            with self.lock:
                self.pending[qid] = (time.time(), time.monotonic())
            try:
                self.sock.send(dns_query(qid, self.qname))
            except OSError:
                pass                     # counted as lost by the expiry below
            nxt += gap
            if nxt < now - 1.0:          # the machine stalled: do not burst to catch up
                nxt = now + gap
            with self.lock:
                old = [q for q, (_, tm) in self.pending.items() if now - tm > self.timeout]
                expired = [self.pending.pop(q) for q in old]
            for tw, _ in expired:
                self.out.emit(tw, self.kind, self.label, "", 1)


# ---------------------------------------------------------------- ping (ICMP) streams
def ping_cmd(host, interval):
    if platform.system() == "Darwin":
        return ["ping", "-n", "-i", str(interval), host]
    cmd = ["ping", "-n", "-i", str(interval), "-W", "2", host]
    return (["stdbuf", "-oL"] + cmd) if shutil.which("stdbuf") else cmd


class SeqTracker:
    """Turns ping's reply lines into one row per SENT packet: replies with their RTT, gaps as lost.
    Send time of sequence s = t_start + (s - first) * interval (ping's own schedule), so output buffering
    of the ping process does not shift timestamps."""

    def __init__(self, t_start, interval, first):
        self.t0, self.iv, self.first, self.last = t_start, interval, first, first - 1

    def t_of(self, seq):
        return self.t0 + (seq - self.first) * self.iv

    def feed(self, line):
        """-> list of (t, rtt_ms or None)."""
        m, s = TIME_RE.search(line), SEQ_RE.search(line)
        if not m or not s:
            return []
        seq = int(s[1])
        if seq <= self.last:             # duplicate or late reply after a gap: already counted as lost
            return []
        rows = [(self.t_of(x), None) for x in range(self.last + 1, seq)]
        rows.append((self.t_of(seq), float(m[1])))
        self.last = seq
        return rows


class PingProbe(threading.Thread):
    def __init__(self, host, interval, kind, out, stop):
        super().__init__(daemon=True)
        self.host, self.interval, self.kind, self.out, self.stop = host, interval, kind, out, stop
        self.proc, self.note = None, ""

    def _launch(self, interval):
        t0 = time.time()
        p = subprocess.Popen(ping_cmd(self.host, interval), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, bufsize=1)
        return p, t0

    def run(self):
        first = 0 if platform.system() == "Darwin" else 1
        p, t0 = self._launch(self.interval)
        time.sleep(1.5)
        if p.poll() is not None and self.interval < 1:      # sub-second ping refused without root: use 1/s
            self.note = f"{self.kind}: interval {self.interval}s refused ({p.stderr.read().strip()[:120]}); using 1 s"
            print(self.note, file=sys.stderr)
            self.interval = 1.0
            p, t0 = self._launch(1.0)
        self.proc = p
        tr = SeqTracker(t0, self.interval, first)
        for line in p.stdout:
            for t, rtt in tr.feed(line):
                self.out.emit(t, self.kind, self.host, "" if rtt is None else rtt, 1 if rtt is None else 0)
            if self.stop.is_set():
                break

    def kill(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


# ---------------------------------------------------------------- clock offset to the gateway
def http_get_json(url, timeout=3):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # the gateway is local: no proxy
    with opener.open(url, timeout=timeout) as r:
        return json.load(r)


def clock_loop(api, out, stop, every=15.0):
    warned = False
    while not stop.is_set():
        t1 = time.time()
        try:
            gw = float(http_get_json(api.rstrip("/") + "/health")["t"])
            t2 = time.time()
            # offset = gateway clock - this clock, at the request's midpoint (NTP-style; error <= rtt/2)
            out.emit(t1, "clock", api, round((gw - (t1 + t2) / 2) * 1000, 1), 0, round((t2 - t1) * 1000, 1))
            warned = False
        except Exception as e:
            if not warned:
                print(f"clock: gateway API not reachable ({e}); retrying", file=sys.stderr)
                warned = True
        stop.wait(every)


# ---------------------------------------------------------------- optional steady download
def download_loop(url, streams, out, stop):
    lock, box = threading.Lock(), {"bytes": 0, "errors": 0}

    def worker():
        while not stop.is_set():
            try:
                with urllib.request.urlopen(url, timeout=15) as r:
                    while not stop.is_set():
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        with lock:
                            box["bytes"] += len(chunk)
            except Exception:
                with lock:
                    box["errors"] += 1
                stop.wait(2)

    for _ in range(streams):
        threading.Thread(target=worker, daemon=True).start()
    t_prev = time.time()
    while not stop.wait(1.0):
        now = time.time()
        with lock:
            b, err = box["bytes"], box["errors"]
            box["bytes"] = 0
        out.emit(now, "dl", url[:80], round(b * 8 / 1e6 / (now - t_prev), 3), 0, err)
        t_prev = now


# ---------------------------------------------------------------- main
def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--role", required=True, help="call, game, stream or bulk (any short name)")
    p.add_argument("--gateway", default="10.42.0.1")
    p.add_argument("--api", help="gateway dashboard API (default http://<gateway>:8080)")
    p.add_argument("--udp", default="1.1.1.1=one.one.one.one,8.8.8.8=dns.google",
                   help="UDP DNS targets: ip=name,... (name = a hot record the server answers from cache)")
    p.add_argument("--udp-hz", type=float, default=10.0, help="queries per second per target (default 10)")
    p.add_argument("--udp-timeout", type=float, default=2.0, help="no reply within this many s = lost (default 2)")
    p.add_argument("--icmp", default="1.1.1.1", help="ping target for the control stream ('' = off)")
    p.add_argument("--icmp-interval", type=float, default=0.2)
    p.add_argument("--hop-interval", type=float, default=0.5, help="ping interval to the gateway (0 = off)")
    p.add_argument("--download", help="URL to keep downloading (bulk device)")
    p.add_argument("--streams", type=int, default=4, help="parallel downloads with --download (default 4)")
    p.add_argument("--duration", type=float, help="stop after this many s (default: until Ctrl+C)")
    p.add_argument("--out-dir", default=os.path.expanduser("~/veriqos-ab"))
    a = p.parse_args()
    api = a.api or f"http://{a.gateway}:8080"
    role = re.sub(r"[^A-Za-z0-9_]+", "_", a.role)[:20]
    os.makedirs(a.out_dir, exist_ok=True)
    path = os.path.join(a.out_dir, f"probe-{role}-{time.strftime('%Y%m%d-%H%M%S')}.csv")
    udp = [x.split("=", 1) for x in a.udp.split(",") if x.strip()]
    meta = {"tool": VERSION, "role": role, "host": socket.gethostname(), "platform": platform.platform(),
            "python": platform.python_version(), "started": round(time.time(), 3), "api": api,
            "udp": [{"target": h, "qname": n, "hz": a.udp_hz, "timeout_s": a.udp_timeout} for h, n in udp],
            "icmp": {"target": a.icmp, "interval_s": a.icmp_interval} if a.icmp else None,
            "hop": {"target": a.gateway, "interval_s": a.hop_interval} if a.hop_interval else None,
            "download": {"url": a.download, "streams": a.streams} if a.download else None}
    out = Writer(path, meta)
    out.start()
    stop = threading.Event()
    for host, name in udp:
        UdpProbe(host.strip(), 53, name.strip(), a.udp_hz, a.udp_timeout, out, stop).start()
    pings = []
    if platform.system() == "Windows" or not shutil.which("ping"):
        print("ping not usable here: icmp and hop streams skipped (udp, clock and dl still run)", file=sys.stderr)
    else:
        if a.icmp:
            pings.append(PingProbe(a.icmp, a.icmp_interval, "icmp", out, stop))
        if a.hop_interval:
            pings.append(PingProbe(a.gateway, a.hop_interval, "hop", out, stop))
    for pp in pings:
        pp.start()
    threading.Thread(target=clock_loop, args=(api, out, stop), daemon=True).start()
    if a.download:
        threading.Thread(target=download_loop, args=(a.download, a.streams, out, stop), daemon=True).start()
    print(f"{VERSION} role={role} -> {path}\nLeave this running until the test ends (Ctrl+C to stop).", flush=True)
    t_end = time.time() + a.duration if a.duration else None
    try:
        while not stop.is_set():
            time.sleep(10 if not t_end else max(0.1, min(10, t_end - time.time())))
            c = dict(out.counts)
            ok = c.get("udp", 0)
            lost = c.get("udp_lost", 0)
            print(f"{time.strftime('%H:%M:%S')} udp {ok} ok / {lost} lost  icmp {c.get('icmp', 0)}  "
                  f"hop {c.get('hop', 0)}  clock {c.get('clock', 0)}" + (f"  dl {c.get('dl', 0)} s" if a.download else ""),
                  flush=True)
            if t_end and time.time() >= t_end:
                break
    except KeyboardInterrupt:
        pass
    stop.set()
    for pp in pings:
        pp.kill()
    time.sleep(0.5)
    out.done.set()
    out.join(timeout=5)
    c = out.counts
    print(f"saved {path}: udp {c.get('udp', 0)} replies, {c.get('udp_lost', 0)} lost; "
          f"clock readings {c.get('clock', 0)}")
    if not c.get("clock"):
        print("WARNING: no clock reading from the gateway API: the report cannot align this file. "
              "Check --gateway / --api.", file=sys.stderr)


if __name__ == "__main__":
    main()
