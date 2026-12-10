#!/usr/bin/env python3
"""VeriQoS Lab measurement tools. Standard library only.

  echo     server side: bounces every "call" packet straight back, and adds
           the time it received it (all namespaces share one clock, so this
           gives exact one-way delays)
  call     client side: sends a small packet every 20 ms, like the voice part
           of a call, and records how long each one takes
  vserver  server side: streams a video-call-like flow to a client on request
  video    client side: asks for a video-call-like stream and records delays
  counter  records how many bytes passed an interface (download speed)
  chunks   server side: hands out video "chunks" over TCP (like a streaming CDN)
  tv       client side: a TV streaming video - fetches one chunk every few
           seconds and records whether each chunk arrived before it was needed
  pingcall live mode: call-like lag probe to a real internet server (ICMP echo every 20 ms)
  web      live mode: real internet download (or --upload) over N parallel HTTPS connections

Only packet timing and sizes are used. No real user data is read.
"""
import argparse, csv, json, os, socket, struct, sys, threading, time

HDR = struct.Struct("!Qdd")          # seq, t_send, t_server
VHDR = struct.Struct("!QQd")         # seq, frame, t_send
THDR = struct.Struct("!4sIII")       # b"TRN1", train id, index, packets in train


# Kernel receive timestamps: the time the packet really arrived, not the time a
# busy (virtual) machine got round to reading it. Falls back to the normal clock.
SO_TS = getattr(socket, "SO_TIMESTAMPNS", 35)


def enable_kernel_ts(s):
    try:
        s.setsockopt(socket.SOL_SOCKET, SO_TS, 1)
    except OSError:
        pass


def recv_ts(s, n):
    data, anc, _, addr = s.recvmsg(n, 64)
    t = None
    for lvl, typ, cd in anc:
        if lvl == socket.SOL_SOCKET and typ == SO_TS and len(cd) >= 16:
            sec, nsec = struct.unpack("qq", cd[:16])
            t = sec + nsec / 1e9
    return data, addr, (t if t else time.time())


def _dual_stack_socket(port):
    """Listen on IPv4 and IPv6 at once (falls back to IPv4 if IPv6 is missing)."""
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("::", port))
    except OSError:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", port))
    return s


def run_echo(a):
    s = _dual_stack_socket(a.port)
    enable_kernel_ts(s)
    while True:
        data, addr, t_srv = recv_ts(s, 4096)
        if data[:6] == b"TRAIN ":
            # Line-speed check: send a short burst of packets back-to-back. The ISP line
            # spaces them out at its real speed; the router times the gaps.
            try:
                _, n, size, tid = data.decode().split()[:4]
                n, size, tid = min(int(n), 64), min(max(int(size), THDR.size), 1472), int(tid)
            except ValueError:
                continue
            pad = b"\0" * (size - THDR.size)
            for i in range(n):
                s.sendto(THDR.pack(b"TRN1", tid, i, n) + pad, addr)
            continue
        if len(data) < HDR.size:
            continue
        seq, t_send, _ = HDR.unpack_from(data)
        s.sendto(HDR.pack(seq, t_send, t_srv) + data[HDR.size:], addr)


def _client_socket(dst, src):
    fam = socket.AF_INET6 if ":" in dst else socket.AF_INET
    s = socket.socket(fam, socket.SOCK_DGRAM)
    if src:
        s.bind((src, 0))
    return s


def run_call(a):
    s = _client_socket(a.dst, a.src)
    s.settimeout(0.2)
    enable_kernel_ts(s)
    sent, got = {}, {}
    pad = b"\0" * max(0, a.size - HDR.size)
    stop = time.time() + a.duration

    def receiver():
        while time.time() < stop + 1.0:
            try:
                data, _, t = recv_ts(s, 4096)
            except socket.timeout:
                continue
            seq, t_send, t_srv = HDR.unpack_from(data)
            got[seq] = (t_srv, t)

    th = threading.Thread(target=receiver, daemon=True)
    th.start()
    if getattr(a, "live", None):            # the Evaluator page's live chart: one flushed summary line per second
        threading.Thread(target=live_summary, args=(a.live, sent, got, time.time(), stop), daemon=True).start()
    seq, nxt = 0, time.time()
    while nxt < stop:
        now = time.time()
        if now < nxt:
            time.sleep(nxt - now)
        t_send = time.time()
        try:
            s.sendto(HDR.pack(seq, t_send, 0.0) + pad, (a.dst, a.port))
        except OSError:
            pass
        sent[seq] = t_send
        seq += 1
        nxt += a.interval
    th.join()
    with open(a.out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["seq", "t_send", "t_server", "t_recv"])
        for q, ts in sent.items():
            r = got.get(q)
            w.writerow([q, f"{ts:.6f}", f"{r[0]:.6f}" if r else "", f"{r[1]:.6f}" if r else ""])
    lost = len(sent) - len(got)
    print(f"call probe: sent {len(sent)}, lost {lost}", file=sys.stderr)


def run_vserver(a):
    s = _dual_stack_socket(a.port)
    while True:
        data, addr = s.recvfrom(4096)
        try:
            _, dur, kbit, fps, size = data.decode().split()
            dur, kbit, fps, size = float(dur), float(kbit), float(fps), int(size)
        except ValueError:
            continue
        threading.Thread(target=_stream, args=(s, addr, dur, kbit, fps, size), daemon=True).start()


def _stream(s, addr, dur, kbit, fps, size):
    per_frame = max(1, round(kbit * 1000 / 8 / fps / size))
    pad = b"\0" * (size - VHDR.size)
    seq, frame, nxt, stop = 0, 0, time.time(), time.time() + dur
    while nxt < stop:
        now = time.time()
        if now < nxt:
            time.sleep(nxt - now)
        t = time.time()
        for _ in range(per_frame):
            try:
                s.sendto(VHDR.pack(seq, frame, t) + pad, addr)
            except OSError:
                pass
            seq += 1
        frame += 1
        nxt += 1.0 / fps


def run_video(a):
    s = _client_socket(a.dst, a.src)
    s.settimeout(0.2)
    enable_kernel_ts(s)
    s.sendto(f"START {a.duration} {a.kbit} {a.fps} {a.size}".encode(), (a.dst, a.port))
    rows, stop = [], time.time() + a.duration + 1.5
    while time.time() < stop:
        try:
            data, _, t_recv = recv_ts(s, 4096)
        except socket.timeout:
            continue
        seq, frame, t_send = VHDR.unpack_from(data)
        rows.append((seq, frame, t_send, t_recv))
    per_frame = max(1, round(a.kbit * 1000 / 8 / a.fps / a.size))
    expected = int(a.duration * a.fps) * per_frame
    with open(a.out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["seq", "frame", "t_send", "t_recv", "expected_packets"])
        for r in rows:
            w.writerow([r[0], r[1], f"{r[2]:.6f}", f"{r[3]:.6f}", expected])
    print(f"video probe: got {len(rows)} of ~{expected} packets", file=sys.stderr)


def live_summary(path, sent, got, t_start, stop, wait_s=1.0):
    """Every second, for the packets SENT in the second before last (replies had wait_s to arrive): how many were
    sent and answered, and the round trip's median / p95 / max (ms). Read by the Evaluator page while the test runs;
    the full per-packet file (--out) is still written at the end and is what every reported number comes from."""
    with open(path, "w") as f:
        f.write(f"# t0={t_start:.6f}\n" "t,sent,recv,med_ms,p95_ms,max_ms\n")
        f.flush()
        b0, seq = t_start, 0
        while True:
            if time.time() < b0 + 1.0 + wait_s:
                if b0 >= stop:
                    return
                time.sleep(0.2)
                continue
            rtts, n = [], 0
            while seq in sent and sent[seq] < b0 + 1.0:
                n += 1
                r = got.get(seq)
                if r:
                    rtts.append((r[1] - sent[seq]) * 1000)
                seq += 1
            rtts.sort()
            if n:
                q = lambda p: rtts[min(len(rtts) - 1, int(p * (len(rtts) - 1) + 0.5))]
                f.write(f"{b0 - t_start + 0.5:.1f},{n},{len(rtts)},"
                        + (f"{q(0.5):.2f},{q(0.95):.2f},{rtts[-1]:.2f}" if rtts else ",,") + "\n")
                f.flush()
            b0 += 1.0


def run_counter(a):
    base = f"/sys/class/net/{a.dev}/statistics/"
    stop = time.time() + a.duration
    with open(a.out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["t", "rx_bytes", "tx_bytes"])
        nxt = time.time()
        while nxt < stop:
            now = time.time()
            if now < nxt:
                time.sleep(nxt - now)
            with open(base + "rx_bytes") as r, open(base + "tx_bytes") as t:
                w.writerow([f"{time.time():.6f}", r.read().strip(), t.read().strip()])
            f.flush()                        # read live by the Evaluator page
            nxt += a.interval


def run_chunks(a):
    """TCP server: a client sends 'GET <bytes>\n' and gets that many bytes back (repeatable)."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", a.port))
    srv.listen(64)
    blob = b"\0" * 65536

    def serve(c):
        f = c.makefile("rb")
        try:
            while True:
                line = f.readline()
                if not line:
                    break
                try:
                    n = min(int(line.split()[1]), 50_000_000)
                except (IndexError, ValueError):
                    break
                while n > 0:
                    k = c.send(blob[:min(n, len(blob))])
                    n -= k
        except OSError:
            pass
        finally:
            c.close()

    while True:
        c, _ = srv.accept()
        threading.Thread(target=serve, args=(c,), daemon=True).start()


def run_tv(a):
    """A TV streaming video. Every chunk holds chunk_s seconds of video at kbit, and is
    requested on a fixed clock (one every chunk_s seconds). A chunk is LATE if it has not
    fully arrived by the time the next one is due - with a small buffer the picture would
    freeze. One TCP connection is reused, like a real player."""
    size = int(a.kbit * 1000 / 8 * a.chunk_s)
    start, stop = time.time(), time.time() + a.duration
    rows, k, s = [], 0, None
    while True:
        t_sched = start + k * a.chunk_s
        if t_sched >= stop:
            break
        now = time.time()
        if now < t_sched:
            time.sleep(t_sched - now)
        t_req, got = time.time(), 0
        deadline = start + (k + 1) * a.chunk_s
        hard_end = max(stop, deadline) + 1.0      # keep fetching a late chunk, but not past the test
        try:
            if s is None:
                s = socket.create_connection((a.dst, a.port), timeout=5, source_address=(a.src, 0))
            s.sendall(f"GET {size}\n".encode())
            while got < size:
                left = hard_end - time.time()
                if left <= 0:
                    break
                s.settimeout(min(1.0, left))
                try:
                    b = s.recv(min(262144, size - got))
                except socket.timeout:
                    continue
                if not b:
                    raise OSError("closed")
                got += len(b)
        except OSError:
            if s:
                s.close()
            s = None
        t_done = time.time() if got >= size else None
        rows.append((k, t_sched, t_req, t_done, deadline, got, size))
        if got < size and s:                      # unfinished chunk: drop the connection
            s.close(); s = None
        k += 1
    with open(a.out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["chunk", "t_sched", "t_req", "t_done", "deadline", "bytes", "chunk_bytes", "late"])
        for k, ts, tr, td, dl, got, sz in rows:
            late = int(td is None or td > dl)
            w.writerow([k, f"{ts:.6f}", f"{tr:.6f}", f"{td:.6f}" if td else "", f"{dl:.6f}", got, sz, late])
    print(f"tv: {len(rows)} chunks, {sum(1 for r in rows if r[3] is None or r[3] > r[4])} late", file=sys.stderr)


# ------------------------------------------------------------------ live mode (real internet)
def _icmp_csum(b):
    if len(b) % 2:
        b += b"\0"
    v = sum(struct.unpack(f"!{len(b) // 2}H", b))
    v = (v >> 16) + (v & 0xFFFF)
    v += v >> 16
    return (~v) & 0xFFFF


def run_pingcall(a):
    """Call-like lag probe for the REAL internet: public servers do not echo our UDP probe, but they
    answer ping. One small ICMP echo every 20 ms (like the voice part of a call), round trip recorded.
    Same CSV as `call` (t_server is empty), so the reports read it unchanged. Needs root (raw socket)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
    if a.src:
        s.bind((a.src, 0))
    s.settimeout(0.2)
    enable_kernel_ts(s)
    ident = (os.getpid() ^ int(time.time() * 1000)) & 0xFFFF
    sent, got = {}, {}
    pad = b"\0" * max(0, a.size - 28 - 8)            # size = whole IP packet, like `call`
    stop = time.time() + a.duration

    def receiver():
        while time.time() < stop + 1.0:
            try:
                data, _, t = recv_ts(s, 2048)
            except (socket.timeout, OSError):
                continue
            icmp = data[(data[0] & 0x0F) * 4:]
            if len(icmp) < 8:
                continue
            typ, _, _, rid, rseq = struct.unpack_from("!BBHHH", icmp)
            if typ == 0 and rid == ident and rseq in sent and rseq not in got:
                got[rseq] = t

    th = threading.Thread(target=receiver, daemon=True)
    th.start()
    seq, nxt, n = 0, time.time(), 0
    order = []
    while nxt < stop:
        now = time.time()
        if now < nxt:
            time.sleep(nxt - now)
        seq = (seq + 1) & 0xFFFF
        if seq in sent:                               # 16-bit wrap (after ~22 min at 50/s): keep the old result
            order.append((seq, sent.pop(seq), got.pop(seq, None)))
        hdr = struct.pack("!BBHHH", 8, 0, 0, ident, seq) + pad
        pkt = struct.pack("!BBHHH", 8, 0, _icmp_csum(hdr), ident, seq) + pad
        t_send = time.time()
        try:
            s.sendto(pkt, (a.dst, 0))
        except OSError:
            pass
        sent[seq] = t_send
        n += 1
        nxt += a.interval
    th.join()
    rows = order + [(q, ts, got.get(q)) for q, ts in sent.items()]
    rows.sort(key=lambda r: r[1])
    with open(a.out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["seq", "t_send", "t_server", "t_recv"])
        for i, (q, ts, tr) in enumerate(rows):
            w.writerow([i, f"{ts:.6f}", "", f"{tr:.6f}" if tr else ""])
    print(f"pingcall to {a.dst}: sent {n}, lost {sum(1 for r in rows if r[2] is None)}", file=sys.stderr)


# Public speed-test files, first one that answers is used; a worker moves to the next on an HTTP 4xx/5xx.
# Checked from the VM on 26 Nov: OVH ~38 Mbit/s; Cloudflare rate-limits (429) after repeated tests and
# refuses >= 100 MB per request (403).
DEFAULT_DOWN_URLS = ["https://proof.ovh.net/files/1Gb.dat",
                     "https://speed.cloudflare.com/__down?bytes=50000000"]
DEFAULT_UP_URL = "https://speed.cloudflare.com/__up"


def run_web(a):
    """Real internet bulk traffic (a big download, or an upload) with N parallel HTTPS connections,
    from one home device (--src). Content is thrown away; only byte counts are kept. Per-second
    bytes go to --out (the reports use the interface counter, this is a cross-check)."""
    import http.client, ssl, urllib.parse
    stop = time.time() + a.duration
    urls = a.url or ([DEFAULT_UP_URL] if a.upload else DEFAULT_DOWN_URLS)
    ctx = ssl.create_default_context()
    lock = threading.Lock()
    per_s, errors = {}, []
    body = b"\0" * (a.upload_mb * 1_000_000) if a.upload else None

    def add(n):
        with lock:
            k = int(time.time())
            per_s[k] = per_s.get(k, 0) + n

    def worker(i):
        k = 0                                         # every worker starts on the first server...
        while time.time() < stop:
            u = urllib.parse.urlsplit(urls[k % len(urls)])
            path = u.path + ("?" + u.query if u.query else "")
            left = stop - time.time()
            try:
                cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
                kw = {"context": ctx} if u.scheme == "https" else {}
                c = cls(u.hostname, u.port, timeout=min(10, max(1, left)), source_address=(a.src, 0) if a.src else None, **kw)
                if a.upload:
                    c.request("POST", path, body=body, headers={"Content-Type": "application/octet-stream"})
                    r = c.getresponse(); r.read()
                    if not 200 <= r.status < 300:      # rejected upload: the bytes did not count
                        raise OSError(f"HTTP {r.status}")
                    add(len(body))
                else:
                    c.request("GET", path, headers={"User-Agent": "veriqos-lab"})
                    r = c.getresponse()
                    if r.status != 200:
                        raise OSError(f"HTTP {r.status}")
                    while time.time() < stop:
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        add(len(chunk))
                c.close()
            except Exception as e:                    # network hiccup: note it, try again...
                with lock:
                    errors.append(f"{time.time():.1f} {u.hostname} {type(e).__name__}: {e}"[:160])
                if "HTTP 4" in str(e) or "HTTP 5" in str(e):
                    k += 1                            # ...on the next server if this one refused (e.g. 429 rate limit)
                time.sleep(0.5)

    ths = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(a.streams)]
    for t in ths:
        t.start()
    while time.time() < stop:
        time.sleep(0.5)
    with open(a.out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["t", "bytes"])
        for k in sorted(per_s):
            w.writerow([k, per_s[k]])
    total = sum(per_s.values())
    ok = total >= a.min_bytes
    with open(a.out + ".summary.json", "w") as f:        # the runner reads this: a run with no traffic is FAILED
        json.dump({"ok": ok, "bytes": total, "min_bytes": a.min_bytes, "errors": len(errors),
                   "first_errors": errors[:5], "urls": urls, "streams": a.streams, "upload": a.upload}, f, indent=1)
    print(f"web {'upload' if a.upload else 'download'}: {total * 8 / 1e6 / a.duration:.1f} Mbit/s average, "
          f"{len(errors)} errors" + (f" (first: {errors[0]})" if errors else "") + ("" if ok else " -> FAILED"),
          file=sys.stderr)
    sys.stderr.flush()
    os._exit(0 if ok else 3)                          # do not wait for half-finished requests


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("echo"); e.add_argument("--port", type=int, default=9000)
    c = sub.add_parser("call")
    c.add_argument("--dst", required=True); c.add_argument("--src")
    c.add_argument("--port", type=int, default=9000)
    c.add_argument("--interval", type=float, default=0.02)
    c.add_argument("--size", type=int, default=172)
    c.add_argument("--duration", type=float, required=True); c.add_argument("--out", required=True)
    c.add_argument("--live", help="also write a per-second summary here while running (Evaluator page)")
    vs = sub.add_parser("vserver"); vs.add_argument("--port", type=int, default=9100)
    v = sub.add_parser("video")
    v.add_argument("--dst", required=True); v.add_argument("--src")
    v.add_argument("--port", type=int, default=9100)
    v.add_argument("--kbit", type=float, default=2500); v.add_argument("--fps", type=float, default=30)
    v.add_argument("--size", type=int, default=1200)
    v.add_argument("--duration", type=float, required=True); v.add_argument("--out", required=True)
    k = sub.add_parser("counter")
    k.add_argument("--dev", required=True); k.add_argument("--interval", type=float, default=0.2)
    k.add_argument("--duration", type=float, required=True); k.add_argument("--out", required=True)
    cs = sub.add_parser("chunks"); cs.add_argument("--port", type=int, default=9200)
    tv = sub.add_parser("tv")
    tv.add_argument("--dst", required=True); tv.add_argument("--src", required=True)
    tv.add_argument("--port", type=int, default=9200)
    tv.add_argument("--kbit", type=float, default=3000); tv.add_argument("--chunk-s", type=float, default=4.0)
    tv.add_argument("--duration", type=float, required=True); tv.add_argument("--out", required=True)
    pc = sub.add_parser("pingcall")
    pc.add_argument("--dst", required=True); pc.add_argument("--src")
    pc.add_argument("--interval", type=float, default=0.02)
    pc.add_argument("--size", type=int, default=172)
    pc.add_argument("--duration", type=float, required=True); pc.add_argument("--out", required=True)
    wb = sub.add_parser("web")
    wb.add_argument("--src"); wb.add_argument("--url", action="append", help="repeat for several servers")
    wb.add_argument("--streams", type=int, default=8)
    wb.add_argument("--upload", action="store_true"); wb.add_argument("--upload-mb", type=int, default=10)
    wb.add_argument("--min-bytes", type=int, default=1_000_000, help="fewer bytes in total = FAILED (exit 3)")
    wb.add_argument("--duration", type=float, required=True); wb.add_argument("--out", required=True)
    a = p.parse_args()
    {"echo": run_echo, "call": run_call, "vserver": run_vserver, "video": run_video,
     "counter": run_counter, "chunks": run_chunks, "tv": run_tv,
     "pingcall": run_pingcall, "web": run_web}[a.cmd](a)


if __name__ == "__main__":
    main()
