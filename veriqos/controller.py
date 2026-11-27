#!/usr/bin/env python3
"""VeriQoS controller. Runs inside the home router (the vq-rtr namespace).

Four jobs, in plain words:
  1. Speed checker  - every 50 ms it bounces a tiny packet off a server and
                      measures the delay in each direction. If delay rises,
                      a queue is building somewhere = the line got slower.
  2. Traffic control- keeps CAKE's speed limit just under the real line
                      speed, so the queue stays in our router where CAKE
                      can keep calls fast (instead of in the ISP's buffer).
  3. Intent         - "prioritise this device's call for N minutes". Puts the
                      device's real-time (UDP) traffic in CAKE's Video lane,
                      which CAKE itself caps at half of the line, so downloads
                      never stop. Auto-expires.
  4. Self-checker   - every policy change (from a user, an operator, or a
                      future AI module) is measured for a few seconds.
                      If delay got worse, or CAKE starts dropping the
                      prioritised traffic, the change is undone automatically.

  5. Detector       - (optional) watches packet headers only and labels each flow
                      interactive / video_call / bulk / unknown, with a confidence.
                      The user can correct it. With auto_protect on, confident
                      interactive / video-call flows are put in the priority lane
                      - through the same self-checker, so a bad guess is undone.
  6. Guards         - the priority lane is switched off if CAKE starts dropping it,
                      or if it squeezes everyone else below a guaranteed minimum
                      share (bulk floor). A separate watchdog (watchdog.py) puts the
                      router in a safe fixed setting if this program ever stops.

Only packet timing, header fields and byte counters are used. No user data is read.
Where it runs (lab, Ubuntu laptop router, OpenWrt) is set by a config file
(see config.py and configs/). Talk to it with ./vq (127.0.0.1:8080 on the router).
"""
import argparse, ipaddress, json, math, os, resource, signal, socket, statistics
import struct, sys, threading, time, urllib.parse, urllib.request
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config as CFG
import runner as RUN
import queueview
from history import History
from marker import Marker

# Where tc / nft / counters live. LocalRunner = this machine (lab, single-box router).
# Split mode (SPLIT-01) swaps in a ShellRunner to the router; set once in Controller.__init__.
RUNNER = RUN.LocalRunner()

# ---------------- settings (all in one place, all explainable) ----------------
TICK_S = 0.2              # how often the controller decides
PROBE_EVERY_S = 0.05      # speed-checker packets: 20 per second
BASELINE_WINDOW_S = 60    # "normal" delay = lowest delay seen in last 60 s...
BASELINE_RISE_MS = 0.01   # ...and it may only creep UP slowly (0.05 ms per second)
START_FRACTION = 0.95     # start the speed limit at 95% of the plan speed...
CEILING_FRACTION = 0.99   # ...and never go above 99% of it (at 100% the queue moves to the ISP box)
BLOAT_MS = 15             # delay this much above normal = queue is building fast
MILD_MS = 6               # delay this much above normal = a small queue is starting
CLEAR_MS = 4              # delay this close to normal = line is clear
STEP_DOWN = 0.80          # line got slower: cut to 80% of what really gets through (drains the queue fast)
BACK_OFF = 0.90           # big queue but line speed unchanged: cut 10%
BACK_OFF_MILD = 0.97      # small queue: cut 3%
PROBE_FIRST = 0.05        # line clear and busy: try 5% faster...
PROBE_GROWTH = 2.0        # ...and double the step after every probe that worked
PROBE_MAX = 0.60          # (never more than +60% in one step)
PROBE_PAST_KNEE = 0.10    # once traffic passes the old "queue starts here" speed, restart probing at +10%
PROBE_OK_FILL = 0.97      # a probe worked as soon as traffic fills 97% of the new limit with no delay rise
NEAR_KNEE = 0.92          # close to the speed where the queue last started...
PROBE_NEAR = 0.02         # ...only try 2% faster
DRAIN_CHECK_S = 0.4       # 0.4 s after a big cut, if the queue is not shrinking, cut once more...
DRAIN_CUT = 0.85          # ...by 15%, so the leftover queue drains quickly
PROBE_WATCH_S = 0.6       # a probe that raises delay within 0.6 s is undone at once
COOLDOWN_MAX_S = 2.0      # after a failed probe wait 1 s, then 2 s before the next (bounds recovery time)
PROBE_UNDO = 0.98         # an undone probe goes 2% below where it started, so the small queue drains fast
WARMUP_S = 3.0            # first 3 s: only learn the normal delay, change nothing
BUSY_LOAD = 0.75          # only slow down if traffic really fills >= 75% of our limit...
DROP_FROM_PEAK = 0.85     # ...or if throughput fell below 85% of its recent peak (line got slower)
SLOWER_NEEDS_BUSY = 0.75  # CTRL-01: "line got slower" only if the recent peak really FILLED >= 75% of our limit. When we
                          # were not the bottleneck, a throughput fall is just less demand and a delay rise is outside the
                          # router (noisy mobile line: 17 -> 1.8 Mbit/s on an idle line, P1 26 Nov) -> no line-slower cut
SLOWER_MAX_CUT = 0.50     # CTRL-01: one line-slower cut never goes below half the old limit (a real drop still settles
                          # in 2 cuts, ~0.4 s apart; a wrong reading can no longer jump straight to the minimum)
PEAK_WINDOW_S = 2.0
KNEE_MEMORY_S = 10.0      # forget the "queue started here" speed after 10 s (then probing past it is allowed again;
                          # a real speed-up is caught at once by the burst check, which clears this memory)
KNEE_CEILING = 0.98       # while remembered, never probe above 98% of the speed where the queue started
USELESS_CUTS = 3          # if 3 cuts within 6 s did not lower the delay, the queue is not caused by
USELESS_WINDOW_S = 6.0    # traffic we can slow down (e.g. a non-responsive flood arriving from the
CUT_PAUSE_S = 10.0        # internet): undo those cuts and pause cutting for 10 s (bounded, logged)
HOLD_S = 1.0              # after a big cut, wait at least 1 s
HOLD_MILD_S = 0.6         # after a small cut or undone probe, wait 0.6 s (queue drains)
DRAIN_WAIT_MAX_S = 4.0    # after a cut, while traffic flows at our limit, let the queue drain (max 4 s)
MIN_FLOW_KBIT = 1000      # below 1 Mbit/s of traffic we cannot judge the line speed
MIN_CHANGE = 0.01         # ignore changes smaller than 1% (avoids jitter)
VERIFY_S = 5.0            # self-checker: watch 5 s before and after a change
ROLLBACK_MARGIN_MS = 5    # undo if typical delay got worse by more than 5 ms (and is above 15 ms)...
FAST_ABORT_MS = 30        # ...or immediately if 30 ms worse for a full second
TRAIN_EVERY_S = 0.5        # line-speed check: every 0.5 s while running below 70% of the plan speed
TRAIN_EVERY_SLOW_S = 2.0   # (every 2 s otherwise) ask the test server for a burst...
TRAIN_PKTS, TRAIN_SIZE = 10, 1200   # ...of 10 packets of 1200 bytes (0.2 Mbit/s on average at most)
PROBE_HEADROOM = float(os.environ.get("VQ_HEADROOM", "0.08"))   # never probe above the measured line speed
                           # minus 8% (v6: 4%). Closer than that, every TV/video burst starts a queue at the ISP box
                           # and the limit hunts (queue -> cut -> probe -> queue): the lag bumps and dips in v6
CEIL_WINDOW_S = 5.0        # line-speed readings used for that ceiling: last 3 within 5 s (they come every 0.5-2 s)
TRAIN_WIRE_EXTRA = 42      # UDP + IPv4 + Ethernet header bytes the line also carries
TRAIN_JUMP_RATIO = 1.3     # if the line looks >= 30% faster than our limit (in 2 checks in a row)...
TRAIN_JUMP_TO = 0.90       # ...jump the limit to 90% of the measured speed (the delay checks still watch it)
TRAIN_MAX_OF_PLAN = 1.10   # a burst reading above 110% of the plan speed is impossible (VM timer glitch): ignore it
JUMP_VERIFY_S = 3.0        # for 3 s after a jump: if the delay is high and less than 60% of the new limit
JUMP_WRONG_FILL = 0.60     # really gets through, the line did NOT get faster - treat it as "line slower" at once
SLOW_CHECK_MAX_S = 1.5     # every "line slower" cut is checked: a fresh burst is requested at once, and if it shows
SLOW_CONFIRM = 0.70        # the line still carries >= 70% of the old limit (and the delay is back to normal), the cut
                           # was caused by a short traffic dip, not a slower line -> undone at once (with a receipt)
LOSS_LIMIT_PCT = 1.0      # ...or if CAKE drops more than 1% of the prioritised traffic
GUARD_SOFT_PCT = 2.0      # intent guard: two 5 s checks in a row above 2% loss -> switch off
GUARD_HARD_PCT = 10.0     # ...or one 5 s check above 10% loss -> switch off at once
VERIFY_BUSY_LOAD = 0.5    # a change can only be judged on delay if the line was at least half used
MAX_INTENT_MIN = 120      # intent can last at most 2 hours
SAFE_MODE_ROLLBACKS = 3   # 3 rollbacks within 60 s = stop accepting changes
AUTO_MIN_CONF = 0.60      # detector: act only on flows seen as call/game with confidence >= 0.6 in 2 windows in a row
AUTO_MAX_FLOWS = 4        # at most 4 flows protected automatically at once
AUTO_PAUSE_S = 60.0       # after a guard switched the priority off, no automatic priority for 60 s
FLOOR_SHARE = 0.25        # bulk floor: everyone else keeps >= 25% of the speed limit while a priority is on...
FLOOR_BAD_S = 2           # ...checked every second; 2 bad seconds in a row (while they had data waiting) = switch off
HEARTBEAT_EVERY_S = 0.2   # the watchdog expects a heartbeat at least every 2 s
FAIR_FRESH_S = 3.0        # dashboard fairness: a download flow not seen in the last detector window counts as 0
# CAKE diffserv4 lanes: 1:1 Bulk, 1:2 Best effort, 1:3 Video, 1:4 Voice.
# Measured in this lab: the Voice lane serves data in 300-byte turns, so a
# bursty video call queues up there (more delay, some loss). The Video lane
# has normal-size turns and priority up to 50% of the line.
INTENT_LANE = os.environ.get("VQ_LANE", "1:3")
ICMP_EVERY_S = 0.05       # ICMP mode: 20 timestamp requests per second in total, spread over the reflectors
ICMP_BASE_WINDOW_S = 60.0 # per reflector, "normal" = lowest one-way delay seen in the last 60 s
INTENT_TIN = int(INTENT_LANE.split(":")[1]) - 1     # index in CAKE's statistics

HDR = struct.Struct("!Qdd")
THDR = struct.Struct("!4sIII")       # b"TRN1", train id, index, packets in train
DASHBOARD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html")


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


def tc(*args):
    r = RUNNER.run(["tc", *args])
    return r.ok, r.msg


# ---------------- dashboard metrics (plain functions, unit-tested) ----------------
def jain(xs):
    """Jain's fairness index over the devices that WANT bandwidth: 1.0 = all get the same speed, 1/n = one
    gets everything. A stalled device counts as 0 (that is exactly the unfairness to show), never dropped.
    None if fewer than 2 devices, or if nobody got anything (nothing to compare)."""
    xs = [max(0.0, float(x)) for x in xs]
    if len(xs) < 2 or sum(xs) <= 0:
        return None
    return sum(xs) ** 2 / (len(xs) * sum(x * x for x in xs))


def jitter_ms(groups):
    """Jitter like RFC 3550: average change in delay between consecutive packets, in ms. `groups` maps each
    reflector to its round trips in arrival order (reflectors are never mixed: their normal delays differ)."""
    diffs = [abs(b - a) for v in groups.values() for a, b in zip(v, v[1:])]
    return 1000 * statistics.mean(diffs) if diffs else None


def mos_estimate(rtt_ms, jitter, loss_pct):
    """Estimated call quality 1-5 (MOS) from lag, jitter and loss: the simplified ITU-T G.107 E-model of
    Cole & Rosenbluth (2001), G.711 voice, random loss. One-way delay = half the round trip + a jitter
    buffer of 2 x jitter + 10 ms packetisation. An ESTIMATE, not a listening test."""
    d = rtt_ms / 2 + 2 * jitter + 10
    i_d = 0.024 * d + (0.11 * (d - 177.3) if d > 177.3 else 0)
    i_e = 30 * math.log(1 + 15 * loss_pct / 100)
    r = max(0.0, min(100.0, 94.2 - i_d - i_e))
    return 1 + 0.035 * r + 7e-6 * r * (r - 60) * (100 - r)


class Direction:
    """One direction of the internet line (download or upload)."""

    def __init__(self, name, dev, start_kbit, max_kbit, min_kbit):
        self.name, self.dev = name, dev
        self.max_kbit, self.min_kbit = max_kbit, min_kbit
        self.rate_kbit = start_kbit          # start at 95% of the plan speed
        self.hist = deque()                  # (time, delay) for the baseline
        self.base_ms = None
        self.prev_bytes, self.prev_t = None, None
        self.hold_until = 0.0
        self.last_cut = None                 # (time, delta) of last cut
        self.delta_ms = 0.0
        self.step = PROBE_FIRST              # size of the next upward probe
        self.probe = None                    # {"t": when, "from": rate before the probe}
        self.knee_kbit = None                # speed limit at which a queue last started
        self.cooldown = 0.0                  # wait after a failed probe (grows 1 -> 2 -> 3 s)
        self.next_probe = 0.0
        self.knee_t = 0.0
        self.ach_hist = deque()              # (time, achieved) for the recent peak
        self.cuts = deque()                  # (time, delay before, limit before) of recent cuts
        self.no_cut_until = 0.0
        self.jump_t = -1e9                   # when the burst check last jumped the limit up
        self.slow_check = None               # {"t", "before", "tid"}: a "line slower" cut waiting for its check

    def tx_bytes(self):
        if RUNNER.remote:                    # split mode: the counter lives on the router
            return int(RUNNER.read(f"/sys/class/net/{self.dev}/statistics/tx_bytes", timeout=1.0))
        try:
            with open(f"/sys/class/net/{self.dev}/statistics/tx_bytes") as f:
                return int(f.read())
        except OSError:                      # /sys not mounted for this network namespace: same counter via /proc
            with open("/proc/net/dev") as f:
                for line in f:
                    name, _, rest = line.partition(":")
                    if name.strip() == self.dev:
                        return int(rest.split()[8])
            raise

    def set_rate(self, kbit, bound_max=None):
        hi = bound_max if bound_max is not None else self.max_kbit
        kbit = int(max(self.min_kbit, min(hi, kbit)))
        if abs(kbit - self.rate_kbit) / self.rate_kbit < MIN_CHANGE:
            return False
        ok, err = tc("qdisc", "change", "dev", self.dev, "root", "cake", "bandwidth", f"{kbit}kbit")
        if ok:
            self.rate_kbit = kbit
        return ok


class Controller:
    def __init__(self, a):
        self.a = a
        self.lock = threading.RLock()
        self.cfg = a.cfg
        self.lan = CFG.lan_networks(a.cfg)
        self.dirs = {
            "down": Direction("down", a.cfg["down_dev"], a.plan_down * 1000 * START_FRACTION,
                              a.plan_down * 1000 * CEILING_FRACTION, a.min_down * 1000),
            "up": Direction("up", a.cfg["up_dev"], a.plan_up * 1000 * START_FRACTION,
                            a.plan_up * 1000 * CEILING_FRACTION, a.min_up * 1000),
        }
        global RUNNER
        if a.cfg.get("exec"):
            RUNNER = RUN.from_config(a.cfg["exec"])
        self.marker = Marker(a.cfg["marker"], a.cfg["down_dev"], a.cfg["up_dev"], INTENT_LANE,
                             runner=RUNNER if RUNNER.remote else None)
        self.auto = []                       # flows protected automatically (rules)
        self.auto_pause_until = 0.0
        self.floor = None                    # bulk-floor guard state
        self.watch = None                    # live detector (FlowWatch) if enabled
        self.state_dir = a.state_dir
        os.makedirs(self.state_dir, exist_ok=True)
        self.policy = {"autorate": True}
        self.intent = None                   # {"hosts": [...], "expires": t}
        self.guard = None                    # (time, lane counters) for the running intent check
        self.pending = None                  # change being verified
        self.health = deque()                # (time, worst delay increase ms)
        self.rollback_times = deque()
        self.safe_until = 0.0
        self.samples = []                    # speed-checker replies
        self.trains = {}                     # train id -> [(index, arrival time)]
        self.train_est = deque(maxlen=6)     # (time, estimated download line speed kbit/s, burst id)
        self.train_asap = False              # ask for a burst now (to check a "line slower" cut)
        self.tid_sent = 0                    # id of the last burst requested
        self.last_reply = time.time()
        self.running = True
        os.makedirs(a.logdir, exist_ok=True)
        self.tick_log = open(os.path.join(a.logdir, "controller_ticks.jsonl"), "w")
        self.dec_log = open(os.path.join(a.logdir, "decisions.jsonl"), "w")
        self.metrics_log = open(os.path.join(a.logdir, "metrics.jsonl"), "w")
        self.decisions = deque(maxlen=20)
        self.receipts = deque(maxlen=100)    # dashboard feed: every decision that has a plain-English receipt
        hp = getattr(a, "history", None) or a.cfg.get("history")
        self.history = History(hp) if hp else None   # dashboard 10 min / 1 h / 1 day graphs
        self.t_start = time.time()
        # dashboard metrics (job 7): one point per second, last 10 minutes; see metrics_tick()
        self.metrics = deque(maxlen=600)
        self.p_sent = deque()                # (send time, probe id) of speed-checker packets, for probe loss
        self.p_got = set()                   # probe ids that came back
        self.rtt_acc = []                    # (reflector, round trip s) of speed-checker packets this second
        self.m_prev = None                   # previous second's counters

    # ---------------- logging ----------------
    def decide(self, event, detail, receipt=None):
        d = {"t": round(time.time(), 3), "event": event, "detail": detail}
        if receipt:
            d["receipt"] = receipt
        self.dec_log.write(json.dumps(d) + "\n"); self.dec_log.flush()
        self.decisions.append(d)
        if receipt:
            self.receipts.append(d)
            if getattr(self, "history", None):
                self.history.event(d["t"], event, receipt, self.cfg.get("name", ""))

    # ---------------- job 1: speed checker ----------------
    def start_probes(self):
        if self.cfg["probe"]["mode"] == "icmp":
            return self.start_icmp_probes()
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind((self.a.probe_src, 0))
        s.settimeout(0.2)
        enable_kernel_ts(s)

        def sender():
            seq, nxt, tid, next_train = 0, time.time(), 0, time.time() + 1.0
            while self.running:
                now = time.time()
                if now < nxt:
                    time.sleep(nxt - now)
                try:
                    s.sendto(HDR.pack(seq, time.time(), 0.0), (self.a.reflector, 9000))
                except OSError:
                    pass
                self.p_sent.append((time.time(), seq))   # deque.append is thread-safe: no lock, no delay
                seq += 1
                nxt += PROBE_EVERY_S
                if time.time() >= next_train or self.train_asap:
                    self.train_asap = False
                    tid += 1
                    self.tid_sent = tid
                    dn = self.dirs["down"]
                    next_train = time.time() + (TRAIN_EVERY_S if dn.rate_kbit < 0.7 * dn.max_kbit else TRAIN_EVERY_SLOW_S)
                    try:
                        s.sendto(f"TRAIN {TRAIN_PKTS} {TRAIN_SIZE} {tid}".encode(), (self.a.reflector, 9000))
                    except OSError:
                        pass

        def receiver():
            while self.running:
                try:
                    data, _, t = recv_ts(s, 2048)
                except socket.timeout:
                    continue
                if data[:4] == b"TRN1":
                    _, tid, idx, n = THDR.unpack_from(data)
                    with self.lock:
                        self.trains.setdefault(tid, []).append((idx, t, len(data), n))
                    continue
                seq, t_send, t_srv = HDR.unpack_from(data)
                with self.lock:
                    self.samples.append((t_srv - t_send, t - t_srv))
                    self.last_reply = t
                    self.p_got.add(seq)
                    self.rtt_acc.append(("srv", t - t_send))

        for f in (sender, receiver):
            threading.Thread(target=f, daemon=True).start()

    def start_icmp_probes(self):
        """Real-home speed checker: ICMP timestamp requests (type 13) to public reflectors.
        The reply carries the time the reflector received and sent it, so delay can be split
        into upload and download like in the lab. Reflector clocks are not in sync with ours,
        but that offset is constant: each reflector's lowest delay of the last 60 s is taken
        as its "normal" and only the rise above it is used. A reflector that ignores
        timestamp requests is pinged normally instead (round trip, split half and half).
        No speed bursts are possible here (public servers), so the controller climbs back by
        probing only; the delay checks work exactly as in the lab."""
        refl = list(self.cfg["probe"]["reflectors"])
        s = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
        s.settimeout(0.2)
        enable_kernel_ts(s)
        ident = os.getpid() & 0xFFFF
        sent = {}                             # seq -> (reflector, t_send, kind)
        base = {r: deque() for r in refl}     # reflector -> monotonic deque of (t, up, down) minima
        ts_ok = {r: None for r in refl}       # None = unknown, True = answers timestamps, False = echo only
        self.icmp_reflectors = ts_ok

        def csum(b):
            if len(b) % 2:
                b += b"\0"
            v = sum(struct.unpack(f"!{len(b) // 2}H", b))
            v = (v >> 16) + (v & 0xFFFF)
            v += v >> 16
            return (~v) & 0xFFFF

        def ms_of_day(t):
            return int((t % 86400) * 1000)

        def sender():
            seq, nxt, i = 0, time.time(), 0
            t_start = time.time()
            while self.running:
                now = time.time()
                if now < nxt:
                    time.sleep(nxt - now)
                r = refl[i % len(refl)]
                i += 1
                seq = (seq + 1) & 0xFFFF
                if ts_ok[r] is None and time.time() - t_start > 3.0:
                    ts_ok[r] = False          # no timestamp reply within 3 s: use normal ping
                t = time.time()
                if ts_ok[r] is False:
                    hdr = struct.pack("!BBHHHd", 8, 0, 0, ident, seq, t)
                    pkt = struct.pack("!BBHHHd", 8, 0, csum(hdr), ident, seq, t)
                    kind = "echo"
                else:
                    hdr = struct.pack("!BBHHHIII", 13, 0, 0, ident, seq, ms_of_day(t), 0, 0)
                    pkt = struct.pack("!BBHHHIII", 13, 0, csum(hdr), ident, seq, ms_of_day(t), 0, 0)
                    kind = "ts"
                sent[seq] = (r, t, kind)
                if len(sent) > 2000:
                    for k in list(sent)[:1000]:
                        sent.pop(k, None)
                try:
                    s.sendto(pkt, (r, 0))
                except OSError:
                    pass
                self.p_sent.append((t, seq))      # deque.append is thread-safe: no lock, no delay
                nxt += ICMP_EVERY_S

        def push_min(r, t, up, down):
            dq = base[r]
            while dq and dq[-1][1] + dq[-1][2] >= up + down:
                dq.pop()
            dq.append((t, up, down))
            while dq and dq[0][0] < t - ICMP_BASE_WINDOW_S:
                dq.popleft()
            return dq[0][1], dq[0][2]

        def receiver():
            while self.running:
                try:
                    data, addr, t = recv_ts(s, 2048)
                except socket.timeout:
                    continue
                except OSError:
                    continue
                ihl = (data[0] & 0x0F) * 4
                icmp = data[ihl:]
                if len(icmp) < 8:
                    continue
                typ, _, _, rid, rseq = struct.unpack_from("!BBHHH", icmp)
                if rid != ident or rseq not in sent or typ not in (0, 14):
                    continue
                r, t_send, kind = sent.pop(rseq)
                if typ == 14 and len(icmp) >= 20:
                    orig, recv, xmit = struct.unpack_from("!III", icmp, 8)
                    if (recv | xmit) & 0x80000000:
                        continue              # reflector says its clock is not standard: skip
                    ts_ok[r] = True
                    up = ((recv - orig + 43200000) % 86400000 - 43200000) / 1000
                    down = ((ms_of_day(t) - xmit + 43200000) % 86400000 - 43200000) / 1000
                elif typ == 0:
                    up = down = (t - t_send) / 2
                else:
                    continue
                b_up, b_down = push_min(r, t, up, down)
                with self.lock:
                    # (upload delay, download delay) above this reflector's normal, same shape as the lab probe
                    self.samples.append((up - b_up, down - b_down))
                    self.last_reply = t
                    self.p_got.add(rseq)
                    self.rtt_acc.append((r, t - t_send))

        for f in (sender, receiver):
            threading.Thread(target=f, daemon=True).start()

    # ---------------- job 2: traffic control ----------------
    def control(self, d, owds, now):
        if owds:
            owd = statistics.median(owds) * 1000
            d.hist.append((now, owd))
            while d.hist and d.hist[0][0] < now - BASELINE_WINDOW_S:
                d.hist.popleft()
            lowest = min(o for _, o in d.hist)
            if d.base_ms is None or lowest < d.base_ms:
                d.base_ms = lowest
            else:
                d.base_ms = min(lowest, d.base_ms + BASELINE_RISE_MS)
            d.delta_ms = owd - d.base_ms
        try:
            b = d.tx_bytes()
        except (OSError, ValueError) as e:   # split mode: router did not answer in time -> keep the limit, try next tick
            d.counter_misses = getattr(d, "counter_misses", 0) + 1
            if d.counter_misses in (1, 10, 100):
                self.decide("counter_unavailable", d.name, f"{d.dev} byte counter unavailable ({e}); limit unchanged")
            return
        achieved = 0.0 if d.prev_bytes is None else (b - d.prev_bytes) * 8 / 1000 / (now - d.prev_t)
        d.prev_bytes, d.prev_t = b, now
        load = achieved / d.rate_kbit
        d.ach_hist.append((now, achieved))
        while d.ach_hist and d.ach_hist[0][0] < now - PEAK_WINDOW_S:
            d.ach_hist.popleft()
        action = None
        if self.policy.get("autorate") and owds and now - self.t_start >= WARMUP_S:
            action = self.autorate(d, now, achieved, load)
        self.tick_log.write(json.dumps({
            "t": round(now, 3), "dir": d.name, "delta_ms": round(d.delta_ms, 2),
            "achieved_mbit": round(achieved / 1000, 2), "rate_mbit": round(d.rate_kbit / 1000, 2),
            "train_mbit": (round(self.line_estimate(now)[0] / 1000, 1) if d.name == "down" and self.line_estimate(now)[0]
                           else None),
            "action": action}) + "\n")
        if action:
            self.decide("autorate", f"{d.name}: {action}")

    def cut(self, d, now, new, line_slower=False):
        """Every speed cut goes through here, so useless cuts can be detected and undone.
        A cut because the line itself got slower starts a fresh count: the queue left in the ISP
        box takes a moment to drain, and 'restoring' the old limit then would be the worst move."""
        if line_slower:
            d.cuts.clear()
            return ("ok" if d.set_rate(new) else "nochange"), new
        while d.cuts and d.cuts[0][0] < now - USELESS_WINDOW_S:
            d.cuts.popleft()
        if len(d.cuts) >= USELESS_CUTS - 1 and d.delta_ms >= max(BLOAT_MS, 0.8 * d.cuts[0][1]):
            restore = d.cuts[0][2]
            d.cuts.clear()
            d.no_cut_until = now + CUT_PAUSE_S
            d.set_rate(restore, bound_max=max(d.max_kbit, restore))
            d.probe, d.knee_kbit = None, None
            return "useless", restore
        d.cuts.append((now, d.delta_ms, d.rate_kbit))
        return ("ok" if d.set_rate(new) else "nochange"), new

    def process_trains(self, now):
        """Turn finished bursts into a line-speed estimate: (packets - 1) x size / spread in time.
        Busy lines read low (other traffic squeezes in between), never high, so it is only
        used to go UP faster - the delay checks stay in charge of going down."""
        # a burst is finished when all its packets are in, or 0.3 s after its first packet (some lost)
        for tid in [k for k, v in self.trains.items()
                    if v and (len(v) >= v[0][3] or now - min(x[1] for x in v) > 0.3)]:
            pk = sorted(self.trains.pop(tid))
            if len(pk) < TRAIN_PKTS // 2:
                continue
            (i0, t0, sz, _), (i1, t1, _, _) = pk[0], pk[-1]
            if t1 - t0 <= 0 or i1 <= i0:
                continue
            kbit = (i1 - i0) * (sz + TRAIN_WIRE_EXTRA) * 8 / 1000 / (t1 - t0)
            if kbit > TRAIN_MAX_OF_PLAN * self.a.plan_down * 1000:
                continue                      # impossible reading (packets bunched up by the VM): ignore
            self.train_est.append((now, kbit, tid))

    def line_estimate(self, now, n=3):
        """(median of the last 3 bursts, the lower of the last 2, consistent?) - consistent means
        the last 3 agree within 10%, so a single odd reading can never move the limit."""
        v = [k for t, k, _ in self.train_est if now - t < 3.0][-n:]
        if not v:
            return None, None, False
        med = statistics.median(v)
        return med, (min(v[-2:]) if len(v) >= 2 else None), len(v) == n and (max(v) - min(v)) <= 0.10 * med

    def autorate(self, d, now, achieved, load):
        """Decide the speed limit for one direction. Returns a short note if it changed."""
        old = d.rate_kbit
        # (S) Check the last "line slower" cut against a fresh burst measurement (download only).
        if d.slow_check:
            note = self.check_slow_cut(d, now)
            if note:
                return note
            old = d.rate_kbit
        # (0) Download only: the burst check says the line is much faster than our limit
        #     (e.g. the ISP speed came back). Jump up at once instead of creeping up.
        if d.name == "down" and d.delta_ms < CLEAR_MS and load > 0.75 and now >= d.hold_until and old < d.max_kbit:
            est, recent_min, _ = self.line_estimate(now)
            if est and recent_min and recent_min > TRAIN_JUMP_RATIO * old and est > TRAIN_JUMP_RATIO * old:
                if d.set_rate(min(d.max_kbit, TRAIN_JUMP_TO * est)):
                    # Not a blind probe: the line was measured. A short delay bump while TCP fills the new
                    # limit must not undo it (that is what made the download fall back to ~10 Mbit/s in v5).
                    # If the jump was wrong, the delay checks below catch it and the burst check confirms.
                    d.probe = None
                    d.jump_t = now
                    d.knee_kbit, d.cooldown, d.step, d.no_cut_until = None, 0.0, PROBE_PAST_KNEE, 0.0
                    return (f"line looks faster (bursts measure {est/1000:.0f} Mbit/s): "
                            f"jump {old/1000:.1f} -> {d.rate_kbit/1000:.1f} Mbit/s")
        if d.knee_kbit is not None and now - d.knee_t > KNEE_MEMORY_S:
            d.knee_kbit = None
        if now < d.no_cut_until:
            # Cutting did not help a moment ago: hold the limit, keep probing up only (same ceiling as below).
            hi = self.probe_ceiling(d, now)
            if d.delta_ms < CLEAR_MS and load > 0.75 and now >= d.next_probe and old < hi * (1 - MIN_CHANGE):
                if d.set_rate(min(hi, old * 1.05)):
                    d.next_probe = now + 1.0
                    return f"(cuts paused) probe up 5% to {d.rate_kbit/1000:.1f} Mbit/s"
            return None
        peak = max(a for _, a in d.ach_hist) if d.ach_hist else achieved
        # (a) Was the last upward probe too much? Undo it at once (small, quick bump).
        if d.probe:
            filled = now - d.probe["t"] >= TICK_S * 0.9 and d.delta_ms < CLEAR_MS and load >= PROBE_OK_FILL
            if now - d.probe["t"] <= PROBE_WATCH_S and not filled:
                line_dropped = d.delta_ms > BLOAT_MS and load < 0.9
                if d.delta_ms > MILD_MS and not line_dropped:
                    self.set_knee(d, old, now, keep_higher=False)   # direct evidence: this probe was too fast
                    d.set_rate(d.probe["from"] * PROBE_UNDO)
                    d.probe, d.step = None, PROBE_FIRST
                    d.cooldown = min(COOLDOWN_MAX_S, max(1.0, d.cooldown * 2))
                    d.next_probe = now + d.cooldown
                    d.hold_until = now + HOLD_MILD_S
                    return (f"probe too fast: back to {d.rate_kbit/1000:.1f} Mbit/s "
                            f"(delay +{d.delta_ms:.0f} ms; next probe in {d.cooldown:.1f} s)")
                if not line_dropped:
                    return None                       # still watching this probe
            else:
                d.probe = None                        # probe worked
                if d.knee_kbit and d.rate_kbit > d.knee_kbit:
                    d.knee_kbit, d.cooldown = None, 0.0   # line is faster than we thought:
                    d.step = max(d.step, PROBE_PAST_KNEE)  # climb fast
        # (b) Big queue: the line got slower (or we are far too fast).
        if d.delta_ms > BLOAT_MS:
            # "Line got slower" = delay is up AND throughput really fell (not just low demand).
            line_slower = (achieved > MIN_FLOW_KBIT and load < 0.95 and achieved < DROP_FROM_PEAK * peak
                           and STEP_DOWN * achieved < 0.97 * old and peak >= SLOWER_NEEDS_BUSY * old)
            # A jump that the line cannot carry: delay high and far less gets through than the new limit.
            line_slower = line_slower or (now - d.jump_t < JUMP_VERIFY_S and
                                          MIN_FLOW_KBIT < achieved < JUMP_WRONG_FILL * old)
            recent_cut = d.last_cut and now < d.last_cut[0] + DRAIN_WAIT_MAX_S
            if line_slower:
                # the line carries less than our limit: it got slower. Act at once
                # (no waiting) and jump straight to 80% of what really gets through.
                new, why = max(STEP_DOWN * achieved, SLOWER_MAX_CUT * old), "line slower: cut to 80% of real throughput"
                if new > STEP_DOWN * achieved:
                    why = "line slower: cut by half (step limit; 80% of real throughput would be lower)"
                if d.name == "down":
                    self.train_est.clear()    # burst readings from before the drop are no longer valid
            elif recent_cut and load >= PROBE_OK_FILL:
                # Just after a cut we are the bottleneck (traffic fills our limit), so the
                # queue left upstream should be draining. Check once, 0.4 s later: if the
                # delay has not fallen, our cut was not deep enough - cut 15% more.
                t_cut, delta_cut, extra_done = d.last_cut
                if not extra_done and now - t_cut >= DRAIN_CHECK_S and d.delta_ms >= 0.9 * delta_cut:
                    d.last_cut = (t_cut, delta_cut, True)
                    res, _ = self.cut(d, now, old * DRAIN_CUT)
                    if res == "useless":
                        return self.useless_note(d)
                    if res == "ok":
                        return (f"queue not draining: cut 15% more ({old/1000:.1f} -> {d.rate_kbit/1000:.1f} Mbit/s, "
                                f"delay +{d.delta_ms:.0f} ms)")
                return None
            elif now < d.hold_until or load < BUSY_LOAD:
                return None                   # not our queue (we are not filling our limit)
            else:
                new, why = BACK_OFF * old, "queue building: back off 10%"
            d.probe, d.step = None, PROBE_FIRST
            # after a real speed drop the old knee is meaningless; otherwise keep the higher one (no ratchet down)
            self.set_knee(d, max(achieved, d.min_kbit), now, keep_higher=not line_slower)
            d.last_cut, d.hold_until = (now, d.delta_ms, False), now + HOLD_S
            res, _ = self.cut(d, now, new, line_slower=line_slower)
            if res == "useless":
                return self.useless_note(d)
            if line_slower and d.name == "down" and res == "ok":
                # Safety first: the cut is already done. Now check it: ask for a burst right away.
                d.slow_check = {"t": now, "before": old, "tid": self.tid_sent}
                self.train_asap = True
            if res == "ok":
                return f"{why} ({old/1000:.1f} -> {d.rate_kbit/1000:.1f} Mbit/s, delay +{d.delta_ms:.0f} ms)"
            return None
        # (c) Small queue: ease off a little.
        if d.delta_ms > MILD_MS and now >= d.hold_until and load >= BUSY_LOAD:
            self.set_knee(d, old, now)
            d.step = PROBE_FIRST
            d.hold_until = now + HOLD_MILD_S
            if d.set_rate(old * BACK_OFF_MILD):
                return f"small queue: ease off 3% ({old/1000:.1f} -> {d.rate_kbit/1000:.1f} Mbit/s)"
            return None
        # (d) Line clear and our limit is being used: probe upwards (never above the measured line speed,
        #     and not past the speed where a queue recently started).
        hi = self.probe_ceiling(d, now)
        if (d.delta_ms < CLEAR_MS and load > 0.75 and now >= d.hold_until and now >= d.next_probe
                and old < hi * (1 - MIN_CHANGE)):
            near = d.knee_kbit is not None and old >= NEAR_KNEE * d.knee_kbit
            step = PROBE_NEAR if near else d.step
            if d.set_rate(min(hi, old * (1 + step))):
                d.probe = {"t": now, "from": old}
                if not near:
                    d.step = min(PROBE_MAX, d.step * PROBE_GROWTH)
                return f"line clear and busy: probe up {step*100:.1f}% to {d.rate_kbit/1000:.1f} Mbit/s"
        return None

    def check_slow_cut(self, d, now):
        """A big "line slower" cut is checked like every other change: with a burst sent AFTER the cut.
        Bursts can read low on a busy line but never high, so a high reading is real evidence that the
        line did not slow down (e.g. the TVs finished their chunks and the delay bump was their burst)."""
        c = d.slow_check
        fresh = [k for t, k, tid in self.train_est if tid > c["tid"]]
        est = fresh[-1] if fresh else None
        if est is not None and est < SLOW_CONFIRM * c["before"]:
            d.slow_check = None
            self.decide("cut_confirmed", f"{d.name}: line measures {est/1000:.1f} Mbit/s after the cut")
            return None
        if est is not None:
            # The line still measures fast. Undo as soon as the delay is back to normal
            # (while the hiccup lasts, the lower limit is the safe choice).
            if d.delta_ms < BLOAT_MS:
                d.slow_check = None
                back = min(c["before"], (1 - PROBE_HEADROOM) * est)
                cut_to = d.rate_kbit
                d.set_rate(back)
                d.knee_kbit, d.last_cut, d.probe = None, None, None
                d.hold_until = now + HOLD_MILD_S
                clock = time.strftime("%H:%M:%S")
                receipt = (f"{clock} {d.name}: speed check after cut -> line still measures {est/1000:.0f} Mbit/s "
                           f"(delay +{d.delta_ms:.0f} ms): not a slower line, cut undone "
                           f"({cut_to/1000:.1f} -> {d.rate_kbit/1000:.1f} Mbit/s) after {now - c['t']:.1f} s")
                self.decide("cut_undone", d.name, receipt)
                return f"cut undone: line still measures {est/1000:.0f} Mbit/s -> {d.rate_kbit/1000:.1f} Mbit/s"
        if now - c["t"] > SLOW_CHECK_MAX_S:
            d.slow_check = None                # no clear answer in time: keep the safe (lower) limit
            self.decide("cut_kept", f"{d.name}: no clear speed check within {SLOW_CHECK_MAX_S:.1f} s, safe lower limit kept")
        return None

    def set_knee(self, d, kbit, now, keep_higher=True):
        """Remember the speed where a queue started. A short burst of traffic can start a small queue
        below the real line speed, so a fresh, higher knee is kept: the ceiling never ratchets down."""
        if keep_higher and d.knee_kbit is not None and now - d.knee_t <= KNEE_MEMORY_S and d.knee_kbit > kbit:
            d.knee_t = now
            return
        d.knee_kbit, d.knee_t = kbit, now

    def probe_ceiling(self, d, now):
        """Highest limit an upward probe may try: the plan ceiling, the measured line speed minus
        headroom (download), and just below the speed where a queue last started (if remembered)."""
        hi = d.max_kbit
        if d.name == "down":
            # Median of the last 3 line-speed readings from the last 5 s (needs 2+). Readings come every
            # 2 s at full speed, so the old rule (3 readings within 3 s, all within 10%) almost never held:
            # probes then climbed to 99% of the plan and the limit hunted (queue -> ease off -> probe).
            v = [k for t, k, _ in self.train_est if now - t < CEIL_WINDOW_S][-3:]
            if len(v) >= 2:
                hi = min(hi, statistics.median(v) * (1 - PROBE_HEADROOM))
        if d.knee_kbit is not None:
            hi = min(hi, max(d.min_kbit, KNEE_CEILING * d.knee_kbit))
        return hi

    def useless_note(self, d):
        clock = time.strftime("%H:%M:%S")
        receipt = (f"{clock} {d.name}: {USELESS_CUTS} cuts in {USELESS_WINDOW_S:.0f} s did not lower the delay "
                   f"(queue caused by traffic we cannot slow down) -> limit restored to {d.rate_kbit/1000:.1f} Mbit/s, "
                   f"cuts paused {CUT_PAUSE_S:.0f} s")
        self.decide("useless_cuts", d.name, receipt)
        return receipt

    # ---------------- job 3: intent ----------------
    def intent_filters(self, hosts, add):
        """Real-time (UDP) traffic of the given devices -> CAKE's Video lane.
        Only addresses and the protocol number are read (header fields), never payload.
        Downloads and file sync (TCP) from the same device stay in the normal lane."""
        rules = [{"host": h, "proto": 17, "port": None} for h in hosts] if add else []
        ok, _ = self.marker.set_group("intent", rules)
        return ok

    def cake_tins(self, dev):
        r = RUNNER.run(["tc", "-s", "-j", "qdisc", "show", "dev", dev], timeout=1.0)
        try:
            for q in json.loads(r.out):
                if q.get("kind") == "cake":
                    return q["tins"]
        except ValueError:
            pass
        return None

    def lane_counters(self):
        """CAKE's own counters for the intent lane, both directions: (sent packets, drops)."""
        sent = drops = 0
        found = False
        for d in self.dirs.values():
            try:
                tin = (self.cake_tins(d.dev) or [])[INTENT_TIN]
                sent += tin["sent_packets"]; drops += tin["drops"]; found = True
            except (KeyError, IndexError):
                pass
        return (sent, drops) if found else None

    def priority_on(self):
        return bool(self.intent or self.auto)

    def drop_priority(self, now, why, receipt):
        """Guards call this: every priority (user intent and automatic) off, back to fair sharing."""
        self.marker.set_group("intent", [])
        self.marker.set_group("auto", [])
        self.intent, self.auto = None, []
        self.auto_pause_until = now + AUTO_PAUSE_S
        self.decide("rollback", why, receipt)

    # ---------------- job 5: detector + automatic protection ----------------
    def rule_txt(self, r):
        proto = {17: "udp", 6: "tcp"}.get(r.get("proto"), "any")
        return f"{r['host']} {proto}:{r['port']}" if r.get("port") else f"{r['host']} {proto}"

    def auto_protect(self, now):
        if not self.watch or not self.cfg["detect"].get("auto_protect") or self.pending or now < self.auto_pause_until:
            return
        if now < self.safe_until:
            return
        want = self.watch.protect_candidates(AUTO_MIN_CONF, AUTO_MAX_FLOWS)
        if self.intent:                       # the user's own request already covers these devices
            want = [r for r in want if r["host"] not in self.intent["hosts"]]
        key = lambda r: (r["host"], r["proto"], r["port"])
        have = {key(r) for r in self.auto}
        live = {(r["host"], r["proto"], r["port"]) for r in want}
        # flows that ended (detector no longer sees them): remove quietly, removing priority is always safe
        gone = [r for r in self.auto if key(r) not in live and not self.watch_has(r)]
        if gone:
            self.auto = [r for r in self.auto if r not in gone]
            self.marker.set_group("auto", self.auto)
            self.decide("auto_release", ", ".join(self.rule_txt(r) for r in gone) + " ended")
        new = [r for r in want if key(r) not in have]
        if not new:
            return
        rules = self.auto + [{"host": r["host"], "proto": r["proto"], "port": r["port"]} for r in new]
        why = ", ".join(f"{self.rule_txt(r)} looks like {r['label']}"
                        + (" (user said so)" if r["corrected"] else f" (confidence {r['conf']:.2f})") for r in new)
        def apply():
            ok, err = self.marker.set_group("auto", rules)
            if ok:
                self.auto = rules
            return ok, err
        self.propose("detector", f"auto-protect {why}", apply)

    def watch_has(self, r):
        with self.watch.lock:
            return any(k[1] == r["host"] and k[2] == r["port"] and (17 if k[0] == "udp" else 6) == r["proto"]
                       for k in self.watch.flows)

    # ---------------- job 6: bulk floor ----------------
    def floor_guard(self, now):
        """While any priority is on, everyone else must keep >= FLOOR_SHARE of the speed limit
        whenever they have data waiting. Measured from CAKE's own per-lane counters, once a second."""
        if not self.priority_on():
            self.floor = None
            return
        if self.floor and now < self.floor["t"] + 1.0:
            return
        cur = {}
        for name, d in self.dirs.items():
            tins = self.cake_tins(d.dev)
            if not tins:
                return
            other = [t for i, t in enumerate(tins) if i != INTENT_TIN]
            cur[name] = (sum(t["sent_bytes"] for t in other), sum(t.get("backlog_bytes", 0) for t in other),
                         tins[INTENT_TIN]["sent_bytes"])
        if not self.floor:
            self.floor = {"t": now, "cur": cur, "bad": {k: 0 for k in cur}}
            return
        dt = now - self.floor["t"]
        worst = None
        for name, (b_other, backlog, b_prio) in cur.items():
            d = self.dirs[name]
            o_kbit = (b_other - self.floor["cur"][name][0]) * 8 / 1000 / dt
            p_kbit = (b_prio - self.floor["cur"][name][2]) * 8 / 1000 / dt
            squeezed = backlog > 0 and p_kbit > 0.25 * d.rate_kbit and o_kbit < FLOOR_SHARE * d.rate_kbit
            self.floor["bad"][name] = self.floor["bad"][name] + 1 if squeezed else 0
            if self.floor["bad"][name] >= FLOOR_BAD_S:
                worst = (name, o_kbit, p_kbit, d.rate_kbit)
        self.floor["t"], self.floor["cur"] = now, cur
        if worst:
            name, o, p, rate = worst
            who = ", ".join(([f"prioritise {', '.join(self.intent['hosts'])}"] if self.intent else [])
                            + [f"auto {self.rule_txt(r)}" for r in self.auto])
            clock = time.strftime("%H:%M:%S", time.localtime(now))
            self.drop_priority(now, f"bulk floor: {who}",
                               f"{clock} bulk-floor guard ({name}): '{who}' left everyone else {o/1000:.1f} Mbit/s "
                               f"(< {FLOOR_SHARE*100:.0f}% of {rate/1000:.1f}) for {FLOOR_BAD_S} s while priority used "
                               f"{p/1000:.1f} -> SWITCHED OFF (back to fair sharing)")

    # ---------------- job 4: self-checker ----------------
    def snapshot(self):
        return {"policy": dict(self.policy), "intent": self.intent, "auto": list(self.auto),
                "rates": {k: d.rate_kbit for k, d in self.dirs.items()}}

    def restore(self, snap):
        if self.intent and not snap["intent"]:
            self.intent_filters(self.intent["hosts"], add=False)
        if self.auto != snap["auto"]:
            self.marker.set_group("auto", snap["auto"])
            if len(snap["auto"]) < len(self.auto):
                self.auto_pause_until = time.time() + AUTO_PAUSE_S   # do not retry the same guess at once
        self.policy, self.intent, self.auto = snap["policy"], snap["intent"], list(snap["auto"])
        for k, d in self.dirs.items():
            hi = max(d.max_kbit, snap["rates"][k])
            d.set_rate(snap["rates"][k], bound_max=hi)

    def typical(self, t_from, t_to):
        """Median 'delay above normal' in a time window (robust to single spikes)."""
        v = [h for t, h in self.health if t_from <= t < t_to]
        return statistics.median(v) if v else 0.0

    def propose(self, who, desc, apply_fn):
        """Every change goes through here: snapshot -> apply -> verify -> keep or undo."""
        now = time.time()
        if now < self.safe_until:
            return 409, {"error": "SAFE MODE: too many bad changes recently; try again later"}
        if self.pending:
            return 409, {"error": "another change is still being checked"}
        snap = self.snapshot()
        ok, msg = apply_fn()
        if not ok:
            self.restore(snap)
            self.decide("apply_failed", f"{who}: {desc}: {msg}")
            return 400, {"error": msg}
        before = self.typical(now - VERIFY_S, now)
        self.pending = {"who": who, "desc": desc, "snap": snap, "t": now, "before": before,
                        "lane": self.lane_counters()}
        self.decide("apply", f"{who}: {desc} (checking for {VERIFY_S:.0f} s; extra delay before = {before:.1f} ms)")
        return 200, {"status": "applied, verifying", "extra_delay_before_ms": round(before, 1)}

    def verify(self, now):
        p = self.pending
        if not p:
            return
        # An idle line cannot show whether a change hurts (in the VM idle delay is also noisy),
        # so the delay test only counts if the line was at least half used while checking.
        if not p.get("busy") and any(d.ach_hist and d.ach_hist[-1][1] >= VERIFY_BUSY_LOAD * d.rate_kbit
                                     for d in self.dirs.values()):
            p["busy"] = True
        busy = p.get("busy", False)
        recent = [h for t, h in self.health if t >= now - 1.0 + 1e-6]
        fast_abort = busy and len(recent) >= 5 and min(recent) > p["before"] + FAST_ABORT_MS
        if now < p["t"] + VERIFY_S and not fast_abort:
            return
        after = self.typical(p["t"] + 0.5, now + 1)
        worse = busy and after > p["before"] + ROLLBACK_MARGIN_MS and after > BLOAT_MS
        # Loss check: did CAKE start dropping the prioritised traffic?
        loss, lane_now = None, self.lane_counters()
        if p["lane"] and lane_now:
            sent, drops = lane_now[0] - p["lane"][0], lane_now[1] - p["lane"][1]
            if sent + drops >= 50:
                loss = 100 * drops / (sent + drops)
        lossy = loss is not None and loss > LOSS_LIMIT_PCT
        loss_txt = f", priority-lane loss {loss:.1f}%" if loss is not None else ""
        if not busy:
            loss_txt += " (line idle: delay not judged, guard keeps watching)"
        clock = time.strftime("%H:%M:%S", time.localtime(p["t"]))
        if worse or fast_abort or lossy:
            self.restore(p["snap"])
            took = now - p["t"]
            receipt = (f"{clock} {p['who']} change '{p['desc']}' -> extra delay "
                       f"{p['before']:.0f} -> {after:.0f} ms{loss_txt} -> ROLLED BACK after {took:.1f} s")
            self.decide("rollback", p["desc"], receipt)
            self.rollback_times.append(now)
            while self.rollback_times and self.rollback_times[0] < now - 60:
                self.rollback_times.popleft()
            if len(self.rollback_times) >= SAFE_MODE_ROLLBACKS:
                self.safe_until = now + 60
                self.decide("safe_mode", "3 rollbacks in 60 s: rejecting changes for 60 s")
        else:
            receipt = (f"{clock} {p['who']} change '{p['desc']}' -> extra delay "
                       f"{p['before']:.0f} -> {after:.0f} ms{loss_txt} -> KEPT")
            self.decide("commit", p["desc"], receipt)
        self.pending = None

    def intent_guard(self, now, every_s=5.0):
        """While an intent is on, check it every 5 s: if CAKE drops more than 10% of the
        prioritised traffic in one check, or more than 2% in two checks in a row, the intent
        is switched off and a receipt is written. (One short burst of loss is tolerated.)"""
        if not self.priority_on() or self.pending:
            self.guard = None
            return
        if self.guard is None:
            self.guard = (now, self.lane_counters())
            self.guard_strikes = 0
            return
        if now < self.guard[0] + every_s:
            return
        prev, cur = self.guard[1], self.lane_counters()
        self.guard = (now, cur)
        if not prev or not cur:
            return
        sent, drops = cur[0] - prev[0], cur[1] - prev[1]
        if sent + drops < 50:
            return
        loss = 100 * drops / (sent + drops)
        self.guard_strikes = self.guard_strikes + 1 if loss > GUARD_SOFT_PCT else 0
        if loss > GUARD_HARD_PCT or self.guard_strikes >= 2:
            hosts = ", ".join(([f"prioritise {', '.join(self.intent['hosts'])}"] if self.intent else [])
                              + [f"auto {self.rule_txt(r)}" for r in self.auto])
            clock = time.strftime("%H:%M:%S", time.localtime(now))
            self.drop_priority(now, f"intent guard: {hosts}",
                               f"{clock} intent guard: '{hosts}' -> priority-lane loss {loss:.1f}% "
                               f"-> SWITCHED OFF (back to normal fair sharing)")

    # ---------------- API handlers ----------------
    def api_policy(self, body):
        who = str(body.get("who", "operator"))[:32]
        def apply():
            if body.get("autorate") is False:
                self.policy = {"autorate": False}
                for k in ("down", "up"):
                    v = body.get(f"{k}_mbit")
                    if v is not None:
                        d = self.dirs[k]
                        if not d.set_rate(float(v) * 1000, bound_max=d.max_kbit * 1.6):
                            if abs(float(v) * 1000 - d.rate_kbit) / d.rate_kbit >= MIN_CHANGE:
                                return False, "tc failed"
                return True, ""
            self.policy = {"autorate": True}
            return True, ""
        desc = "autorate on" if body.get("autorate", True) else (
            "fixed speed " + ", ".join(f"{k} {body[k + '_mbit']} Mbit/s" for k in ("down", "up") if k + "_mbit" in body))
        return self.propose(who, desc, apply)

    def api_experiment(self, body):
        """A/B experiments on a real router (tools/real_ab.py). NOT a user feature and NOT self-checked: an
        experiment needs each setting to stay put for the whole phase, so it is logged as an experiment instead.
          none  - CAKE removed from both directions (the router's normal queues), autorate off; still measuring
          fixed - CAKE at fixed down_mbit / up_mbit, autorate off
          auto  - CAKE back at 95% of the plan, VeriQoS adapting (normal operation)"""
        mode = body.get("mode")
        if mode not in ("none", "fixed", "auto"):
            return 400, {"error": "mode must be none, fixed or auto"}
        if self.pending:
            return 409, {"error": "a change is still being checked; try again in a few seconds"}
        if self.intent:
            self.intent_filters(self.intent["hosts"], add=False)
            self.intent = None
        opts = {"down": self.cfg["cake_down_opts"], "up": self.cfg["cake_up_opts"]}
        errs = []
        if mode == "none":
            for k, d in self.dirs.items():
                ok, err = tc("qdisc", "del", "dev", d.dev, "root")
                if not ok and "No such file" not in err and "Cannot delete qdisc with handle of zero" not in err:
                    errs.append(f"{d.dev}: {err}")
            self.policy = {"autorate": False, "experiment": "none"}
        else:
            for k, d in self.dirs.items():
                if mode == "fixed":
                    want = float(body.get(f"{k}_mbit") or 0) * 1000
                    if want <= 0:
                        return 400, {"error": f"fixed needs {k}_mbit"}
                else:
                    want = d.max_kbit / CEILING_FRACTION * START_FRACTION
                d.rate_kbit = int(max(d.min_kbit, want if mode == "fixed" else min(d.max_kbit, want)))
                ok, err = tc("qdisc", "replace", "dev", d.dev, "root", "handle", "1:", "cake", "bandwidth",
                             f"{d.rate_kbit}kbit", *opts[k].split())
                if not ok:
                    errs.append(f"{d.dev}: {err}")
                d.probe, d.knee_kbit, d.no_cut_until, d.cuts, d.slow_check = None, None, 0.0, deque(), None
            self.policy = {"autorate": mode == "auto", "experiment": mode}
            if self.cfg["marker"] == "tc":
                self.intent_filters([], add=False)
        rates = {k: round(d.rate_kbit / 1000, 2) for k, d in self.dirs.items()}
        desc = {"none": "CAKE OFF (router's normal queues)", "fixed": f"fixed CAKE {rates['down']}/{rates['up']} Mbit/s",
                "auto": f"VeriQoS auto from {rates['down']}/{rates['up']} Mbit/s"}[mode]
        self.decide("experiment", mode, f"{time.strftime('%H:%M:%S')} EXPERIMENT phase: {desc} (not self-checked)"
                    + (f" ERRORS: {'; '.join(errs)}" if errs else ""))
        return (500 if errs else 200), {"mode": mode, "rates_mbit": rates, "errors": errs}

    def api_intent(self, body):
        try:
            hosts = [str(ipaddress.ip_address(h)) for h in body.get("hosts", [])]
            minutes = float(body.get("minutes", 60))
        except ValueError as e:
            return 400, {"error": str(e)}
        if not hosts:
            return 400, {"error": "give at least one device address"}
        if not 0 < minutes <= MAX_INTENT_MIN:
            return 400, {"error": f"minutes must be between 1 and {MAX_INTENT_MIN}"}
        if any(not any(ipaddress.ip_address(h) in n for n in self.lan) for h in hosts):
            return 400, {"error": "only devices inside the home network can be prioritised"}
        if self.intent:
            return 409, {"error": "one intent at a time; cancel the current one first"}
        def apply():
            if not self.intent_filters(hosts, add=True):
                self.intent_filters(hosts, add=False)
                return False, "could not add priority-lane filter"
            self.intent = {"hosts": hosts, "expires": time.time() + minutes * 60}
            return True, ""
        return self.propose(str(body.get("who", "user"))[:32],
                            f"prioritise {', '.join(hosts)} for {minutes:g} min", apply)

    def api_cancel_intent(self):
        if not self.intent:
            return 404, {"error": "no active intent"}
        self.intent_filters(self.intent["hosts"], add=False)
        self.decide("intent_cancelled", ", ".join(self.intent["hosts"]))
        self.intent = None
        return 200, {"status": "cancelled"}

    def api_status(self):
        now = time.time()
        return 200, {
            "speed_limits_mbit": {k: round(d.rate_kbit / 1000, 2) for k, d in self.dirs.items()},
            "delay_above_normal_ms": {k: round(d.delta_ms, 1) for k, d in self.dirs.items()},
            "policy": self.policy,
            "intent": None if not self.intent else {
                "hosts": self.intent["hosts"],
                "minutes_left": round((self.intent["expires"] - now) / 60, 1)},
            "auto_protected": [self.rule_txt(r) for r in self.auto],
            "checking_change": self.pending["desc"] if self.pending else None,
            "safe_mode": now < self.safe_until,
            "detector": (None if not self.watch else
                         {"devices": self.watch.devices(), "error": self.watch.error,
                          "auto_protect": bool(self.cfg["detect"].get("auto_protect"))}),
            "recent_decisions": list(self.decisions)[-8:]}

    def api_flows(self):
        if not self.watch:
            return 404, {"error": "detector is off (config: detect.enabled)"}
        return 200, {"flows": self.watch.snapshot(), "corrections": self.watch.overrides,
                     "note": "header fields only (sizes, timing, direction, protocol); no payload is read"}

    def api_correct(self, body):
        if not self.watch:
            return 404, {"error": "detector is off (config: detect.enabled)"}
        target, label = str(body.get("target", "")), str(body.get("label", ""))
        ok, err = self.watch.correct(target, label)
        if not ok:
            return 400, {"error": err}
        self.decide("user_correction", f"{target} -> {label}",
                    f"{time.strftime('%H:%M:%S')} user correction: {target} is '{label}' (wins over the detector)")
        return 200, {"status": "saved", "corrections": self.watch.overrides}

    def heartbeat(self, now):
        """The watchdog (watchdog.py) reads this. If it stops changing, the router goes to a safe fixed setting."""
        if now - getattr(self, "_hb_t", 0) < HEARTBEAT_EVERY_S:
            return
        self._hb_t = now
        tmp = os.path.join(self.state_dir, "heartbeat.tmp")
        with open(tmp, "w") as f:
            json.dump({"t": now, "pid": os.getpid(),
                       "rates_kbit": {k: d.rate_kbit for k, d in self.dirs.items()},
                       "devs": {k: d.dev for k, d in self.dirs.items()}}, f)
        os.replace(tmp, os.path.join(self.state_dir, "heartbeat.json"))

    def log_flows(self):
        if self.watch and self.watch.windows_done != getattr(self, "_flows_logged", 0):
            self._flows_logged = self.watch.windows_done
            self.flow_log.write(json.dumps({"t": round(time.time(), 3), "flows": self.watch.snapshot()}) + "\n")
            self.flow_log.flush()

    # ---------------- job 7: dashboard metrics ----------------
    def metrics_tick(self, now):
        """Once a second: the six numbers the brief asks the dashboard to show (latency, jitter, loss,
        throughput, queue depth, fairness), plus the speed limits and an estimated call-quality score.
        Read-only: nothing here changes a setting. Also written to metrics.jsonl for the reports."""
        if self.m_prev and now - self.m_prev["t"] < 1.0:
            return
        # probe loss: speed-checker packets sent 2-3 s ago (they had 2 s to come back)
        while self.p_sent and self.p_sent[0][0] < now - 3.0:
            self.p_got.discard(self.p_sent.popleft()[1])
        sent = got = 0
        for t, k in list(self.p_sent):
            if t >= now - 2.0:
                break
            sent += 1
            got += k in self.p_got
        loss = round(100 * (sent - got) / sent, 1) if sent >= 5 else None
        acc, self.rtt_acc = self.rtt_acc, []
        groups = defaultdict(list)
        for r, rt in acc:
            groups[r].append(rt)
        rtt = statistics.median(rt for _, rt in acc) * 1000 if acc else None
        jit = jitter_ms(groups)
        # Rule: a value that could not be observed is None (shown as "–"), never a made-up 0.
        cur = {"t": now, "bytes": {}, "cake": {}}
        for k, d in self.dirs.items():
            try:
                cur["bytes"][k] = d.tx_bytes()
            except OSError:
                cur["bytes"][k] = None
            tins = self.cake_tins(d.dev)
            cur["cake"][k] = None if not tins else (
                sum(t.get("sent_packets", 0) for t in tins), sum(t.get("drops", 0) for t in tins),
                sum(t.get("backlog_bytes", 0) for t in tins))
        p = {"t": round(now, 2),
             "rtt_ms": round(rtt, 1) if rtt is not None else None,
             "jitter_ms": round(jit, 2) if jit is not None else None,
             "probe_loss_pct": loss,
             "added_ms": {k: round(d.delta_ms, 1) for k, d in self.dirs.items()},
             "limit_mbit": {k: (None if getattr(self, "policy", {}).get("experiment") == "none" else round(d.rate_kbit / 1000, 2))
                            for k, d in self.dirs.items()},
             "experiment": getattr(self, "policy", {}).get("experiment"),
             "mbit": {}, "queue_ms": {}, "cake_drop_pct": {}}
        prev = self.m_prev
        for k, d in self.dirs.items():
            c = cur["cake"][k]
            p["queue_ms"][k] = round(c[2] * 8 / max(d.rate_kbit, 1), 1) if c else None   # bytes waiting / limit
            p["mbit"][k] = p["cake_drop_pct"][k] = None
            if not prev:
                continue
            dt = now - prev["t"]
            if prev["bytes"].get(k) is not None and cur["bytes"][k] is not None:
                p["mbit"][k] = round((cur["bytes"][k] - prev["bytes"][k]) * 8 / 1e6 / dt, 2)
            pc = prev["cake"].get(k)
            if c and pc:
                ds, dd = c[0] - pc[0], c[1] - pc[1]
                if ds + dd > 0:                # no packets this second: drop rate is unknown, not 0%
                    p["cake_drop_pct"][k] = round(100 * dd / (ds + dd), 2)
        # Fairness, OBSERVED only (the dashboard cannot know who would like more): among home devices whose
        # flows the detector labels as downloads in the last 10 s. A device whose download stalled this window
        # counts as 0 Mbit/s, so a starved device shows up instead of disappearing. Experiments use the known
        # offered load instead (make_report). Calls/games use little on purpose and are not counted.
        if self.watch:
            per = defaultdict(float)
            for f in self.watch.snapshot():
                if f["label"] == "bulk":
                    fresh = f.get("age_s", 0.0) <= FAIR_FRESH_S
                    per[f["home"]] += f["kbit_s"] if fresh else 0.0
            vals = list(per.values())
            p["bulk_devices"] = len(vals)
            fj = jain(vals)
            p["fairness"] = round(fj, 3) if fj is not None else None
            p["slowest_bulk_mbit"] = round(min(vals) / 1000, 2) if len(vals) >= 2 else None
        if rtt is not None and jit is not None and loss is not None:
            p["mos"] = round(mos_estimate(rtt, jit, loss), 2)
        else:
            p["mos"] = None                    # not enough measured to estimate
        self.metrics.append(p)
        if getattr(self, "history", None):
            self.history.record(p, self.cfg.get("name", ""))
        self.m_prev = cur
        self.metrics_log.write(json.dumps(p) + "\n")
        self.metrics_log.flush()

    def api_metrics(self, since):
        return 200, {"points": [p for p in self.metrics if p["t"] > since],
                     "note": "measured once a second by the controller; mos is an ESTIMATE (simplified ITU-T G.107)"}

    def api_receipts(self):
        return 200, {"receipts": [{"t": d["t"], "event": d["event"], "receipt": d["receipt"]}
                                  for d in self.receipts]}

    def api_info(self):
        return 200, {"name": self.cfg.get("name"), "plan_mbit": {"down": self.a.plan_down, "up": self.a.plan_up},
                     "probe": self.cfg["probe"].get("mode"), "marker": self.cfg["marker"],
                     "lan_prefixes": self.cfg["lan_prefixes"], "line_api": bool(self.cfg.get("line_api")),
                     "label": self.cfg.get("label", ""), "max_intent_min": MAX_INTENT_MIN,
                     "history": bool(self.history),
                     "labels": ["interactive", "video_call", "bulk", "clear"]}

    def line_proxy(self, method, body=None):
        """Optional: pass the dashboard's "judge's choice" slider on to the line laptop (line/line.py serve).
        Only the line speed changes there; VeriQoS itself is not told - it has to notice by measuring."""
        url = self.cfg.get("line_api")
        if not url:
            return 404, {"error": "no line control configured (config: line_api)"}
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url.rstrip("/") + "/line", data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=4) as r:
                return r.status, json.load(r)
        except Exception as e:                # line laptop off or unreachable: say so, change nothing
            return 502, {"error": f"line control at {url} not reachable: {e}"}

    # ---------------- main loop ----------------
    def loop(self):
        self.start_probes()
        if self.cfg["detect"].get("enabled"):
            from flowwatch import FlowWatch
            side = self.cfg["detect"].get("side", "wan")
            dev = self.cfg["up_dev"] if side == "wan" else self.cfg["lan_dev"]
            self.watch = FlowWatch(dev, self.lan, self.state_dir, side=side)
            self.watch.start()
            self.flow_log = open(os.path.join(self.a.logdir, "flows.jsonl"), "w")
        self.decide("start", f"plan {self.a.plan_down}/{self.a.plan_up} Mbit/s; "
                             f"start limits {self.dirs['down'].rate_kbit/1000:.1f}/{self.dirs['up'].rate_kbit/1000:.1f}")
        nxt, warned = time.time(), False
        while self.running:
            now = time.time()
            if now < nxt:
                time.sleep(nxt - now)
            now = time.time()
            with self.lock:
                samples, self.samples = self.samples, []
                self.process_trains(now)
                silent = now - self.last_reply > 2.0
                if silent and not warned:
                    self.decide("warning", "speed checker gets no replies: holding current limits")
                warned = silent
                for name, idx in (("down", 1), ("up", 0)):
                    self.control(self.dirs[name], [s[idx] for s in samples], now)
                self.health.append((now, max(d.delta_ms for d in self.dirs.values())))
                while self.health and self.health[0][0] < now - 120:
                    self.health.popleft()
                self.verify(now)
                self.intent_guard(now)
                self.floor_guard(now)
                self.auto_protect(now)
                self.log_flows()
                self.heartbeat(now)
                self.metrics_tick(now)
                if self.intent and now > self.intent["expires"]:
                    self.intent_filters(self.intent["hosts"], add=False)
                    self.decide("intent_expired", ", ".join(self.intent["hosts"]))
                    self.intent = None
            nxt += TICK_S

    def shutdown(self):
        """Known safe state: CAKE stays on at the last speed limit; intents removed."""
        with self.lock:
            self.marker.clear_all()
            if self.watch:
                self.watch.running = False
            self.decide("stop", "controller stopped; priorities removed, CAKE left on at last limits (safe state)")
            try:
                os.remove(os.path.join(self.state_dir, "heartbeat.json"))   # clean stop: watchdog stands down
            except OSError:
                pass
        ru = resource.getrusage(resource.RUSAGE_SELF)
        wall = time.time() - self.t_start
        with open(os.path.join(self.a.logdir, "controller_cpu.json"), "w") as f:
            json.dump({"cpu_seconds": ru.ru_utime + ru.ru_stime, "wall_seconds": wall,
                       "cpu_percent_of_one_core": 100 * (ru.ru_utime + ru.ru_stime) / max(wall, 1e-9),
                       "detector_cpu_seconds": round(self.watch.cpu_s, 3) if self.watch else None}, f)
        self.tick_log.close(); self.dec_log.close(); self.metrics_log.close()
        if self.history:
            self.history.close()


def make_handler(ctl):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, obj):
            body = json.dumps(obj, indent=2).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def body(self):
            n = int(self.headers.get("Content-Length", 0) or 0)
            if n > 4096:
                return None
            try:
                return json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return None

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            if u.path in ("/", "/dashboard", "/queues"):            # the dashboard page (job 7): one static file
                try:
                    page_path = os.path.join(os.path.dirname(DASHBOARD), "queues.html") if u.path == "/queues" else DASHBOARD
                    with open(page_path, "rb") as page_file:
                        page = page_file.read()
                except OSError:
                    return self.reply(404, {"error": "dashboard.html missing"})
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return self.wfile.write(page)
            if u.path == "/queue-state":
                host = urllib.parse.parse_qs(u.query).get("host", [None])[0]
                return self.reply(*queueview.inspect(ctl, RUNNER, host))
            if u.path == "/line":                        # outside the lock: it waits on the network
                return self.reply(*ctl.line_proxy("GET"))
            if u.path == "/history":                     # outside the lock: History has its own; SQL may take ms
                if not ctl.history:
                    return self.reply(404, {"error": "history is off (config 'history' or --history PATH)"})
                w = urllib.parse.parse_qs(u.query).get("window", ["10m"])[0]
                try:
                    return self.reply(200, ctl.history.query(w))
                except ValueError:
                    return self.reply(400, {"error": "window must be 10m, 1h, 1d, 7d or seconds"})
            with ctl.lock:
                if u.path == "/status":
                    self.reply(*ctl.api_status())
                elif u.path == "/flows":
                    self.reply(*ctl.api_flows())
                elif u.path == "/metrics":
                    try:
                        since = float(urllib.parse.parse_qs(u.query).get("since", ["0"])[0])
                    except ValueError:
                        since = 0.0
                    self.reply(*ctl.api_metrics(since))
                elif u.path == "/receipts":
                    self.reply(*ctl.api_receipts())
                elif u.path == "/info":
                    self.reply(*ctl.api_info())
                else:
                    self.reply(404, {"error": "not found"})

        def do_POST(self):
            b = self.body()
            if b is None:
                return self.reply(400, {"error": "bad JSON"})
            if self.path == "/line":
                return self.reply(*ctl.line_proxy("POST", b))
            with ctl.lock:
                if self.path == "/policy":
                    self.reply(*ctl.api_policy(b))
                elif self.path == "/intent":
                    self.reply(*ctl.api_intent(b))
                elif self.path == "/experiment":
                    self.reply(*ctl.api_experiment(b))
                elif self.path == "/correct":
                    self.reply(*ctl.api_correct(b))
                else:
                    self.reply(404, {"error": "not found"})

        def do_DELETE(self):
            with ctl.lock:
                self.reply(*ctl.api_cancel_intent() if self.path == "/intent" else (404, {"error": "not found"}))
    return H


def main():
    p = argparse.ArgumentParser(description="VeriQoS controller (lab: run inside vq-rtr; real router: see router/)")
    p.add_argument("--config", help="site config JSON (default: lab settings, see configs/)")
    p.add_argument("--plan-down", type=float, help="override plan_down_mbit")
    p.add_argument("--plan-up", type=float, help="override plan_up_mbit")
    p.add_argument("--logdir", default="results/controller")
    p.add_argument("--state-dir", help="heartbeat + corrections (default: config state_dir)")
    p.add_argument("--auto-protect", action="store_true", help="act on the detector (same as detect.auto_protect)")
    p.add_argument("--no-detect", action="store_true", help="turn the live detector off")
    p.add_argument("--history", help="keep dashboard history in this SQLite file (overrides config 'history')")
    a = p.parse_args()
    cfg = CFG.load(a.config)
    if a.plan_down:
        cfg["plan_down_mbit"] = a.plan_down
    if a.plan_up:
        cfg["plan_up_mbit"] = a.plan_up
    if a.auto_protect:
        cfg["detect"]["auto_protect"] = True
    if a.no_detect:
        cfg["detect"]["enabled"] = False
    CFG.validate(cfg)
    a.cfg = cfg
    a.plan_down, a.plan_up = float(cfg["plan_down_mbit"]), float(cfg["plan_up_mbit"])
    a.min_down, a.min_up = float(cfg["min_down_mbit"]), float(cfg["min_up_mbit"])
    a.reflector = cfg["probe"].get("reflector")
    a.probe_src = cfg["probe"].get("src")
    a.port = int(cfg["api_port"])
    a.state_dir = a.state_dir or cfg["state_dir"]
    os.makedirs(a.logdir, exist_ok=True)
    json.dump(cfg, open(os.path.join(a.logdir, "config_used.json"), "w"), indent=2)
    ctl = Controller(a)
    srv = ThreadingHTTPServer((cfg.get("api_bind", "127.0.0.1"), a.port), make_handler(ctl))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    th = threading.Thread(target=ctl.loop, daemon=True)
    th.start()
    try:
        while not stop.wait(0.5):
            if not th.is_alive():      # main loop crashed: go to safe state
                break
    finally:
        ctl.running = False
        th.join(timeout=2)
        ctl.shutdown()
        srv.shutdown()


if __name__ == "__main__":
    main()
