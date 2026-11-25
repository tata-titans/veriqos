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

Only packet timing and sizes are used. No real user data is read.
"""
import argparse, csv, os, socket, struct, sys, threading, time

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
    a = p.parse_args()
    {"echo": run_echo, "call": run_call, "vserver": run_vserver, "video": run_video,
     "counter": run_counter, "chunks": run_chunks, "tv": run_tv}[a.cmd](a)


if __name__ == "__main__":
    main()
