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

Two classifiers (EXPERIMENTAL switch): "rules" (classifier.rules_classify, the default and the baseline the
competition asks for) and "ml" (ml_classifier: a random forest trained on the VNAT dataset, 1-second windows).
When the model file loads, BOTH run on every flow in every window, so the dashboard can show where they agree.
Only the one switched on feeds the sticky logic below and so decides the priority lane. If "ml" has no answer
for a flow (too few packets in each 1-second half, or an error) that flow uses the rules answer for that window.

Shown labels (display only): the detector still decides every 2 s, and protection, fairness and flows.jsonl use
that per-step answer. What the dashboard SHOWS changes only once per display block (DISPLAY_S, default 5 s,
aligned to the clock): the label that covered the most seconds of that block wins. Each 2-second step votes with
the seconds it overlaps the block (a 5 s block = 2.5 steps, so weights like 2 + 2 + 1); "unknown" only wins when
nothing else was seen; a tie goes to the higher confidence, then the latest. A user correction shows at once.
"""
import ipaddress, json, math, os, socket, subprocess, threading, time
from collections import defaultdict

import classifier as C
import ml_classifier as ML

STREAK_NEEDED = 2          # a flow must look the same in 2 windows in a row before anyone acts on it
RT_MIN_CONF = 0.60         # ...with at least this confidence, to count as a real-time flow (call / game)
UNSTICK_BULK_WINDOWS = 5   # a real-time flow is only re-labelled bulk after 5 confident bulk windows in a row
FORGET_S = 10.0            # a flow not seen for 10 s is forgotten
DISPLAY_S = 5.0            # shown labels change once per 5 s block: majority of the steps inside it (see top)
SHOWN_FIELDS = ("label", "detected", "rules", "ml")
# Why "sticky": measured in the detect test, a video call is recognised while the line is calm, but once a
# download congests the line its packets arrive late and in clumps, and the same flow starts to look like
# bulk - exactly when it needs help. Apps do not change what they are in the middle of a flow, so the
# first stable verdict is kept unless there is strong, sustained evidence against it (or the user corrects it).
LABELS = set(C.CLASSES) | {"unknown"}
FEATURES_SHOWN = ("mean_len", "dom_mean_len", "kbps", "pps", "burst_rate", "gap_cv", "sym", "small_frac", "udp")
MODES = ("rules", "ml")


def majority(items):
    """items = [(label, seconds, confidence, t_end)] -> {"label", "conf", "share", "seconds"} or None.
    The label covering the most seconds wins; "unknown" only if nothing else; ties: confidence, then latest."""
    secs, conf_s, last = {}, {}, {}
    for label, s, conf, t in items:
        secs[label] = secs.get(label, 0.0) + s
        conf_s[label] = conf_s.get(label, 0.0) + s * conf
        last[label] = max(last.get(label, t), t)
    if not secs:
        return None
    pool = [k for k in secs if k != "unknown"] or list(secs)
    best = max(pool, key=lambda k: (round(secs[k], 6), conf_s[k] / secs[k], last[k]))
    total = sum(secs.values())
    return {"label": best, "conf": round(conf_s[best] / secs[best], 2),
            "share": round(secs[best] / total, 2), "seconds": round(total, 1)}


class FlowWatch:
    def __init__(self, dev, lan_nets, state_dir, side="wan", classifier="rules", ml_model=None,
                 display_s=DISPLAY_S):
        self.dev, self.lan, self.side = dev, lan_nets, side
        self.display_s = float(display_s)
        self.block_end = None              # end of the display block being collected (clock-aligned)
        self.nat = {}                      # (proto, public addr, public port, remote, rport) -> (home addr, home port)
        self.nat_t = 0.0
        self.lock = threading.Lock()
        self.rows = []
        self.tap = None                    # optional fn(rows): gets every 2 s batch after un_nat (datarec.py)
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
        # classifier switch: the config gives the start value; a dashboard switch is saved in state_dir
        self.ml, self.ml_error = ML.load(ml_model)
        # confidence gate: a model file may ask for a stricter confidence before ITS call/game votes count
        # (meta "rt_min_conf", chosen by ml/own_cv.py). Files without it behave exactly as before.
        self.ml_rt_conf = ML.rt_min_conf(self.ml, RT_MIN_CONF)
        self.mode_path = os.path.join(state_dir, "classifier.json")
        self.mode, self.mode_t, self.agree, self.compared = "rules", time.time(), 0, 0
        try:
            with open(self.mode_path) as fh:
                saved = json.load(fh).get("mode")
        except (OSError, ValueError, AttributeError):
            saved = None
        if (saved if saved in MODES else classifier) == "ml" and self.ml:
            self.mode = "ml"              # asked for ML but the model did not load: stay on rules (ml_error says why)

    # ---------------- classifier switch ----------------
    def set_mode(self, mode):
        """Switch which classifier decides. Each flow's decision state restarts so the new classifier earns
        protection on its own; flows already in the priority lane stay there until they end (controller)."""
        if mode not in MODES:
            return False, "mode must be 'rules' or 'ml'"
        if mode == "ml" and not self.ml:
            return False, self.ml_error or "ML model not loaded"
        with self.lock:
            if mode != self.mode:
                self.mode, self.mode_t, self.agree, self.compared = mode, time.time(), 0, 0
                self._restart_decisions()
        tmp = self.mode_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"mode": mode, "t": round(time.time(), 3)}, f)
        os.replace(tmp, self.mode_path)
        return True, ""

    def _restart_decisions(self):
        """Every flow earns protection again from scratch (caller holds the lock)."""
        for v in self.flows.values():
            v.update(streak=0, rt_hits=0, sticky=None, bulk_run=0, votes=[])

    def restart_decisions(self):
        with self.lock:
            self._restart_decisions()

    def classifier_status(self):
        m = self.ml
        return {"mode": self.mode, "since": round(self.mode_t, 3), "modes": list(MODES),
                "ml_available": bool(m), "ml_error": self.ml_error,
                "ml_model": None if not m else {"file": os.path.basename(m.path), "trees": len(m.trees),
                                                "features": len(m.features), "window_s": ML.SUB_WINDOW_S,
                                                "unknown_below": ML.UNKNOWN_BELOW,
                                                "realtime_min_conf": self.ml_rt_conf,
                                                "trained_on": m.meta.get("trained_on"),
                                                "validation": m.meta.get("validation"),
                                                "warning": m.meta.get("warning")},
                "agreement": {"windows_compared": self.compared, "same_label": self.agree,
                              "share": round(self.agree / self.compared, 3) if self.compared else None}}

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
            if self.tap:
                try:
                    self.tap(rows)             # dataset recording: header fields only, never affects detection
                except Exception as e:     # noqa: BLE001
                    self.tap_error = str(e)
            wins = C.flow_windows_rows(rows, t0=t_end - C.WINDOW_S, lan=self.lan)
            pkts = ML.flow_packets(rows, self.lan, C.is_home) if self.ml else None
            self.update(wins, t_end, pkts=pkts, t0=t_end - C.WINDOW_S)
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

    def ml_answer(self, key, pkts, t0):
        if not self.ml or pkts is None or key not in pkts:
            return None
        try:
            return ML.classify(self.ml, pkts[key], key[0], t0, span=C.WINDOW_S)
        except Exception as e:                      # a model problem must never stop the detector
            self.ml_error = f"ML failed on a flow: {type(e).__name__}: {e}"
            return None

    def update(self, wins, t_end, pkts=None, t0=None):
        """One 2-second step: classify each flow's window and update its verdict (sticky, see top)."""
        seen = set()
        with self.lock:
            for f in wins:
                if f["window"] != 0:
                    continue
                key = f["key"]
                seen.add(key)
                r_label, r_conf, r_reasons = C.rules_classify(f)
                ml = self.ml_answer(key, pkts, t0 if t0 is not None else t_end - C.WINDOW_S)
                if ml:
                    self.compared += 1
                    self.agree += ml[0] == r_label
                if self.mode == "ml" and ml:
                    label, conf, reasons, by = ml[0], ml[1], ml[2], "ml"
                else:
                    label, conf, reasons, by = r_label, r_conf, r_reasons, "rules"
                    if self.mode == "ml":
                        reasons = ["ML had no answer (too few packets per 1 s); rules used"] + list(reasons)
                old = self.flows.get(key)
                streak = old["streak"] + 1 if old and old["label"] == label else 1
                need = self.ml_rt_conf if by == "ml" else RT_MIN_CONF
                rt_hits = (old["rt_hits"] + 1 if old else 1) if (label in ("interactive", "video_call")
                                                                   and conf >= need) else 0
                sticky = old["sticky"] if old else None
                bulk_run = (old["bulk_run"] + 1 if old else 1) if (label == "bulk" and conf >= 0.75) else 0
                if sticky is None and rt_hits >= STREAK_NEEDED:
                    sticky = label
                elif sticky and bulk_run >= UNSTICK_BULK_WINDOWS:
                    sticky = None
                self.flows[key] = {"label": label, "conf": round(conf, 2), "reasons": reasons,
                                   "kbps": round(f["kbps"]), "down_kbps": round(f["down_kbps"], 2) if "down_kbps" in f else None,
                                   "up_kbps": round(f["up_kbps"], 2) if "up_kbps" in f else None, "streak": streak, "rt_hits": rt_hits,
                                   "sticky": sticky, "bulk_run": bulk_run, "by": by,
                                   "rules": {"label": r_label, "conf": round(r_conf, 2)},
                                   "ml": None if not ml else {"label": ml[0], "conf": round(ml[1], 2),
                                                              "probs": ml[3]["probs"], "windows": ml[3]["windows"]},
                                   "features": {k: round(f[k], 3) for k in FEATURES_SHOWN if k in f},
                                   "first": old["first"] if old else t_end, "last": t_end,
                                   "votes": old.get("votes", []) if old else [],
                                   "shown": old.get("shown") if old else None}
                info = self.flows[key]
                eff, _ = self.final_label(key, info)
                info["votes"].append((t_end, {"label": (eff, conf), "detected": (label, conf),
                                              "rules": (r_label, r_conf),
                                              "ml": (ml[0], ml[1]) if ml else None}))
            self.close_blocks(t_end)
            for key in [k for k, v in self.flows.items() if t_end - v["last"] > FORGET_S]:
                del self.flows[key]
            self.windows_done += 1
            self.last_window_t = t_end

    # ---------------- shown labels: one majority answer per display block ----------------
    def close_blocks(self, t_end):
        """Publish every display block that has ended by t_end. Caller holds the lock."""
        if self.block_end is None:
            self.block_end = (math.floor(t_end / self.display_s) + 1) * self.display_s
        while t_end >= self.block_end:
            a, b = self.block_end - self.display_s, self.block_end
            for v in self.flows.values():
                shown = {}
                for field in SHOWN_FIELDS:
                    items = []
                    for t, votes in v["votes"]:
                        overlap = min(t, b) - max(t - C.WINDOW_S, a)
                        if overlap > 1e-9 and votes.get(field):
                            items.append((votes[field][0], overlap, votes[field][1], t))
                    shown[field] = majority(items)
                v["votes"] = [x for x in v["votes"] if x[0] > b]     # older steps cannot reach the next block
                if shown["label"]:                                    # no step in this block: keep the last one
                    shown["t"] = round(b, 3)
                    v["shown"] = shown
            self.block_end += self.display_s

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
                sh = v.get("shown") or {}
                live = {"label": label, "detected": v["label"], "rules": (v.get("rules") or {}).get("label"),
                        "ml": (v.get("ml") or {}).get("label")}
                # before the first block closes, show the live answer; a user correction shows at once
                shown = {k: (sh[k]["label"] if sh.get(k) else live[k]) for k in SHOWN_FIELDS}
                if corrected:
                    shown["label"] = label
                out.append({"shown_label": shown["label"], "shown_detected": shown["detected"],
                            "shown_confidence": sh["detected"]["conf"] if sh.get("detected") else v["conf"],
                            "shown_share": sh["label"]["share"] if sh.get("label") else None,
                            "shown_rules": ({"label": shown["rules"], "conf": sh["rules"]["conf"]}
                                            if sh.get("rules") else v.get("rules")),
                            "shown_ml": ({"label": shown["ml"], "conf": sh["ml"]["conf"]}
                                         if sh.get("ml") else v.get("ml")),
                            "shown_at": sh.get("t"), "display_s": self.display_s,
                            "flow":f"{key[1]} {key[0]}:{key[2]} <-> {key[3]}:{key[4]}", "home": key[1],
                            "proto": key[0], "home_port": key[2], "remote": key[3], "remote_port": key[4],
                            "down_kbit_s": v.get("down_kbps"), "up_kbit_s": v.get("up_kbps"), "label": label, "detected": v["label"],
                            "confidence": v["conf"], "user_corrected": corrected, "kbit_s": v["kbps"],
                            "kept_as_realtime": bool(v["sticky"]) and not corrected,
                            "stable_windows": v["streak"], "why": v["reasons"],
                            "features": v.get("features", {}), "realtime_windows": v.get("rt_hits", 0),
                            "windows_needed": STREAK_NEEDED,
                            "min_confidence": self.ml_rt_conf if v.get("by") == "ml" else RT_MIN_CONF,
                            "age_s": round(time.time() - v["last"], 1),   # since the flow was last seen
                            "decided_by": v.get("by", "rules"), "rules": v.get("rules"), "ml": v.get("ml"),
                            "agree": (None if not v.get("ml") or not v.get("rules")
                                      else v["ml"]["label"] == v["rules"]["label"])})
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
            need = self.ml_rt_conf if v.get("by") == "ml" else RT_MIN_CONF
            if v["conf"] < need:
                why = f"confidence {v['conf']:.2f} below {need:.2f}"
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
