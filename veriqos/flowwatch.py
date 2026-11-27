"""Live traffic detector (runs as a thread inside the controller).

Listens on the router's INTERNET-side interface (default) and copies only the first 80 bytes of
each packet (Ethernet + IP + port headers). Every 2 s it groups packets into flows
and asks classifier.rules_classify() what each flow looks like: interactive (voice,
game), video_call, bulk, or unknown when the rules are not confident. Ports are
only used to keep flows apart, never to decide the class.

Why the internet side: measured in the detect_late test (call starts on an already busy line), the
video call was recognised in 21 of 21 windows from packets captured on the internet side, and in 0 of
21 from the home side. On the home side the packets have already been through the router's own fair
queue, which spreads each video frame out so the "frame burst" pattern disappears. Detect BEFORE you
shape. On a router that does NAT (IPv4), the internet side only shows the router's public address, so
the detector maps each flow back to the home device with the kernel's connection table (conntrack).

The user can correct any device or flow ("this console is bulk"); corrections are
saved to disk and always win over the detector.
"""
import ipaddress, json, os, socket, subprocess, threading, time
from collections import defaultdict

import classifier as C

STREAK_NEEDED = 2          # a flow must look the same in 2 windows in a row before anyone acts on it
RT_MIN_CONF = 0.60         # ...with at least this confidence, to count as a real-time flow (call / game)
UNSTICK_BULK_WINDOWS = 5   # a real-time flow is only re-labelled bulk after 5 confident bulk windows in a row
FORGET_S = 10.0            # a flow not seen for 10 s is forgotten
# Why "sticky": measured in the detect test, a video call is recognised while the line is calm, but once a
# download congests the line its packets arrive late and in clumps, and the same flow starts to look like
# bulk - exactly when it needs help. Apps do not change what they are in the middle of a flow, so the
# first stable verdict is kept unless there is strong, sustained evidence against it (or the user corrects it).
LABELS = set(C.CLASSES) | {"unknown"}
FEATURES_SHOWN = ("mean_len", "dom_mean_len", "kbps", "pps", "burst_rate", "gap_cv", "sym", "small_frac", "udp")


class FlowWatch:
    def __init__(self, dev, lan_nets, state_dir, side="wan"):
        self.dev, self.lan, self.side = dev, lan_nets, side
        self.nat = {}                      # (proto, public addr, public port, remote, rport) -> (home addr, home port)
        self.nat_t = 0.0
        self.lock = threading.Lock()
        self.rows = []
        self.flows = {}                    # key -> info dict
        self.windows_done = 0
        self.running = True
        self.error = None
        self.cpu_s = 0.0
        self.path = os.path.join(state_dir, "corrections.json")
        try:
            self.overrides = json.load(open(self.path))
        except (OSError, ValueError):
            self.overrides = {}

    # ---------------- user corrections ----------------
    def correct(self, target, label):
        """target = '10.0.1.30' (whole device) or '10.0.1.30/udp' (one protocol of it)."""
        host = target.split("/")[0]
        if not C.is_home(host, self.lan):
            return False, "only devices inside the home network can be corrected"
        if "/" in target and target.split("/")[1] not in ("udp", "tcp"):
            return False, "use <address> or <address>/udp or <address>/tcp"
        if label == "clear":
            self.overrides.pop(target, None)
        elif label in C.CLASSES:
            self.overrides[target] = label
        else:
            return False, f"label must be one of {', '.join(C.CLASSES)} or clear"
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.overrides, f)
        os.replace(tmp, self.path)
        return True, ""

    # ---------------- capture ----------------
    def start(self):
        threading.Thread(target=self._capture, daemon=True).start()
        threading.Thread(target=self._classify_loop, daemon=True).start()

    def _capture(self):
        try:
            s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.ntohs(0x0003))
            s.bind((self.dev, 0))
            s.settimeout(0.5)
        except OSError as e:
            self.error = f"detector cannot listen on {self.dev}: {e}"
            return
        buf = bytearray(80)
        while self.running:
            try:
                n, addr = s.recvfrom_into(buf, 80)       # headers only: at most 80 bytes are copied
            except socket.timeout:
                continue
            except OSError:
                continue
            rec = C.parse(bytes(buf[:n]))
            if not rec:
                continue
            out = addr[2] == socket.PACKET_OUTGOING
            row = {"t": time.time(), "dir": ("up" if out else "down") if self.side == "wan" else ("down" if out else "up"),
                   "proto": rec[0], "src": rec[1], "sport": rec[2], "dst": rec[3], "dport": rec[4], "length": rec[5]}
            with self.lock:
                self.rows.append(row)

    def _classify_loop(self):
        nxt = time.time() + C.WINDOW_S
        while self.running:
            time.sleep(max(0.0, nxt - time.time()))
            t_cpu = time.process_time()
            t_end = nxt
            nxt += C.WINDOW_S
            with self.lock:
                rows, self.rows = self.rows, []
            rows = self.un_nat(rows)
            wins = C.flow_windows_rows(rows, t0=t_end - C.WINDOW_S, lan=self.lan)
            self.update(wins, t_end)
            self.cpu_s += time.process_time() - t_cpu

    # ---------------- NAT: map internet-side flows back to home devices ----------------
    def load_conntrack(self):
        """Read the kernel's connection table (/proc/net/nf_conntrack, or the conntrack tool). Each entry
        holds the original direction (home device -> server) and the reply direction (server -> router's
        public address). Only addresses, ports and protocol are read."""
        text = ""
        try:
            with open("/proc/net/nf_conntrack") as f:
                text = f.read()
        except OSError:
            try:
                text = subprocess.run(["conntrack", "-L", "-o", "extended"], capture_output=True, text=True,
                                      timeout=2).stdout
            except (OSError, subprocess.TimeoutExpired):
                return
        nat = {}
        for line in text.splitlines():
            parts = line.split()
            proto = "udp" if " udp " in f" {line} " else ("tcp" if " tcp " in f" {line} " else None)
            if not proto:
                continue
            kv = [p.split("=", 1) for p in parts if "=" in p]
            src = [v for k, v in kv if k == "src"]; dst = [v for k, v in kv if k == "dst"]
            sp = [v for k, v in kv if k == "sport"]; dp = [v for k, v in kv if k == "dport"]
            if len(src) < 2 or len(sp) < 2:
                continue
            home, hport = src[0], int(sp[0])                 # original: home -> remote
            remote, rport = dst[0], int(dp[0])
            pub, pport = dst[1], int(dp[1])                  # reply: remote -> public address
            if C.is_home(home, self.lan) and not C.is_home(pub, self.lan):
                nat[(proto, pub, pport, remote, rport)] = (home, hport)
        self.nat = nat

    def un_nat(self, rows):
        if self.side != "wan" or not rows:
            return rows
        if any(not C.is_home(r["src"], self.lan) and not C.is_home(r["dst"], self.lan) for r in rows[:200]):
            if time.time() - self.nat_t > 2.0:
                self.load_conntrack(); self.nat_t = time.time()
            out = []
            for r in rows:
                if C.is_home(r["src"], self.lan) or C.is_home(r["dst"], self.lan):
                    out.append(r); continue
                if r["dir"] == "down":           # server -> public address
                    m = self.nat.get((r["proto"], r["dst"], r["dport"], r["src"], r["sport"]))
                    if m:
                        r = dict(r, dst=m[0], dport=m[1])
                else:                            # public address -> server
                    m = self.nat.get((r["proto"], r["src"], r["sport"], r["dst"], r["dport"]))
                    if m:
                        r = dict(r, src=m[0], sport=m[1])
                if m:
                    out.append(r)
            return out
        return rows

    def update(self, wins, t_end):
        """One 2-second step: classify each flow's window and update its verdict (sticky, see top)."""
        seen = set()
        with self.lock:
            for f in wins:
                if f["window"] != 0:
                    continue
                key = f["key"]
                seen.add(key)
                label, conf, reasons = C.rules_classify(f)
                old = self.flows.get(key)
                streak = old["streak"] + 1 if old and old["label"] == label else 1
                rt_hits = (old["rt_hits"] + 1 if old else 1) if (label in ("interactive", "video_call")
                                                                   and conf >= RT_MIN_CONF) else 0
                sticky = old["sticky"] if old else None
                bulk_run = (old["bulk_run"] + 1 if old else 1) if (label == "bulk" and conf >= 0.75) else 0
                if sticky is None and rt_hits >= STREAK_NEEDED:
                    sticky = label
                elif sticky and bulk_run >= UNSTICK_BULK_WINDOWS:
                    sticky = None
                self.flows[key] = {"label": label, "conf": round(conf, 2), "reasons": reasons,
                                   "kbps": round(f["kbps"]), "down_kbps": round(f["down_kbps"], 2) if "down_kbps" in f else None,
                                   "up_kbps": round(f["up_kbps"], 2) if "up_kbps" in f else None, "streak": streak, "rt_hits": rt_hits,
                                   "sticky": sticky, "bulk_run": bulk_run,
                                   "features": {k: round(f[k], 3) for k in FEATURES_SHOWN if k in f},
                                   "first": old["first"] if old else t_end, "last": t_end}
            for key in [k for k, v in self.flows.items() if t_end - v["last"] > FORGET_S]:
                del self.flows[key]
            self.windows_done += 1
            self.last_window_t = t_end

    # ---------------- results ----------------
    def final_label(self, key, info):
        proto, home = key[0], key[1]
        o = self.overrides.get(f"{home}/{proto}", self.overrides.get(home))
        return (o, True) if o else (info["sticky"] or info["label"], False)

    def snapshot(self):
        with self.lock:
            out = []
            for key, v in sorted(self.flows.items(), key=lambda kv: -kv[1]["kbps"]):
                label, corrected = self.final_label(key, v)
                out.append({"flow": f"{key[1]} {key[0]}:{key[2]} <-> {key[3]}:{key[4]}", "home": key[1],
                            "proto": key[0], "home_port": key[2], "remote": key[3], "remote_port": key[4],
                            "down_kbit_s": v.get("down_kbps"), "up_kbit_s": v.get("up_kbps"), "label": label, "detected": v["label"],
                            "confidence": v["conf"], "user_corrected": corrected, "kbit_s": v["kbps"],
                            "kept_as_realtime": bool(v["sticky"]) and not corrected,
                            "stable_windows": v["streak"], "why": v["reasons"],
                            "features": v.get("features", {}), "realtime_windows": v.get("rt_hits", 0),
                            "windows_needed": STREAK_NEEDED, "min_confidence": RT_MIN_CONF,
                            "age_s": round(time.time() - v["last"], 1)})   # since the flow was last seen
            return out

    def devices(self):
        per = defaultdict(lambda: defaultdict(int))
        for f in self.snapshot():
            per[f["home"]][f["label"]] += f["kbit_s"]
        return {h: max(d.items(), key=lambda kv: kv[1])[0] for h, d in per.items()}

    def skip_reasons(self):
        """Flows that look like a call / game but are NOT (yet) automatic-protection candidates, with the rule
        that was not met. Used for the dashboard's "skipped" records."""
        out = []
        with self.lock:
            items = list(self.flows.items())
        for key, v in items:
            label, corrected = self.final_label(key, v)
            if corrected or v["sticky"] or v["label"] not in ("interactive", "video_call"):
                continue
            flow = f"{key[1]} {key[0]}:{key[2]} <-> {key[3]}:{key[4]}"
            if v["conf"] < RT_MIN_CONF:
                why = f"confidence {v['conf']:.2f} below {RT_MIN_CONF:.2f}"
            else:
                why = f"stable in {v['rt_hits']} of {STREAK_NEEDED} required detector windows"
            out.append({"key": flow, "host": key[1], "label": v["label"], "reason": why})
        return out

    def protect_candidates(self, min_conf, max_flows):
        """Flows that should be in the priority lane: detected interactive / video_call with enough
        confidence for 2 windows in a row (then kept, see "sticky" above), or corrected to that by the user.
        Biggest first."""
        out = []
        with self.lock:
            items = list(self.flows.items())
        for key, v in items:
            label, corrected = self.final_label(key, v)
            if label not in ("interactive", "video_call"):
                continue
            if corrected or v["sticky"]:
                out.append((v["kbps"], {"host": key[1], "proto": 17 if key[0] == "udp" else 6,
                                        "port": key[2], "label": label, "conf": v["conf"],
                                        "corrected": corrected}))
        out.sort(key=lambda x: -x[0])
        return [r for _, r in out[:max_flows]]
