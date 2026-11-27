#!/usr/bin/env python3
"""VeriQoS line laptop: plays the INTERNET LINE (the ISP) for a VeriQoS demo or test.

The line laptop shares its own internet as a Wi-Fi hotspot. The router under test (the VeriQoS VM,
or later the TP-Link Archer) connects to that hotspot. This script caps the hotspot's speed like a
real ISP line with an oversized modem buffer, and changes it on command ("the line got slower").
Everything it does is EMULATED and must be labelled as such. Standard library + tc only.

  sudo python3 line.py --down-dev wlp2s0 --up-dev enp1s0 set 40 8     cap: 40 Mbit/s down, 8 up
  sudo python3 line.py --down-dev wlp2s0 --up-dev enp1s0 set 10 8     "the line got slower"
  sudo python3 line.py --down-dev wlp2s0 --up-dev enp1s0 off          no cap (real internet speed)
  sudo python3 line.py --down-dev wlp2s0 --up-dev enp1s0 show
  sudo python3 line.py --down-dev wlp2s0 --up-dev enp1s0 replay trace.csv   speed follows a recorded trace
  sudo python3 line.py --down-dev wlp2s0 --up-dev enp1s0 serve --bind 10.42.0.1   web API for the dashboard slider
  sudo python3 line.py hotspot --wifi wlp2s0 --ssid VeriQoS-Line --password 'choose-one'

down-dev = the interface that SENDS to the router (on the line laptop: the hotspot Wi-Fi interface).
up-dev   = the interface that sends to the internet (Ethernet / USB phone tethering).
In the VM lab use: --netns vq-wan --down-dev w-in --up-dev w-out (see lab.sh live-up).

Web API (serve):  GET /line -> current setting;  POST /line {"down_mbit": 20, "up_mbit": 5} -> set;
                  POST /line {"off": true} -> remove cap.  Up is unchanged if not given.
"""
import argparse, csv, json, os, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE = os.environ.get("VQ_LINE_STATE", "/run/veriqos-line.json")
MAX_MBIT = 1000.0


class Line:
    def __init__(self, down_dev, up_dev, netns=None, delay_ms=0.0, buffer_pkts=1000):
        self.down_dev, self.up_dev, self.netns = down_dev, up_dev, netns
        self.delay_ms, self.buffer = float(delay_ms), int(buffer_pkts)
        self.lock = threading.Lock()

    def cmd(self, *args):
        pre = ["ip", "netns", "exec", self.netns] if self.netns else []
        return pre + ["tc", *args]

    def netem_args(self, mbit):
        """netem with a rate = an emulated ISP line: fixed speed, extra delay, big (bloated) buffer."""
        return ["netem", "rate", f"{int(round(mbit * 1000))}kbit", "delay", f"{self.delay_ms:g}ms", "limit", str(self.buffer)]

    def plan(self, down, up):
        """The tc commands for one setting (separate so it can be unit-tested without root)."""
        out = []
        for dev, mbit in ((self.down_dev, down), (self.up_dev, up)):
            if mbit is None:
                continue
            if not 0.1 <= float(mbit) <= MAX_MBIT:
                raise ValueError(f"speed must be between 0.1 and {MAX_MBIT:g} Mbit/s")
            out.append(self.cmd("qdisc", "replace", "dev", dev, "root", *self.netem_args(float(mbit))))
        return out

    # ---- kernel state. The line tool only ever touches a ROOT queue that is either the kernel's default
    # ---- (handle 0:, e.g. mq / fq_codel / noqueue) or the netem it installed itself (recorded in STATE).
    def run(self, c):
        return subprocess.run(c, capture_output=True, text=True)

    def root_qdisc(self, dev):
        """(kind, handle) of the root queue of dev, or raises if it cannot be read."""
        r = self.run(self.cmd("-j", "qdisc", "show", "dev", dev))
        if r.returncode:
            raise RuntimeError(f"cannot read queues of {dev}: {r.stderr.strip()}")
        for q in json.loads(r.stdout or "[]"):
            if q.get("root"):
                return q.get("kind"), q.get("handle")
        return None, None

    def owned(self, dev, st):
        return bool(st.get("capped")) and dev in (st.get("devs") or {}).values() and st.get("netns") == self.netns

    def check_touchable(self, dev, st):
        kind, handle = self.root_qdisc(dev)
        if handle in (None, "0:"):
            return "default"
        if kind == "netem" and self.owned(dev, st):
            return "ours"
        raise RuntimeError(f"{dev} already has a '{kind}' queue ({handle}) that this tool did not install "
                           f"(SQM / another shaper?). Nothing was changed. Remove it yourself first.")

    def set(self, down, up=None):
        """All or nothing: if the second interface fails, the first is put back as it was."""
        with self.lock:
            st0 = self.read()
            if up is None:
                up = st0.get("up_mbit") if st0.get("capped") else None
            cmds = self.plan(down, up)                       # validates speeds before touching anything
            devs = [c[c.index("dev") + 1] for c in cmds]
            before = {dev: self.check_touchable(dev, st0) for dev in devs}
            done = []
            for dev, c in zip(devs, cmds):
                r = self.run(c)
                if r.returncode:
                    undo = self.compensate(done, before, st0)
                    raise RuntimeError(f"{' '.join(c)}: {r.stderr.strip()}; " + undo)
                done.append(dev)
            bad = [dev for dev in devs if self.root_qdisc(dev)[0] != "netem"]
            if bad:
                undo = self.compensate(done, before, st0)
                raise RuntimeError(f"tc said OK but {', '.join(bad)} has no netem root; " + undo)
            st = {"down_mbit": float(down), "up_mbit": None if up is None else float(up), "capped": True,
                  "delay_ms": self.delay_ms, "buffer_pkts": self.buffer, "t": time.time(),
                  "emulated": True, "devs": {"down": self.down_dev, "up": self.up_dev}, "netns": self.netns}
            self.write(st)
            return st

    def compensate(self, done, before, st0):
        """Put back every interface changed in this call. Returns a sentence for the error message."""
        failed = []
        for dev in reversed(done):
            if before[dev] == "default":
                r = self.run(self.cmd("qdisc", "del", "dev", dev, "root"))
            else:                                            # it was our own netem: restore the old rate
                mbit = st0["down_mbit"] if dev == st0["devs"].get("down") else st0["up_mbit"]
                r = self.run(self.cmd("qdisc", "replace", "dev", dev, "root", *self.netem_args(float(mbit)))) \
                    if mbit is not None else self.run(self.cmd("qdisc", "del", "dev", dev, "root"))
            if r.returncode:
                failed.append(f"{dev}: {r.stderr.strip()}")
        if failed:
            return "PARTIAL: could not undo " + "; ".join(failed) + " - check with 'line.py show'"
        return f"rolled back ({', '.join(done)} restored)" if done else "nothing was changed"

    def off(self):
        """Remove ONLY the caps this tool installed, then confirm the kernel default is back."""
        with self.lock:
            st0 = self.read()
            errors = []
            for dev in (self.down_dev, self.up_dev):
                kind, handle = self.root_qdisc(dev)
                if handle in (None, "0:"):
                    continue                                 # already default: nothing to remove
                if not (kind == "netem" and self.owned(dev, st0)):
                    errors.append(f"{dev}: '{kind}' queue ({handle}) not installed by this tool, left alone")
                    continue
                r = self.run(self.cmd("qdisc", "del", "dev", dev, "root"))
                if r.returncode or self.root_qdisc(dev)[1] not in (None, "0:"):
                    errors.append(f"{dev}: could not remove the cap ({r.stderr.strip() or 'still present'})")
            if errors:
                raise RuntimeError("; ".join(errors))     # state file unchanged: it still says what is installed
            st = {"down_mbit": None, "up_mbit": None, "capped": False, "t": time.time(), "emulated": False,
                  "devs": {"down": self.down_dev, "up": self.up_dev}, "netns": self.netns}
            self.write(st)
            return st

    def read(self):
        try:
            with open(STATE) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {"down_mbit": None, "up_mbit": None, "capped": False}

    @staticmethod
    def write(st):
        tmp = STATE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, STATE)

    def show(self):
        st = self.read()
        for dev in (self.down_dev, self.up_dev):
            r = self.run(self.cmd("qdisc", "show", "dev", dev))
            st.setdefault("tc", {})[dev] = r.stdout.strip() or r.stderr.strip()
        return st


def load_trace(path):
    """CSV with a header: t_s,down_mbit[,up_mbit] (seconds from start). Returns sorted rows."""
    rows = []
    with open(path) as f:
        for r in csv.DictReader(f):
            up = r.get("up_mbit")
            rows.append((float(r["t_s"]), float(r["down_mbit"]), float(up) if up not in (None, "") else None))
    rows.sort()
    if not rows:
        raise ValueError("trace is empty")
    return rows


def replay(line, rows, loop=False, log=print):
    while True:
        t0 = time.time()
        for t, d, u in rows:
            time.sleep(max(0.0, t0 + t - time.time()))
            st = line.set(d, u)
            log(f"{time.strftime('%H:%M:%S')} +{t:6.1f}s line {st['down_mbit']:g}/{st['up_mbit']} Mbit/s (EMULATED)")
        if not loop:
            return


def serve(line, bind, port):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, obj):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()
            self.wfile.write(b)

        def do_OPTIONS(self):
            self.reply(204, {})

        def do_GET(self):
            self.reply(200, line.read()) if self.path == "/line" else self.reply(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/line":
                return self.reply(404, {"error": "not found"})
            try:
                n = int(self.headers.get("Content-Length", 0) or 0)
                body = json.loads(self.rfile.read(min(n, 4096)) or b"{}")
                if body.get("off"):
                    st = line.off()
                else:
                    st = line.set(float(body["down_mbit"]), None if body.get("up_mbit") is None else float(body["up_mbit"]))
                print(f"{time.strftime('%H:%M:%S')} API from {self.client_address[0]}: {st.get('down_mbit')}/"
                      f"{st.get('up_mbit')} Mbit/s capped={st['capped']}", flush=True)
                self.reply(200, st)
            except (KeyError, ValueError, TypeError) as e:
                self.reply(400, {"error": f"bad request: {e}"})
            except RuntimeError as e:
                self.reply(500, {"error": str(e)})

    srv = ThreadingHTTPServer((bind, port), H)
    print(f"line API on http://{bind}:{port}/line  (Ctrl-C to stop; the cap stays as it is)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def hotspot(a):
    """Thin wrapper around NetworkManager: share this laptop's internet over Wi-Fi (NAT is done by NetworkManager)."""
    cmd = ["nmcli", "device", "wifi", "hotspot", "ifname", a.wifi, "ssid", a.ssid, "password", a.password]
    print("$", " ".join(cmd[:-1] + ["********"]))
    r = subprocess.run(cmd)
    if r.returncode == 0:
        subprocess.run(["ip", "-br", "addr", "show", a.wifi])
    return r.returncode


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--down-dev", help="interface towards the router (hotspot Wi-Fi; VM: w-in)")
    p.add_argument("--up-dev", help="interface towards the internet (Ethernet/USB; VM: w-out)")
    p.add_argument("--netns", help="run tc inside this network namespace (VM lab: vq-wan)")
    p.add_argument("--delay", type=float, default=0.0, help="extra one-way delay in ms (default 0: the real internet has its own)")
    p.add_argument("--buffer", type=int, default=1000, help="line buffer in packets (default 1000 = bloated modem, like the lab)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set"); s.add_argument("down", type=float); s.add_argument("up", type=float, nargs="?")
    sub.add_parser("off"); sub.add_parser("show")
    r = sub.add_parser("replay"); r.add_argument("trace"); r.add_argument("--loop", action="store_true")
    v = sub.add_parser("serve"); v.add_argument("--bind", default="127.0.0.1"); v.add_argument("--port", type=int, default=8090)
    h = sub.add_parser("hotspot"); h.add_argument("--wifi", required=True); h.add_argument("--ssid", default="VeriQoS-Line")
    h.add_argument("--password", required=True)
    a = p.parse_args()
    if a.cmd == "hotspot":
        sys.exit(hotspot(a))
    if not (a.down_dev and a.up_dev):
        p.error("--down-dev and --up-dev are required (see the top of this file)")
    line = Line(a.down_dev, a.up_dev, a.netns, a.delay, a.buffer)
    try:
        run_cmd(line, a)
    except (RuntimeError, ValueError) as e:
        sys.exit(f"line.py: FAILED: {e}")


def run_cmd(line, a):
    if a.cmd == "set":
        print(json.dumps(line.set(a.down, a.up)))
    elif a.cmd == "off":
        print(json.dumps(line.off()))
    elif a.cmd == "show":
        print(json.dumps(line.show(), indent=2))
    elif a.cmd == "replay":
        replay(line, load_trace(a.trace), a.loop)
    elif a.cmd == "serve":
        serve(line, a.bind, a.port)


if __name__ == "__main__":
    main()
