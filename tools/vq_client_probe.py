#!/usr/bin/env python3
"""VeriQoS opt-in client probe. Run it on a TEST client (laptop) connected to the VeriQoS hotspot.

It measures two paths separately, with the operating system's own `ping` (no root needed):
  client -> gateway    (the Wi-Fi hop to the VeriQoS laptop, default 10.42.0.1)
  client -> internet   (default 1.1.1.1, through the gateway)
One ping per second per target, 10 per report: about 100 bytes/s in total, so it does not load the test.
Every 10 s it posts the RAW round trips to the gateway (POST /client-probe). The gateway computes median,
p95, jitter and loss and shows them in that device's detail view. Stop with Ctrl+C.

  python3 tools/vq_client_probe.py                         # gateway 10.42.0.1, internet 1.1.1.1
  python3 tools/vq_client_probe.py --gateway 10.42.0.1 --internet 9.9.9.9 --api http://10.42.0.1:8080
  python3 tools/vq_client_probe.py --once                  # one report, then exit (check it works)

Works on Linux, macOS and Windows (standard library only). Only round-trip times are sent.
"""
import argparse, json, platform, re, subprocess, sys, threading, time, urllib.request

TIME_RE = re.compile(r"time[=<]\s*([0-9.]+)\s*ms", re.I)
SEQ_RE = re.compile(r"icmp_seq=(\d+)")


def ping_cmd(host, count, interval):
    system = platform.system()
    if system == "Windows":
        return ["ping", "-n", str(count), "-w", "1000", host]
    if system == "Darwin":
        return ["ping", "-c", str(count), "-i", str(interval), "-W", "1000", host]
    return ["ping", "-n", "-c", str(count), "-i", str(interval), "-W", "1", host]


def parse_ping(text, count, first_seq=None):
    """-> list of `count` RTTs in ms, None where no reply came back. Linux numbers pings from 1, macOS from 0."""
    out, by_seq = [], {}
    for line in text.splitlines():
        m = TIME_RE.search(line)
        if not m:
            continue
        s = SEQ_RE.search(line)
        if s:
            by_seq[int(s[1])] = float(m[1])
        else:                                   # Windows: no sequence numbers, replies arrive in order
            out.append(float(m[1]))
    if by_seq:
        first = first_seq if first_seq is not None else (1 if platform.system() == "Linux" else 0)
        out = [by_seq.get(first + i) for i in range(count)]
    return (out + [None] * count)[:count]


def measure(host, count, interval):
    try:
        r = subprocess.run(ping_cmd(host, count, interval), capture_output=True, text=True,
                           timeout=count * max(interval, 1) + 5)
        return parse_ping(r.stdout, count)
    except (OSError, subprocess.TimeoutExpired):
        return [None] * count


def post(api, body):
    req = urllib.request.Request(api.rstrip("/") + "/client-probe", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # the gateway is local: never via a proxy
    with opener.open(req, timeout=5) as r:
        return json.load(r)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--gateway", default="10.42.0.1")
    p.add_argument("--internet", default="1.1.1.1")
    p.add_argument("--api", help="dashboard address (default http://<gateway>:8080)")
    p.add_argument("--count", type=int, default=10, help="pings per report (default 10)")
    p.add_argument("--interval", type=float, default=1.0, help="seconds between pings (default 1)")
    p.add_argument("--once", action="store_true")
    a = p.parse_args()
    api = a.api or f"http://{a.gateway}:8080"
    print(f"probing gateway {a.gateway} and internet {a.internet}, reporting to {api} (Ctrl+C to stop)")
    while True:
        res = {}
        threads = [threading.Thread(target=lambda k=k, h=h: res.__setitem__(k, measure(h, a.count, a.interval)))
                   for k, h in (("gateway", a.gateway), ("internet", a.internet))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for kind, host in (("gateway", a.gateway), ("internet", a.internet)):
            body = {"target_kind": kind, "target": host, "samples_ms": res[kind], "interval_s": a.interval,
                    "tool": "vq_client_probe/1"}
            try:
                r = post(api, body)
                print(f"{time.strftime('%H:%M:%S')} {kind:8s} {host:15s} median {r.get('median_ms')} ms  "
                      f"p95 {r.get('p95_ms')} ms  loss {r.get('loss_pct')}%  (device {r.get('device') or '?'})")
            except Exception as e:
                print(f"{time.strftime('%H:%M:%S')} {kind}: report not accepted: {e}", file=sys.stderr)
        if a.once:
            return


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
