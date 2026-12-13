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
                      where CAKE gives it priority only up to 50% of the line
                      (above that it gets a lower sharing weight, not a hard
                      cap); the bulk-floor guard checks that others keep their
                      share. Auto-expires.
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
import recordingview
import datarec
import abtest
import evaluator
import clientprobe
import qtelemetry
import runctx
from history import History, UNITS as HISTORY_UNITS
from inventory import Inventory
from marker import Marker
from priority import Ledger, rule_matches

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
SLOWER_BUSY_TICKS = 3     # CTRL-02: ...and the line must have been busy for a while: >= 3 ticks (0.6 s) of the last 2 s at
                          # >= 75% of the limit, not one 0.2 s spike (a short burst from one Wi-Fi client, 5 Dec gateway run)
SLOWER_HOLD_S = 1.0       # CTRL-02: after any big cut, no "line slower" cut for 1 s. The delay reading needs time to show
                          # whether the cut worked (queue drain + a few round trips). Without this pause, cuts 0.2 s apart
                          # stacked on 5 Dec: upload 8.3 -> 4.1 -> 2.1 -> 1.0 -> 0.9 in under 2 s. Same idea as
                          # cake-autorate's bufferbloat_refractory_period (300 ms there; our tick is 200 ms).
SLOWER_FOLLOWUP_S = 5.0   # CTRL-02: within 5 s of a "line slower" cut, a further one needs proof the line is still slower:
SLOWER_STILL_QUEUED = 0.8 # the delay stayed >= 80% of what it was at the last cut while traffic kept flowing steadily
SLOWER_STEADY = 0.7       # (every tick since the cut >= 70% of the best one: a slower line carries a steady rate, a
                          # fading burst does not; a queue from a burst drains, a queue from a slower line does not)
RECENT_LOAD_S = 1.0       # CTRL-02: "how busy is this direction" = mean traffic of the last 1 s / limit
MIN_OF_START = 0.20       # CTRL-02: the limit never goes below 20% of the start limit (or min_*_mbit, if that is higher).
                          # Config key floor_of_start overrides it. Below the floor CAKE stops holding the queue (the
                          # ISP box does), which is no worse than no VeriQoS; a floor far too low strangles everyone.
RECOVER_CALM_S = 2.0      # CTRL-02 idle recovery: after 2 s with the line quiet (traffic < 75% of the limit, no big queue:
RECOVER_AFTER_CUT_S = 5.0 # delay rise < 15 ms), at least 5 s after the last cut, and while the delay rise is < 6 ms,
RECOVER_STEP = 0.10       # raise the limit 10% per second back toward the start limit (never above it).
RECOVER_EVERY_S = 1.0     # On an idle line there is no traffic to prove the line is fast, so without this the limit
                          # stayed at the minimum for good (5 Dec). cake-autorate does the same ("decay toward base
                          # rate" on low load), at 1% per second; ours is faster because the start limit is already
                          # 95% of the plan speed and the delay checks catch a line that really got slower.
TS_RETRY_S = 60.0         # ICMP mode: a reflector that gave no timestamp reply is retried every 60 s (ping until then)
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
# Line-recovery fix (12 Dec 2026, cloud-game test cg20-5a): with no burst server (ICMP mode, the real gateway) the limit
# could only climb back after a line drop in +2..5% steps, and every short delay bump from a game's video burst undid
# them, so it sat at 1-2 Mbit/s for a whole minute on a 20 Mbit/s line. CAKE's own counters show what the line really
# delivered: its per-class "sent_bytes" are counted when a packet ARRIVES (enqueue), dropped packets included. On the
# download side every byte arriving at our queue came through the internet line, so that rate is a lower bound of the
# line speed (measured: 13-15 Mbit/s arrived while our limit was 1.0-1.2 and the line delay was normal).
ARRIVAL_EVERY_S = 1.0      # read the download arrival rate once a second (one tc call)
ARRIVAL_JUMP_RATIO = 1.3   # traffic arriving at >= 1.3x our limit in 2 readings in a row, with the line delay normal...
ARRIVAL_JUMP_TO = 0.90     # ...means our limit, not the line, is the bottleneck: jump to 90% of what arrived
ARRIVAL_CLEAR_S = 2.0      # "line delay normal" = median delay rise of the last 2 s below MILD_MS (one burst bump is fine)
STUCK_HOLD = 0.90          # cuts proved useless (the queue sits upstream, fed by traffic that does not slow down):
STUCK_MEMORY_S = 30.0      # until 30 s after the line queue is gone, no cut below 90% of what the line still delivers. Cutting lower only drops the
                           # stuck traffic's packets in our queue (45-70% game packet loss on 12 Dec); delay is no better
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
LINE_DROP_GRACE_S = 30.0  # for 30 s after a "line slower" cut, priority-lane loss is blamed on the line (the game's
                          # stream briefly does not fit the new speed), not on the priority: guards keep it on
FLOOR_SHARE = 0.25        # bulk floor: everyone else keeps >= 25% of the speed limit while a priority is on...
FLOOR_BAD_S = 2           # ...checked every second; 2 bad seconds in a row (while they had data waiting) = switch off
FLOOR_MIN_BACKLOG_B = 3028  # "data waiting" = at least 2 full packets queued in the other classes...
FLOOR_WAIT_MS = 15.0      # ...that wait at least 15 ms (3x CAKE's 5 ms target). Below that the others are not starved,
                          # they just do not want more. Before 9 Dec one queued byte counted as "waiting", so a light
                          # upload below 25% could trip the guard (5 Dec: 13 trips at a 3 Mbit/s upload limit; the cause
                          # is a code reading, not proven from those logs). If tc gives no per-class delay, the
                          # backlog alone decides.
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


def effective_min_kbit(start_kbit, cfg_min_kbit, share=MIN_OF_START):
    """CTRL-02 floor: the higher of the configured minimum and `share` of the start limit (never above the start)."""
    return int(min(start_kbit, max(cfg_min_kbit, share * start_kbit)))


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
        self.base_kbit = start_kbit          # CTRL-02: the "normal" limit an idle line climbs back to
        self.cfg_min_kbit = min_kbit         # configured minimum (fixed experiments may go down to it)
        self.slower_t, self.slower_delta = -1e9, 0.0   # last "line slower" cut and the delay rise then
        self.t_down = -1e9                   # last time autorate lowered the limit
        self.calm_since = None               # since when the line has been quiet and clear (idle recovery)
        self.next_recover = 0.0
        self.arrivals = deque(maxlen=6)      # (time, kbit/s arriving at our queue) - download only, see ARRIVAL_*
        self.arr_prev = None                 # (time, CAKE enqueue byte counter)
        self.dhist = deque()                 # (time, delay rise ms) of the last ARRIVAL_CLEAR_S
        self.useless_t = -1e9                # last time cuts proved useless (STUCK_*)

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
        share = float(a.cfg.get("floor_of_start", MIN_OF_START))
        for d in self.dirs.values():          # CTRL-02: floor = the higher of min_*_mbit and a share of the start limit
            d.min_kbit = effective_min_kbit(d.base_kbit, d.cfg_min_kbit, share)
        self.delay_shared = False            # CTRL-02: True while the speed checker runs on ping (one delay for both ways)
        global RUNNER
        if a.cfg.get("exec"):
            RUNNER = RUN.from_config(a.cfg["exec"])
        self.marker = Marker(a.cfg["marker"], a.cfg["down_dev"], a.cfg["up_dev"], INTENT_LANE,
                             runner=RUNNER if RUNNER.remote else None)
        self.auto = []                       # flows protected automatically (rules)
        self.auto_pause_until = 0.0
        self.floor = None                    # bulk-floor guard state
        self.watch = None                    # live detector (FlowWatch) if enabled
        self.datarec = None                  # dataset recording from the dashboard (datarec.py), taps the detector
        self.abtest = None                   # the A/B test run from the dashboard's Test page (abtest.py)
        self.evaluator = None                # the Evaluator page: the brief's three tests, LAB and REAL (evaluator.py)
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
        # dashboard v2 (read-only views; see docs/DASHBOARD_METRICS.md)
        self.ledger = Ledger()
        self.qtel = qtelemetry.QueueTelemetry({k: d.dev for k, d in self.dirs.items()})
        self.qd_cache = {}
        self.run_ctx = runctx.RunContext(self.cfg)
        self.cpu = runctx.CpuMeter()
        self.probes = clientprobe.ClientProbes(self.history, self.cfg.get("name", ""))
        self.inventory = None
        self.line_known = None               # lab: last line speed set through /line (emulated line)
        self.last_skip_t = 0.0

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
        base = {}                             # (reflector, kind) -> monotonic deque of (t, up, down) minima. Kept apart
                                              # per kind: timestamp delays carry the reflector's clock offset, ping ones not
        ts_ok = {r: None for r in refl}       # None = unknown, True = answers timestamps, False = echo only
        ts_retry = {r: 0.0 for r in refl}     # CTRL-02: when an echo-only reflector was last asked for a timestamp again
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
                    ts_retry[r] = time.time()
                    self.decide("probe_fallback", r, f"{time.strftime('%H:%M:%S')} speed checker: {r} gives no "
                                f"timestamp replies -> ping (one delay for both directions); retry every {TS_RETRY_S:.0f} s")
                t = time.time()
                retry = ts_ok[r] is False and t - ts_retry[r] >= TS_RETRY_S
                if retry:
                    ts_retry[r] = t           # CTRL-02: one timestamp request; a reply switches the reflector back
                if ts_ok[r] is False and not retry:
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
            dq = base.setdefault(r, deque())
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
                    if ts_ok[r] is False:
                        self.decide("probe_timestamps", r, f"{time.strftime('%H:%M:%S')} speed checker: {r} answers "
                                    f"timestamps again -> upload and download delay measured separately")
                    ts_ok[r] = True
                    up = ((recv - orig + 43200000) % 86400000 - 43200000) / 1000
                    down = ((ms_of_day(t) - xmit + 43200000) % 86400000 - 43200000) / 1000
                elif typ == 0:
                    up = down = (t - t_send) / 2
                else:
                    continue
                b_up, b_down = push_min((r, typ), t, up, down)
                with self.lock:
                    # (upload delay, download delay) above this reflector's normal, same shape as the lab probe,
                    # + True when it came from a ping (round trip split in half: the direction is unknown)
                    self.samples.append((up - b_up, down - b_down, typ == 0))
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
            d.dhist.append((now, d.delta_ms))
            while d.dhist and d.dhist[0][0] < now - ARRIVAL_CLEAR_S:
                d.dhist.popleft()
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
        if d.name == "down" and self.policy.get("autorate"):
            self.read_arrival(d, now)
        action = None
        if self.policy.get("autorate") and owds and now - self.t_start >= WARMUP_S:
            action = self.autorate(d, now, achieved, load)
        self.tick_log.write(json.dumps({
            "t": round(now, 3), "dir": d.name, "delta_ms": round(d.delta_ms, 2),
            "achieved_mbit": round(achieved / 1000, 2), "rate_mbit": round(d.rate_kbit / 1000, 2),
            "train_mbit": (round(self.line_estimate(now)[0] / 1000, 1) if d.name == "down" and self.line_estimate(now)[0]
                           else None),
            "shared": self.delay_shared or None, "action": action}) + "\n")
        if action:
            self.decide("autorate", f"{d.name}: {action}")
            d.last_action = (now, action)

    def cut(self, d, now, new, line_slower=False):
        """Every speed cut goes through here, so useless cuts can be detected and undone.
        A cut because the line itself got slower starts a fresh count: the queue left in the ISP
        box takes a moment to drain, and 'restoring' the old limit then would be the worst move."""
        new = max(new, self.stuck_floor(d, now))   # recovery fix: no strangling while cuts are known useless
        if new >= d.rate_kbit * (1 - MIN_CHANGE):
            return "nochange", d.rate_kbit
        if line_slower:
            d.cuts.clear()
            return ("ok" if d.set_rate(new) else "nochange"), new
        while d.cuts and d.cuts[0][0] < now - USELESS_WINDOW_S:
            d.cuts.popleft()
        if len(d.cuts) >= USELESS_CUTS - 1 and d.delta_ms >= max(BLOAT_MS, 0.8 * d.cuts[0][1]):
            d.useless_t = now
            restore = max(d.cuts[0][2], self.stuck_floor(d, now))
            d.cuts.clear()
            d.no_cut_until = now + CUT_PAUSE_S
            d.set_rate(restore, bound_max=max(d.max_kbit, restore))
            d.probe, d.knee_kbit = None, None
            return "useless", restore
        d.cuts.append((now, d.delta_ms, d.rate_kbit))
        return ("ok" if d.set_rate(new) else "nochange"), new

    def read_arrival(self, d, now):
        """Download only, once a second: the rate at which traffic ARRIVES at our CAKE queue (CAKE's per-class byte
        counters are updated at enqueue, dropped packets included). Everything arriving there came through the
        internet line, so this is what the line delivered - a lower bound of its speed, independent of our limit."""
        if d.arr_prev and now - d.arr_prev[0] < ARRIVAL_EVERY_S:
            return
        tins = self.cake_tins(d.dev)
        if not tins:
            d.arr_prev = None
            return
        b = sum(t.get("sent_bytes", 0) for t in tins)
        if d.arr_prev and b >= d.arr_prev[1] and now > d.arr_prev[0]:
            d.arrivals.append((now, (b - d.arr_prev[1]) * 8 / 1000 / (now - d.arr_prev[0]), d.rate_kbit))
        d.arr_prev = (now, b)

    def arrived(self, d, now, n=2):
        """The last n arrival readings (kbit/s) from the last n+0.5 s, or [] if there are fewer."""
        v = [k for t, k, _ in d.arrivals if now - t <= n * ARRIVAL_EVERY_S + 0.5][-n:]
        return v if len(v) == n else []

    def stuck_floor(self, d, now):
        """While cuts are known to be useless (STUCK_MEMORY_S since the last proof), the limit stays at >= 90% of what
        the line still delivers. 0 when not in such a period or without a fresh reading (download only)."""
        if now - d.useless_t > STUCK_MEMORY_S:
            return 0
        v = self.arrived(d, now, n=1)
        return min(d.max_kbit, STUCK_HOLD * v[0]) if v else 0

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
        """Decide the speed limit for one direction. Returns a short note if it changed.
        CTRL-02: remembers when the limit went down, and if nothing else happened, lets an idle line climb back."""
        old = d.rate_kbit
        if now - d.useless_t <= STUCK_MEMORY_S and d.delta_ms > BLOAT_MS:
            d.useless_t = now                 # recovery fix: the hold lasts while the line stays queued (+30 s)
        note = self._autorate(d, now, achieved, load)
        if d.rate_kbit < old:
            d.t_down, d.calm_since = now, None
        elif note is None and d.rate_kbit == old:
            note = self.recover_idle(d, now, load)
        return note

    def recent_load(self, d, now):
        """Mean traffic of the last RECENT_LOAD_S / current limit (0 if nothing recorded)."""
        v = [a for t, a in d.ach_hist if t > now - RECENT_LOAD_S - 1e-9]
        return (sum(v) / len(v)) / d.rate_kbit if v else 0.0

    def owns_queue(self, d, now):
        """CTRL-02: on ping fallback the delay rise is the same number for both directions, so it cannot say which
        queue grew. Then only the direction that is busier (relative to its limit) may cut; the other holds.
        With timestamp replies (or the lab probe) each direction has its own delay and always decides for itself."""
        if not self.delay_shared:
            return True
        other = self.dirs["up" if d.name == "down" else "down"]
        return self.recent_load(d, now) >= self.recent_load(other, now)

    def recover_idle(self, d, now, load):
        """CTRL-02: idle-line recovery toward the start limit (cake-autorate's 'decay to base rate' on low load)."""
        if d.rate_kbit >= d.base_kbit * (1 - MIN_CHANGE):
            d.calm_since = None
            return None
        # Quiet = we are not filling our limit and there is no big queue. On an idle mobile line the delay jitters by
        # several ms (P1 replay: only ~40% of seconds within 4 ms of normal), and that is not our queue; so a small
        # rise does not restart the wait, it only skips this step.
        if load >= BUSY_LOAD or d.delta_ms >= BLOAT_MS or d.probe or d.slow_check:
            d.calm_since = None
            return None
        if d.calm_since is None:
            d.calm_since = now
        if (now - d.calm_since < RECOVER_CALM_S or now - d.t_down < RECOVER_AFTER_CUT_S or now < d.next_recover
                or d.delta_ms >= MILD_MS):
            return None
        old = d.rate_kbit
        if d.set_rate(min(d.base_kbit, old * (1 + RECOVER_STEP))):
            d.next_recover = now + RECOVER_EVERY_S
            return (f"line idle and clear: climb back {old/1000:.1f} -> {d.rate_kbit/1000:.1f} Mbit/s "
                    f"(normal {d.base_kbit/1000:.1f})")
        return None

    def _autorate(self, d, now, achieved, load):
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
        # (0b) Download only, no burst server needed: more traffic ARRIVES at our queue than our limit lets through
        #      (>= 1.3x, two seconds in a row) while the line delay is normal. The line demonstrably carried it, so our
        #      limit is the bottleneck: jump to 90% of what arrived instead of creeping up 2-5% at a time.
        if d.name == "down" and now >= d.hold_until and old < d.max_kbit * (1 - MIN_CHANGE):
            arr = self.arrived(d, now)
            calm = [x for _, x in d.dhist]
            if (arr and min(arr) >= ARRIVAL_JUMP_RATIO * old and calm and statistics.median(calm) < MILD_MS
                    and d.delta_ms < BLOAT_MS):
                if d.set_rate(min(d.max_kbit, ARRIVAL_JUMP_TO * min(arr))):
                    d.probe = None
                    d.jump_t = now                    # the delay checks verify it like a burst-check jump
                    d.knee_kbit, d.cooldown, d.step, d.no_cut_until = None, 0.0, PROBE_PAST_KNEE, 0.0
                    d.cuts.clear()
                    d.useless_t = -1e9
                    return (f"line delivers more than our limit ({min(arr)/1000:.1f} Mbit/s arrived, delay normal): "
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
                    d.set_rate(max(d.probe["from"] * PROBE_UNDO, self.stuck_floor(d, now)))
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
        # CTRL-02: on ping fallback, a queue that is probably the other direction's is not ours to cut.
        if d.delta_ms > MILD_MS and not self.owns_queue(d, now):
            return None
        # (b) Big queue: the line got slower (or we are far too fast).
        if d.delta_ms > BLOAT_MS:
            # "Line got slower" = delay is up AND throughput really fell (not just low demand).
            line_slower = (achieved > MIN_FLOW_KBIT and load < 0.95 and achieved < DROP_FROM_PEAK * peak
                           and STEP_DOWN * achieved < 0.97 * old and peak >= SLOWER_NEEDS_BUSY * old)
            if now - d.slower_t < SLOWER_FOLLOWUP_S:
                # CTRL-02 follow-up cut: the last "line slower" cut did not drain the queue although traffic kept
                # flowing -> the line really is slower than our new limit
                since = [a for t, a in d.ach_hist if t > d.slower_t]
                flowing = bool(since) and min(since) > max(MIN_FLOW_KBIT, SLOWER_STEADY * max(since))
                line_slower = line_slower and flowing and d.delta_ms >= SLOWER_STILL_QUEUED * d.slower_delta
            else:
                # CTRL-02 first cut: the line was busy for a while (>= 0.6 s of the last 2 s), not one spike
                busy = sum(1 for _, a in d.ach_hist if a >= SLOWER_NEEDS_BUSY * old)
                line_slower = line_slower and busy >= SLOWER_BUSY_TICKS
            # A jump that the line cannot carry: delay high and far less gets through than the new limit.
            line_slower = line_slower or (now - d.jump_t < JUMP_VERIFY_S and
                                          MIN_FLOW_KBIT < achieved < JUMP_WRONG_FILL * old)
            # CTRL-02: pause after any big cut so its effect can show in the delay (no stacking 0.2 s apart)
            line_slower = line_slower and (not d.last_cut or now - d.last_cut[0] >= SLOWER_HOLD_S)
            recent_cut = d.last_cut and now < d.last_cut[0] + DRAIN_WAIT_MAX_S
            if line_slower:
                # the line carries less than our limit: it got slower. Act at once
                # (no waiting) and jump straight to 80% of what really gets through.
                new, why = max(STEP_DOWN * achieved, SLOWER_MAX_CUT * old), "line slower: cut to 80% of real throughput"
                if new > STEP_DOWN * achieved:
                    why = "line slower: cut by half (step limit; 80% of real throughput would be lower)"
                if d.name == "down":
                    self.train_est.clear()    # burst readings from before the drop are no longer valid
                d.slower_t, d.slower_delta = now, d.delta_ms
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
            if old * BACK_OFF_MILD >= self.stuck_floor(d, now) and d.set_rate(old * BACK_OFF_MILD):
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
            # Slow-line fix (8 Dec): one "line slower" cut is capped at half the old limit, and the follow-up
            # rules then compare traffic with the NEW limit. When the line fell by more than half (10 -> 1 Mbit/s),
            # traffic can never fill the new limit, so no rule cut again and the limit stuck at ~4x the line with
            # a queue of seconds in the ISP box. The fresh burst is direct evidence of the line speed: while the
            # queue is still big, keep cutting toward 80% of it, at most half per step, each step checked again.
            old = d.rate_kbit
            target = max(STEP_DOWN * est, SLOWER_MAX_CUT * old, d.min_kbit)
            if d.delta_ms > BLOAT_MS and target < 0.97 * old:
                res, _ = self.cut(d, now, target, line_slower=True)
                if res == "ok":
                    d.slower_t, d.slower_delta = now, d.delta_ms
                    d.last_cut, d.hold_until = (now, d.delta_ms, False), now + HOLD_S
                    d.probe, d.step = None, PROBE_FIRST
                    self.set_knee(d, max(est, d.min_kbit), now, keep_higher=False)
                    d.slow_check = {"t": now, "before": old, "tid": self.tid_sent}
                    self.train_asap = True
                    return (f"line measures {est/1000:.1f} Mbit/s and the queue is still +{d.delta_ms:.0f} ms: "
                            f"cut again ({old/1000:.1f} -> {d.rate_kbit/1000:.1f} Mbit/s)")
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
    def intent_filters(self, hosts, add, rid=None):
        """Real-time (UDP) traffic of the given devices -> CAKE's Video lane.
        Only addresses and the protocol number are read (header fields), never payload.
        Downloads and file sync (TCP) from the same device stay in the normal lane."""
        rules = [dict({"host": h, "proto": 17, "port": None}, **({"rid": rid} if rid else {})) for h in hosts] if add else []
        ok, _ = self.marker.set_group("intent", rules)
        return ok

    def cake_tins(self, dev):
        r = RUNNER.run(["tc", "-s", "-j", "qdisc", "show", "dev", dev], timeout=1.0)
        try:
            qs = json.loads(r.out) if r.ok else None
        except ValueError:
            qs = None
        cache = self.__dict__.setdefault("qd_cache", {})
        cache[dev] = (time.time(), qs)        # the dashboard's queue view reuses this read (no extra tc call)
        for q in qs or []:
            if q.get("kind") == "cake":
                return q.get("tins")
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
        if getattr(self, "ledger", None):
            self.ledger.end_all("switched_off", why.split(":")[0], receipt)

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
            for r in gone:
                if r.get("rid"):
                    self.ledger.stage(r["rid"], "released", "detector: flow no longer seen", state="released")
        new = [r for r in want if key(r) not in have]
        if not new:
            return
        added = []
        for r in new:
            reason = (f"{self.rule_txt(r)} looks like {r['label']}"
                      + (" (user correction)" if r["corrected"] else
                         f" (confidence {r['conf']:.2f} >= {AUTO_MIN_CONF:.2f}, stable in >= 2 detector windows)"))
            rule = {"host": r["host"], "proto": r["proto"], "port": r["port"]}
            rid = self.ledger.new("auto", "detector", [rule], reason, INTENT_LANE)
            added.append(dict(rule, rid=rid))
        rules = self.auto + added
        why = ", ".join(f"{self.rule_txt(r)} looks like {r['label']}"
                        + (" (user said so)" if r["corrected"] else f" (confidence {r['conf']:.2f})") for r in new)
        def apply():
            ok, err = self.marker.set_group("auto", rules)
            if ok:
                self.auto = rules
            return ok, err
        self.propose("detector", f"auto-protect {why}", apply, rids=[r["rid"] for r in added])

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
            waits = [t["avg_delay_us"] / 1000 for t in other
                     if t.get("backlog_bytes") and isinstance(t.get("avg_delay_us"), (int, float))]
            cur[name] = (sum(t["sent_bytes"] for t in other), sum(t.get("backlog_bytes", 0) for t in other),
                         tins[INTENT_TIN]["sent_bytes"], max(waits) if waits else None)
        if not self.floor:
            self.floor = {"t": now, "cur": cur, "bad": {k: 0 for k in cur}}
            return
        dt = now - self.floor["t"]
        worst = None
        for name, (b_other, backlog, b_prio, wait_ms) in cur.items():
            d = self.dirs[name]
            o_kbit = (b_other - self.floor["cur"][name][0]) * 8 / 1000 / dt
            p_kbit = (b_prio - self.floor["cur"][name][2]) * 8 / 1000 / dt
            waiting = backlog >= FLOOR_MIN_BACKLOG_B and (wait_ms is None or wait_ms >= FLOOR_WAIT_MS)
            squeezed = waiting and p_kbit > 0.25 * d.rate_kbit and o_kbit < FLOOR_SHARE * d.rate_kbit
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

    def propose(self, who, desc, apply_fn, rids=()):
        """Every change goes through here: snapshot -> apply -> verify -> keep or undo."""
        now = time.time()
        led = getattr(self, "ledger", None)
        def refused(code, err):
            for rid in rids:
                led.stage(rid, "failed", "controller", state="failed", receipt=err)
            return code, {"error": err}
        if now < self.safe_until:
            return refused(409, "SAFE MODE: too many bad changes recently; try again later")
        if self.pending:
            return refused(409, "another change is still being checked")
        snap = self.snapshot()
        ok, msg = apply_fn()
        if not ok:
            self.restore(snap)
            self.decide("apply_failed", f"{who}: {desc}: {msg}")
            return refused(400, msg)
        for rid in rids:
            led.stage(rid, "applied", f"{self.cfg['marker']} marker accepted the rule set"
                      + (" (tc filters are not read back)" if self.cfg["marker"] == "tc" else ""), state="verifying")
        before = self.typical(now - VERIFY_S, now)
        self.pending = {"who": who, "desc": desc, "snap": snap, "t": now, "before": before,
                        "lane": self.lane_counters(), "rids": list(rids)}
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
        # Only delay measured AFTER the change counts. Before 12 Dec the last 1 s could still hold ticks from before
        # the change, so a change applied right after a delay spike was "fast-aborted" 0.2 s later with nothing
        # measured (cloud-game run cg20-5a: Prioritise and an automatic protection rolled back, after_ms 0.0).
        recent = [h for t, h in self.health if t >= max(now - 1.0, p["t"]) + 1e-6]
        fast_abort = (busy and now >= p["t"] + 1.0 and len(recent) >= 5
                      and min(recent) > p["before"] + FAST_ABORT_MS)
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
        if lossy and self.line_dropped_recently(now):    # see line_dropped_recently: the line, not the change
            lossy = False
            loss_txt += f" (within {LINE_DROP_GRACE_S:.0f} s of a line drop: not counted)"
        if not busy:
            loss_txt += " (line idle: delay not judged, guard keeps watching)"
        clock = time.strftime("%H:%M:%S", time.localtime(p["t"]))
        if worse or fast_abort or lossy:
            self.restore(p["snap"])
            took = now - p["t"]
            receipt = (f"{clock} {p['who']} change '{p['desc']}' -> extra delay "
                       f"{p['before']:.0f} -> {after:.0f} ms{loss_txt} -> ROLLED BACK after {took:.1f} s")
            self.decide("rollback", p["desc"], receipt)
            for rid in p.get("rids", ()):
                self.ledger.stage(rid, "rolled_back", "self-checker", state="rolled_back", receipt=receipt,
                                  before_ms=round(p["before"], 1), after_ms=round(after, 1), loss_pct=loss)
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
            for rid in p.get("rids", ()):
                self.ledger.stage(rid, "kept", "self-checker", state="active", receipt=receipt,
                                  before_ms=round(p["before"], 1), after_ms=round(after, 1), loss_pct=loss)
        self.pending = None

    def line_dropped_recently(self, now):
        """True within LINE_DROP_GRACE_S of a "line slower" cut in either direction. Then CAKE drops some of the
        prioritised packets because the real-time stream itself is briefly bigger than the new line (it adapts in
        10-20 s); switching the priority off would only add the download's queue on top (cloud game runs cg50-10a
        and 13 Dec: switched off ~17 s into the drop, unprotected for the rest of the slow minute)."""
        return any(now - d.slower_t < LINE_DROP_GRACE_S for d in self.dirs.values())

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
        if self.line_dropped_recently(now):
            if loss > GUARD_SOFT_PCT:
                self.decide("guard_hold", f"intent guard: priority-lane loss {loss:.1f}% within "
                                          f"{LINE_DROP_GRACE_S:.0f} s of a line drop: kept (the line, not the priority)")
            self.guard_strikes = 0
            return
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
            if self.intent.get("rid"):
                self.ledger.stage(self.intent["rid"], "cancelled", f"experiment phase '{mode}' started", state="cancelled")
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
                d.rate_kbit = int(max(d.cfg_min_kbit if mode == "fixed" else d.min_kbit,
                                      want if mode == "fixed" else min(d.max_kbit, want)))
                ok, err = tc("qdisc", "replace", "dev", d.dev, "root", "handle", "1:", "cake", "bandwidth",
                             f"{d.rate_kbit}kbit", *opts[k].split())
                if not ok:
                    errs.append(f"{d.dev}: {err}")
                d.probe, d.knee_kbit, d.no_cut_until, d.cuts, d.slow_check = None, None, 0.0, deque(), None
                d.slower_t, d.t_down, d.calm_since, d.last_cut = -1e9, -1e9, None, None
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
        who = str(body.get("who", "user"))[:32]
        rid = self.ledger.new("manual", who, [{"host": h, "proto": 17, "port": None} for h in hosts],
                              f"requested by {who} for {minutes:g} min", INTENT_LANE,
                              expires=round(time.time() + minutes * 60, 1), device=body.get("device"))
        def apply():
            if not self.intent_filters(hosts, add=True, rid=rid):
                self.intent_filters(hosts, add=False)
                return False, "could not add priority-lane filter"
            self.intent = {"hosts": hosts, "expires": time.time() + minutes * 60, "rid": rid}
            return True, ""
        code, res = self.propose(who, f"prioritise {', '.join(hosts)} for {minutes:g} min", apply, rids=[rid])
        res["ledger_id"] = rid
        return code, res

    def api_cancel_intent(self):
        if not self.intent:
            return 404, {"error": "no active intent"}
        self.intent_filters(self.intent["hosts"], add=False)
        self.decide("intent_cancelled", ", ".join(self.intent["hosts"]),
                    f"{time.strftime('%H:%M:%S')} priority for {', '.join(self.intent['hosts'])} cancelled by the user")
        if self.intent.get("rid"):
            self.ledger.stage(self.intent["rid"], "cancelled", "user (dashboard / API)", state="cancelled")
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
                          "auto_protect": bool(self.cfg["detect"].get("auto_protect")),
                          "classifier": self.watch.classifier_status()}),
            "recent_decisions": list(self.decisions)[-8:]}

    def api_flows(self):
        if not self.watch:
            return 404, {"error": "detector is off (config: detect.enabled)"}
        return 200, {"flows": self.watch.snapshot(), "corrections": self.watch.overrides,
                     "classifier": self.watch.classifier_status(),
                     "note": "header fields only (sizes, timing, direction, protocol); no payload is read"}

    def api_classifier(self, body):
        """Switch the live classifier: {"mode": "rules"} or {"mode": "ml"} (EXPERIMENTAL); "mode" may be left out.
        {"auto_protect": true|false} switches automatic protection on/off live (config file unchanged).
        {"release": true} also takes every AUTOMATIC protection away and restarts every flow's decision, so the
        classifier now in charge earns protection on its own (the classifier impact test switches arms this way;
        without it a flow protected under one classifier stays protected until it ends). User intents are kept."""
        if not self.watch:
            return 404, {"error": "detector is off (config: detect.enabled)"}
        ap = body.get("auto_protect")
        if ap is not None and not isinstance(ap, bool):
            return 400, {"error": "auto_protect must be true or false"}
        old = self.watch.mode
        mode = str(body.get("mode") or old)
        ok, err = self.watch.set_mode(mode)
        if not ok:
            return 400, {"error": err}
        if mode != old:
            self.decide("classifier", f"{old} -> {mode}",
                        f"{time.strftime('%H:%M:%S')} classifier switched from {old} to {mode} by "
                        f"{str(body.get('who', 'api'))[:20]}; each flow's decision restarts")
        if ap is not None and ap != bool(self.cfg["detect"].get("auto_protect")):
            # 4-arm test (Test page): automatic protection on in the ml arm, off in the auto / prio arms, in ONE run.
            # Live only: the config file is not changed, a restart goes back to the config's value.
            self.cfg["detect"]["auto_protect"] = ap
            self.decide("auto_protect", "on" if ap else "off",
                        f"{time.strftime('%H:%M:%S')} automatic protection switched {'on' if ap else 'off'} by "
                        f"{str(body.get('who', 'api'))[:20]} (live; config file unchanged)")
        released = []
        if body.get("release") is True:
            released = [self.rule_txt(r) for r in self.auto]
            if self.auto:
                ok, err = self.marker.set_group("auto", [])
                if not ok:
                    return 500, {"error": f"could not release automatic protection: {err}"}
                for r in self.auto:
                    if r.get("rid"):
                        self.ledger.stage(r["rid"], "released", f"classifier switched to {mode} (release)",
                                          state="released")
                self.auto = []
                self.decide("auto_release", ", ".join(released) + f" released: classifier {mode} starts fresh")
            self.watch.restart_decisions()
        return 200, {"status": "saved", "classifier": self.watch.classifier_status(), "released": released,
                     "auto_protect": bool(self.cfg["detect"].get("auto_protect"))}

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
        self.metrics_extra(p, now)
        self.metrics.append(p)
        if getattr(self, "history", None):
            self.history.record(p, self.cfg.get("name", ""))
        self.m_prev = cur
        self.metrics_log.write(json.dumps(p) + "\n")
        self.metrics_log.flush()

    def metrics_extra(self, p, now):
        """Dashboard v2 additions to the 1 s point: per-class CAKE telemetry (from the tc read above),
        what triggered a limit change, capacity estimate (lab) and the emulated line setting."""
        qt = getattr(self, "qtel", None)
        if qt:
            for k, d in self.dirs.items():
                ent = getattr(self, "qd_cache", {}).get(d.dev)
                qs = ent[1] if ent and now - ent[0] < 1.5 else None
                qt.ingest(k, qs, now, p["limit_mbit"].get(k))
            p["queue"] = {k: qt.history_cols(k) for k in self.dirs}
        prev = self.metrics[-1] if self.metrics else None
        if prev:
            ch = {}
            for k, d in self.dirs.items():
                a, b = (prev.get("limit_mbit") or {}).get(k), p["limit_mbit"].get(k)
                if a and b and abs(b - a) / a >= 0.01:
                    la = getattr(d, "last_action", None)
                    recent = [x for x in list(getattr(self, "decisions", []))[-6:]
                              if x["t"] >= now - 1.5 and x["event"] != "autorate"]
                    if la and now - la[0] <= 1.5:
                        why = "autorate: " + la[1]
                    elif recent:
                        why = recent[-1]["event"] + ": " + recent[-1]["detail"]
                    else:
                        why = "changed outside autorate (see receipts)"
                    ch[k] = {"from": a, "to": b, "trigger": why}
            if ch:
                p["limit_change"] = ch
        cfg = getattr(self, "cfg", None)
        if cfg and cfg["probe"].get("mode") == "veriqos" and hasattr(self, "train_est"):
            est = self.line_estimate(now)[0]
            p["capacity_mbit"] = {"down": round(est / 1000, 2) if est else None, "up": None}
        p["line_down_mbit"] = getattr(self, "line_known", None)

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
                     "history": bool(self.history), "dashboard": 2,
                     "run_id": self.run_ctx.run_id, "build": self.run_ctx.build,
                     "data_kind": runctx.data_kind(self.cfg),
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
                code, res = r.status, json.load(r)
        except Exception as e:                # line laptop off or unreachable: say so, change nothing
            return 502, {"error": f"line control at {url} not reachable: {e}"}
        v = res.get("down_mbit") if isinstance(res, dict) else None
        if code == 200 and v is not None and v != self.line_known:
            if method == "POST" or self.line_known is not None:
                self.run_ctx.add("line_step", {"line_mbit": v, "direction": "down",
                                               "note": "line laptop setting (emulated line)"}, source="line control")
            self.line_known = v
        return code, res

    # ---------------- dashboard v2: read-only views ----------------
    def note_skips(self, now):
        """Why automatic protection did NOT act on a flow that looks like a call or game (every 2 s)."""
        if not self.watch or now - self.last_skip_t < 2.0:
            return
        self.last_skip_t = now
        for s in self.watch.skip_reasons():
            self.ledger.skip(s["key"], s["reason"], f"{s['host']} looks like {s['label']}")
        have = {(r["host"], r["proto"], r["port"]) for r in self.auto}
        cands = self.watch.protect_candidates(AUTO_MIN_CONF, 1000)
        for i, r in enumerate(cands):
            if (r["host"], r["proto"], r["port"]) in have:
                continue
            k = f"{r['host']} {'udp' if r['proto'] == 17 else 'tcp'}:{r['port']}"
            if not self.cfg["detect"].get("auto_protect"):
                why = "automatic protection is disabled (detect.auto_protect = false)"
            elif now < self.safe_until:
                why = "safe mode: changes paused after repeated rollbacks"
            elif now < self.auto_pause_until:
                why = f"paused {self.auto_pause_until - now:.0f} s more after a guard switched priority off"
            elif self.intent and r["host"] in self.intent["hosts"]:
                why = "device already covered by a manual request"
            elif self.pending:
                why = "another change is being verified; retried next window"
            elif i >= AUTO_MAX_FLOWS:
                why = f"limit of {AUTO_MAX_FLOWS} automatically protected flows reached"
            else:
                continue
            self.ledger.skip(k, why, f"{r['host']} looks like {r['label']} (confidence {r['conf']:.2f})")

    def aux_loop(self):
        """Outside the shaping loop: read the priority rules back from the kernel every 2 s, so the ledger only
        shows 'installed' / 'traffic' when nftables confirms them."""
        while self.running:
            t0 = time.time()
            if self.cfg["marker"] == "nft":
                r = RUNNER.run(["nft", "-j", "list", "table", "inet", "veriqos"], timeout=2.0)
                doc, err = None, None
                if r.ok:
                    try:
                        doc = json.loads(r.out)
                    except ValueError:
                        err = "nft output not JSON"
                else:
                    err = ("table inet veriqos absent (no priority rules installed)"
                           if "No such file" in r.msg else (r.msg or "nft failed"))
                st = self.qtel.ingest_rules(doc, time.time(), err)
                self.ledger.confirm_from_kernel(st.get("rules") if doc is not None else None, "nft")
            else:
                self.qtel.rules = {"t": round(time.time(), 2), "rules": None,
                                   "error": "tc marker: filters are not read back by the dashboard"}
            time.sleep(max(0.5, 2.0 - (time.time() - t0)))

    def active_rules(self):
        out = []
        if self.intent:
            out += [{"host": h, "proto": 17, "port": None, "group": "intent", "rid": self.intent.get("rid")}
                    for h in self.intent["hosts"]]
        out += [dict(r, group="auto") for r in self.auto]
        return out

    def priority_for(self, addrs, flows):
        """Per-device and per-flow priority status from the controller's active rules + kernel rule counters."""
        rules = [r for r in self.active_rules() if r["host"] in addrs]
        kernel = {r.get("handle"): r for r in (self.qtel.rules.get("rules") or [])}
        krules = [r for r in kernel.values() if r.get("host") in addrs]
        entry = lambda rid: self.ledger.get(rid) if rid else None
        flow_rows = []
        for f in flows:
            m = [r for r in rules if rule_matches(r, f)]
            e = entry(m[0]["rid"]) if m else None
            flow_rows.append({"flow": f["flow"], "protected": bool(m),
                              "by": [{"group": r["group"], "rid": r.get("rid"),
                                      "scope": self.ledger_scope(r)} for r in m],
                              "state": e["state"] if e else None})
        manual = [r for r in rules if r["group"] == "intent"]
        auto = [r for r in rules if r["group"] == "auto"]
        if manual:
            mins = round((self.intent["expires"] - time.time()) / 60, 1)
            summary = f"Manual: all UDP of {', '.join(r['host'] for r in manual)} ({mins} min left)"
        elif auto:
            summary = f"Auto: {len(auto)} flow(s)"
        else:
            summary = "None (fair sharing)"
        covered = {r["host"] for r in manual}
        uncovered = [a for a in addrs if manual and a not in covered]
        return {"summary": summary, "rules": rules, "kernel_rules": krules, "flows": flow_rows,
                "pending": bool(self.pending and any(rid in self.pending.get("rids", ())
                                                     for rid in [r.get("rid") for r in rules])),
                "note": (f"Not covered by the manual request: {', '.join(uncovered)} (rules match one address)"
                         if uncovered else None)}

    @staticmethod
    def ledger_scope(r):
        from priority import scope
        return scope(r)

    def settings(self):
        g = globals()
        names = ["TICK_S", "VERIFY_S", "ROLLBACK_MARGIN_MS", "FAST_ABORT_MS", "LOSS_LIMIT_PCT", "GUARD_SOFT_PCT",
                 "GUARD_HARD_PCT", "MAX_INTENT_MIN", "SAFE_MODE_ROLLBACKS", "AUTO_MIN_CONF", "AUTO_MAX_FLOWS",
                 "AUTO_PAUSE_S", "LINE_DROP_GRACE_S", "FLOOR_SHARE", "FLOOR_BAD_S", "FLOOR_MIN_BACKLOG_B", "FLOOR_WAIT_MS", "BLOAT_MS", "MILD_MS",
                 "CLEAR_MS", "INTENT_LANE",
                 "START_FRACTION", "CEILING_FRACTION", "VERIFY_BUSY_LOAD", "SLOWER_BUSY_TICKS", "SLOWER_HOLD_S",
                 "MIN_OF_START", "RECOVER_STEP", "RECOVER_AFTER_CUT_S"]
        fw = {}
        if self.watch:
            import flowwatch
            fw = {"STREAK_NEEDED": flowwatch.STREAK_NEEDED, "RT_MIN_CONF": flowwatch.RT_MIN_CONF,
                  "UNSTICK_BULK_WINDOWS": flowwatch.UNSTICK_BULK_WINDOWS, "WINDOW_S": flowwatch.C.WINDOW_S,
                  "CLASSIFIER": self.watch.mode, "ML_UNKNOWN_BELOW": flowwatch.ML.UNKNOWN_BELOW,
                  "DISPLAY_S": self.watch.display_s}
        return {"controller": {n: g[n] for n in names}, "detector": fw,
                "features": {"autorate": bool(self.policy.get("autorate")), "detector": bool(self.watch),
                             "auto_protect": bool(self.cfg["detect"].get("auto_protect")),
                             "marker": self.cfg["marker"], "history": bool(self.history),
                             "experiment": self.policy.get("experiment"),
                             "safe_mode": time.time() < self.safe_until},
                "plan_mbit": {"down": self.a.plan_down, "up": self.a.plan_up},
                "min_mbit": {"down": self.a.min_down, "up": self.a.min_up},
                "floor_mbit": {k: round(getattr(d, "min_kbit", 0) / 1000, 2) for k, d in self.dirs.items()},
                "source": "live constants read from the running controller"}

    def api_health(self):
        now = time.time()
        hb = os.path.join(self.state_dir, "heartbeat.json")
        try:
            hb_age = round(now - os.path.getmtime(hb), 2)
        except OSError:
            hb_age = None
        w = self.watch
        if self.policy.get("experiment"):
            mode = f"experiment: {self.policy['experiment']}"
        elif now < self.safe_until:
            mode = "safe mode (changes paused)"
        else:
            mode = "adaptive (autorate on)" if self.policy.get("autorate") else "fixed limits (autorate off)"
        wd = runctx.watchdog_events(self.a.logdir)
        last_fb = next((e for e in reversed(wd or []) if e.get("event") in ("failsafe", "failsafe_failed", "recovered")), None)
        floor = None
        if self.priority_on():
            floor = {"active": True, "bad_seconds": dict((self.floor or {}).get("bad", {})), "need_bad_s": FLOOR_BAD_S,
                     "share": FLOOR_SHARE}
        return {"t": round(now, 2), "mode": mode, "policy": dict(self.policy),
                "heartbeat": {"age_s": hb_age, "expected_every_s": HEARTBEAT_EVERY_S, "watchdog_trips_after_s": 2.0,
                              "source": hb},
                "probe": {"mode": self.cfg["probe"].get("mode"), "last_reply_age_s": round(now - self.last_reply, 2),
                          "reflectors": getattr(self, "icmp_reflectors", None)},
                "detector": (None if not w else {"error": w.error, "windows_done": w.windows_done,
                                                  "last_window_age_s": (round(now - w.last_window_t, 1)
                                                                        if getattr(w, "last_window_t", None) else None),
                                                  "cpu_s": round(w.cpu_s, 2), "flows": len(w.flows)}),
                "inventory": (None if not self.inventory else {"polls": self.inventory.polls,
                                                                "errors": self.inventory.state.get("errors"),
                                                                "age_s": (round(now - self.inventory.state["t"], 1)
                                                                          if self.inventory.state.get("t") else None)}),
                "process": self.cpu.read(),
                "watchdog": {"log_found": wd is not None, "last": last_fb,
                             "recent": (wd or [])[-5:]},
                "kernel_limits": {k: {"controller_mbit": round(d.rate_kbit / 1000, 2),
                                      "kernel_mbit": ((self.qtel.latest.get(k) or {}).get("qdisc") or {}).get("kernel_limit_mbit"),
                                      "match": (self.qtel.latest.get(k) or {}).get("limit_match")}
                                  for k, d in self.dirs.items()},
                "floor": floor, "pending": self.pending["desc"] if self.pending else None,
                "last_sample_t": self.metrics[-1]["t"] if self.metrics else None}

    def device_names(self):
        """{ip: the name the dashboard shows}: dataset sessions recorded by the Test page get the same aliases."""
        if not self.inventory:
            return {}
        out = {}
        for d in self.inventory.snapshot().get("devices", []):
            name = d.get("alias") or d.get("name")
            for a in d.get("addrs", []):
                if name and a.get("ip"):
                    out[a["ip"]] = name
        return out

    def api_devices(self):
        inv = self.inventory.snapshot() if self.inventory else {"devices": [], "counts": {}, "errors": ["inventory off"]}
        flows = self.watch.snapshot() if self.watch else []
        for d in inv["devices"]:
            addrs = [a["ip"] for a in d["addrs"]]
            mine = [f for f in flows if f["home"] in addrs]
            pr = self.priority_for(addrs, mine)
            d["priority"] = {"summary": pr["summary"], "rules": len(pr["rules"]), "note": pr["note"]}
            d["flows"] = len(mine)
            d["probe"] = {k: {x: v.get(x) for x in ("available", "median_ms", "p95_ms", "reason", "t")}
                          for k, v in self.probes.latest(addrs).items()}
        inv["detector"] = bool(self.watch)
        return 200, inv

    def api_device(self, dev_id, window):
        if not self.inventory:
            return 404, {"error": "inventory off"}
        inv = self.inventory.snapshot()
        d = next((x for x in inv["devices"] if x["id"] == dev_id), None)
        if not d:
            return 404, {"error": "device not seen in the last 10 minutes"}
        addrs = [a["ip"] for a in d["addrs"]]
        flows = [f for f in (self.watch.snapshot() if self.watch else []) if f["home"] in addrs]
        span = {"10m": 600, "1h": 3600, "1d": 86400}.get(window, 600)
        last = self.metrics[-1] if self.metrics else {}
        return 200, {"device": d, "flows": flows, "priority": self.priority_for(addrs, flows),
                     "bytes": self.inventory.window_bytes(dev_id, span), "window": window,
                     "client_probe": self.probes.latest(addrs),
                     "gateway_probe": {"rtt_ms": last.get("rtt_ms"), "jitter_ms": last.get("jitter_ms"),
                                       "loss_pct": last.get("probe_loss_pct"), "t": last.get("t"),
                                       "scope": "gateway-wide: the gateway's own probe to its reflectors, not this device",
                                       "mode": self.cfg["probe"].get("mode")},
                     "detector": bool(self.watch),
                     "corrections": self.watch.overrides if self.watch else {}}

    def api_queue_view(self, since):
        snap = self.qtel.snapshot(since)
        snap["limits_mbit"] = {k: round(d.rate_kbit / 1000, 2) for k, d in self.dirs.items()}
        snap["cake_opts"] = {"down": self.cfg["cake_down_opts"], "up": self.cfg["cake_up_opts"]}
        snap["devs"] = {k: d.dev for k, d in self.dirs.items()}
        snap["lane"] = {"priority": INTENT_LANE, "tin": INTENT_TIN}
        snap["per_device"] = {"available": False,
                              "reason": "CAKE reports per-class (tin) totals only. Host isolation (dual-dsthost / "
                                        "dual-srchost) keeps per-host state in the kernel but does not export it, so "
                                        "exact per-device backlog, drops and queue wait are not measured. "
                                        "Proposed instrumentation: docs/DASHBOARD_METRICS.md section 6."}
        return 200, snap

    def api_priority(self):
        snap = self.ledger.snapshot()
        snap["active_rules"] = [dict(r, scope=self.ledger_scope(r)) for r in self.active_rules()]
        snap["kernel"] = self.qtel.rules
        snap["settings"] = self.settings()
        snap["auto_protect"] = bool(self.cfg["detect"].get("auto_protect"))
        snap["checking"] = self.pending["desc"] if self.pending else None
        return 200, snap

    def api_run(self):
        pts = list(self.metrics)
        run = self.run_ctx.snapshot()
        steps = [e for e in run["events"] if e["kind"] == "line_step"]
        now = time.time()
        run["adaptation"] = runctx.adaptation(pts, steps)
        run["limit_changes"] = runctx.limit_changes(pts, steps, now)
        run["fairness"] = runctx.fairness_extra(pts, now=now)
        run["rate_changes"] = [{"t": p["t"], **{k: v for k, v in p["limit_change"].items()}}
                               for p in pts if p.get("limit_change")][-60:]
        run["last_sample_t"] = pts[-1]["t"] if pts else None
        run["capacity"] = {"down": "packet-train estimate (lab echo server)" if self.cfg["probe"].get("mode") == "veriqos"
                           else "unavailable: no independent capacity measurement in real-router mode (no train server)",
                           "up": "unavailable: no upload capacity probe"}
        return 200, run

    def api_export(self, window, fmt):
        span = {"10m": 600, "1h": 3600, "1d": 86400}.get(window)
        if not span:
            try:
                span = max(60.0, min(86400.0, float(window)))
            except ValueError:
                return 400, {"error": "window must be 10m, 1h, 1d or seconds"}
        now = time.time()
        run = self.run_ctx.snapshot()
        meta = {"run_id": run["run_id"], "build": run["build"], "topology": run["topology"],
                "data_kind": run["topology"]["data_kind"], "window": window, "start": now - span, "end": now,
                "harness_events": run["events"]}
        if self.history:
            self.history.flush()
            cols, rows, ev = self.history.export_rows(now - span, now)
            meta["store"] = "history file (1 s rows)"
        else:
            from history import COLS
            cols = ["t", *COLS]
            rows = [[p["t"]] + [f(p) for f in COLS.values()] for p in list(self.metrics) if p["t"] > now - span]
            ev = [(r["t"], r["event"], r["receipt"]) for r in list(self.receipts) if r["t"] > now - span]
            meta["store"] = "memory (last 10 min only; history is off)"
        return runctx.export(meta, cols, rows, ev, HISTORY_UNITS, fmt)

    def device_ips(self):
        if not self.inventory:
            return {}
        return {a["ip"]: d["id"] for d in self.inventory.snapshot()["devices"] for a in d["addrs"]}

    def api_client_probe(self, client_ip, body):
        if not any(ipaddress.ip_address(client_ip) in n for n in self.lan):
            return 403, {"error": "client probes are accepted from home devices only"}
        rep, err = clientprobe.validate(body)
        if err:
            return 400, {"error": err}
        r = self.probes.add(client_ip, rep)
        r["device"] = self.device_ips().get(client_ip)
        return 200, r

    # ---------------- main loop ----------------
    def loop(self):
        self.start_probes()
        if self.cfg["detect"].get("enabled"):
            from flowwatch import FlowWatch
            side = self.cfg["detect"].get("side", "wan")
            dev = self.cfg["up_dev"] if side == "wan" else self.cfg["lan_dev"]
            self.watch = FlowWatch(dev, self.lan, self.state_dir, side=side,
                                   classifier=self.cfg["detect"].get("classifier", "rules"),
                                   ml_model=self.cfg["detect"].get("ml_model"),
                                   display_s=self.cfg["detect"].get("display_s", 5.0))
            if self.watch.ml_error:
                print(self.watch.ml_error)
            self.watch.start()
            self.flow_log = open(os.path.join(self.a.logdir, "flows.jsonl"), "w")
        folder, uid, gid = datarec.resolve_dir(self.cfg.get("dataset_dir"), getattr(self.a, "config", None))
        self.datarec = datarec.DatasetRecorder(
            folder, self.lan, uid, gid,
            error=None if self.watch else "dataset recording needs the live detector (detect.enabled: true)")
        if self.watch:
            self.watch.tap = self.datarec.feed
            threading.Thread(target=self.datarec.run, daemon=True).start()
        bind = self.cfg.get("api_bind", "127.0.0.1")
        own_api = f"http://{'127.0.0.1' if bind in ('0.0.0.0', '', '::') else bind}:{int(self.cfg.get('api_port', 8080))}"
        self.abtest = abtest.AbTest(os.path.join(os.path.dirname(folder), "veriqos-runs"), own_api, uid, gid,
                                    datarec=self.datarec, aliases=self.device_names)
        self.evaluator = evaluator.Evaluator(os.path.join(os.path.dirname(folder), "veriqos-runs"), self.abtest,
                                             uid, gid)
        if self.cfg.get("inventory", {}).get("enabled", True) and not RUNNER.remote:
            inv = self.cfg.get("inventory", {})
            self.inventory = Inventory(self.cfg["lan_dev"], self.lan, self.state_dir, RUNNER,
                                       flows_fn=(self.watch.snapshot if self.watch else (lambda: [])),
                                       leases_path=inv.get("leases"), history=self.history,
                                       site=self.cfg.get("name", ""), wifi=inv.get("wifi"))
            self.inventory.start()
        threading.Thread(target=self.aux_loop, daemon=True).start()
        self.decide("start", f"plan {self.a.plan_down}/{self.a.plan_up} Mbit/s; "
                             f"start limits {self.dirs['down'].rate_kbit/1000:.1f}/{self.dirs['up'].rate_kbit/1000:.1f}; "
                             f"floor {self.dirs['down'].min_kbit/1000:.1f}/{self.dirs['up'].min_kbit/1000:.1f}")
        nxt, warned = time.time(), False
        while self.running:
            now = time.time()
            if now < nxt:
                time.sleep(nxt - now)
            now = time.time()
            with self.lock:
                samples, self.samples = self.samples, []
                if samples:                   # CTRL-02: mostly ping replies this tick = one delay for both directions
                    self.delay_shared = 2 * sum(1 for s in samples if len(s) > 2 and s[2]) > len(samples)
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
                    self.decide("intent_expired", ", ".join(self.intent["hosts"]),
                                f"{time.strftime('%H:%M:%S')} priority for {', '.join(self.intent['hosts'])} "
                                f"EXPIRED (time limit reached) -> rule removed, back to fair sharing")
                    if self.intent.get("rid"):
                        self.ledger.stage(self.intent["rid"], "expired", "controller timer", state="expired")
                    self.intent = None
                self.note_skips(now)
            nxt += TICK_S

    def shutdown(self):
        """Known safe state: CAKE stays on at the last speed limit; intents removed."""
        with self.lock:
            self.marker.clear_all()
            if self.watch:
                self.watch.running = False
            if self.datarec:
                self.datarec.shutdown()          # sessions still running are saved, noted as cut short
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

        def client_ip(self):
            ip = self.client_address[0]
            return ip[7:] if ip.startswith("::ffff:") else ip       # IPv4 seen through an IPv6 socket

        def send_bytes(self, data, ctype, filename=None):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(data)

        def abtest_get(self, u):
            t = getattr(ctl, "abtest", None)
            if u.path == "/abtest/ping":                 # the browser probe's "hop" target: answer at once
                return self.reply(200, {"t": time.time()})
            if not t:
                return self.reply(503, {"error": "the controller is starting"})
            name = urllib.parse.parse_qs(u.query).get("run", [""])[0]
            if u.path == "/abtest-state":
                you = self.client_ip()
                return self.reply(200, t.state(you if datarec.C.is_home(you, getattr(ctl, "lan", None) or []) else None))
            if u.path == "/abtest/zip":
                data = t.zip_bytes(name)
                return self.send_bytes(data, "application/zip", f"{name}.zip") if data else \
                    self.reply(404, {"error": "no such run"})
            if u.path == "/abtest/report":
                text = t.report_text(name)
                return self.send_bytes(text.encode(), "text/plain; charset=utf-8") if text else \
                    self.reply(404, {"error": "no report for this run yet"})
            if u.path == "/abtest/compare":              # the dashboard's Comparison graphs (finished runs only)
                return self.reply(*t.compare(name))
            if u.path == "/abtest/history":              # the Test page's "Tests so far" table
                return self.reply(*t.history())
            return self.reply(404, {"error": "not found"})

        def abtest_post(self):
            t = getattr(ctl, "abtest", None)
            if not t:
                return self.reply(503, {"error": "the controller is starting"})
            u = urllib.parse.urlsplit(self.path)
            n = int(self.headers.get("Content-Length", 0) or 0)
            if u.path == "/abtest/upload":               # raw file: the webrtc-internals dump
                if n <= 0 or n > abtest.MAX_UPLOAD:
                    return self.reply(400, {"error": f"file must be 1 byte to {abtest.MAX_UPLOAD // 2 ** 20} MB"})
                q = urllib.parse.parse_qs(u.query)
                return self.reply(*t.upload(q.get("role", ["call"])[0], self.rfile.read(n), q.get("tag", [None])[0],
                                             q.get("run", [None])[0]))
            if n > 512 * 1024:
                return self.reply(413, {"error": "report too large"})
            try:
                b = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self.reply(400, {"error": "bad JSON"})
            you = self.client_ip()
            home = you if datarec.C.is_home(you, getattr(ctl, "lan", None) or []) else None
            fn = {"/abtest/start": t.start, "/abtest/stop": t.stop, "/abtest/rate": t.rate,
                  "/abtest/probe": lambda body: t.probe(you, body),
                  "/abtest/join": lambda body: t.join(home, body)}.get(u.path)     # the cloud game page
            return self.reply(*fn(b)) if fn else self.reply(404, {"error": "not found"})

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            if u.path in ("/", "/dashboard", "/queues", "/dataset", "/test", "/cloudgame", "/demo"):  # dashboard pages
                try:
                    page_path = os.path.join(os.path.dirname(DASHBOARD), {"/queues": "queues.html",
                                             "/dataset": "dataset.html", "/test": "test.html",
                                             "/cloudgame": "cloudgame.html", "/demo": "demo.html"}.get(u.path, "dashboard.html"))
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
            if u.path in ("/dashboard-v2.js", "/theme.css"):     # the shared script and the pages' shared theme
                name = u.path[1:]
                try:
                    with open(os.path.join(os.path.dirname(DASHBOARD), name), "rb") as f:
                        js = f.read()
                except OSError:
                    return self.reply(404, {"error": f"{name} missing"})
                self.send_response(200)
                self.send_header("Content-Type", "text/css; charset=utf-8" if name.endswith(".css") else "text/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(js)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return self.wfile.write(js)
            if u.path == "/dataset-state":               # outside the lock: datarec has its own; file read only
                code, terminal = recordingview.read(ctl.state_dir)
                dash = ctl.datarec.state() if getattr(ctl, "datarec", None) else \
                    {"available": False, "error": "the controller is starting"}
                you = self.client_address[0]
                you = you[7:] if you.startswith("::ffff:") else you   # IPv4 seen through an IPv6 socket
                you = you if datarec.C.is_home(you, getattr(ctl, "lan", None) or []) else None  # only a home device can record itself
                return self.reply(code, dict(terminal, dashboard=dash, you=you))   # the page picks "this device"
            if u.path.startswith("/abtest"):             # the Test page (abtest.py): own lock, outside ctl.lock
                return self.abtest_get(u)
            if u.path == "/evaluate" or u.path.startswith("/eval/"):   # the Evaluator page: own lock
                ev = getattr(ctl, "evaluator", None)
                if not ev:
                    return self.reply(503, {"error": "the controller is starting"})
                code, ctype, data, fname = ev.http_get(u.path, urllib.parse.parse_qs(u.query))
                if ctype == "application/json":
                    return self.reply(code, json.loads(data))
                return self.send_bytes(data, ctype, fname)
            if u.path == "/queue-state":
                host = urllib.parse.parse_qs(u.query).get("host", [None])[0]
                return self.reply(*queueview.inspect(ctl, RUNNER, host))
            if u.path == "/line":                        # outside the lock: it waits on the network
                return self.reply(*ctl.line_proxy("GET"))
            qs = urllib.parse.parse_qs(u.query)
            arg = lambda k, d=None: qs.get(k, [d])[0]
            if u.path == "/export":                      # outside the lock: may read the history file
                res = ctl.api_export(arg("window", "10m"), arg("format", "json"))
                if isinstance(res[0], int):
                    return self.reply(*res)
                ctype, text = res
                data = text.encode()
                self.send_response(200)
                self.send_header("Content-Type", ctype + "; charset=utf-8")
                self.send_header("Content-Disposition",
                                 f'attachment; filename="veriqos-{ctl.run_ctx.run_id}-{arg("window", "10m")}.'
                                 f'{"csv" if "csv" in ctype else "json"}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                return self.wfile.write(data)
            if u.path == "/device-history":              # outside the lock: History / inventory have their own
                dev, w = arg("id", ""), arg("window", "10m")
                if w == "10m" or not ctl.history:
                    pts = ctl.inventory.series(dev) if ctl.inventory else []
                    res = {"window_s": 600, "points": pts, "store": "memory, 2 s samples", "start": time.time() - 600,
                           "end": time.time()}
                else:
                    res = ctl.history.device_series(dev, w)
                    res["store"] = "history file, 10 s rows"
                ips = [a for a, d in ctl.device_ips().items() if d == dev]
                if w == "10m" or not ctl.history:
                    res["probes"] = ctl.probes.series(ips, since=time.time() - 600)
                else:
                    res["probes"] = ctl.history.probe_series(ips, w)["reports"]
                return self.reply(200, res)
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
                elif u.path == "/devices":
                    self.reply(*ctl.api_devices())
                elif u.path == "/device":
                    self.reply(*ctl.api_device(arg("id", ""), arg("window", "10m")))
                elif u.path == "/queue-view":
                    try:
                        since = float(arg("since", "0"))
                    except ValueError:
                        since = 0.0
                    self.reply(*ctl.api_queue_view(since))
                elif u.path == "/priority":
                    self.reply(*ctl.api_priority())
                elif u.path == "/settings":
                    self.reply(200, ctl.settings())
                elif u.path == "/health":
                    self.reply(200, ctl.api_health())
                elif u.path == "/run":
                    self.reply(*ctl.api_run())
                else:
                    self.reply(404, {"error": "not found"})

        def do_POST(self):
            if self.path.startswith("/abtest/"):          # own body limits (probe batches, file upload), own lock
                return self.abtest_post()
            if self.path in ("/eval/start", "/eval/stop"):  # the Evaluator page: own lock
                ev = getattr(ctl, "evaluator", None)
                b = self.body()
                if not ev or b is None:
                    return self.reply(503 if not ev else 400, {"error": "the controller is starting" if not ev else "bad JSON"})
                return self.reply(*ev.http_post(self.path, b))
            b = self.body()
            if b is None:
                return self.reply(400, {"error": "bad JSON"})
            if self.path == "/line":
                return self.reply(*ctl.line_proxy("POST", b))
            if self.path in ("/dataset/start", "/dataset/stop", "/dataset/mark", "/dataset/delete"):   # own lock
                if not getattr(ctl, "datarec", None):
                    return self.reply(503, {"error": "the controller is starting"})
                fn = {"/dataset/start": ctl.datarec.start, "/dataset/stop": ctl.datarec.stop,
                      "/dataset/mark": ctl.datarec.mark, "/dataset/delete": ctl.datarec.delete}[self.path]
                return self.reply(*fn(b))
            if self.path == "/client-probe":             # outside the controller lock: own lock
                return self.reply(*ctl.api_client_probe(self.client_address[0], b))
            if self.path == "/device-alias":
                if not ctl.inventory or not str(b.get("id", "")).startswith(("mac:", "ip:")):
                    return self.reply(400, {"error": "give the device id from /devices"})
                ctl.inventory.set_alias(str(b["id"])[:60], b.get("alias", ""))
                return self.reply(200, {"status": "saved"})
            if self.path == "/run/event":
                e, err = ctl.run_ctx.add(str(b.get("kind", "")), b, source=str(b.get("who", "harness")))
                if err:
                    return self.reply(400, {"error": err})
                if getattr(ctl, "history", None):
                    ctl.history.event(e["t"], "run_" + e["kind"], json.dumps(e), ctl.cfg.get("name", ""))
                return self.reply(200, e)
            with ctl.lock:
                if self.path == "/policy":
                    self.reply(*ctl.api_policy(b))
                elif self.path == "/intent":
                    self.reply(*ctl.api_intent(b))
                elif self.path == "/experiment":
                    self.reply(*ctl.api_experiment(b))
                elif self.path == "/correct":
                    self.reply(*ctl.api_correct(b))
                elif self.path == "/classifier":
                    self.reply(*ctl.api_classifier(b))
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
    share = float(cfg.get("floor_of_start", MIN_OF_START))
    for k, plan, m in (("down", a.plan_down, a.min_down), ("up", a.plan_up, a.min_up)):
        # CTRL-02: the floor really used, for tools/ctrl01_live_check.py (I3)
        cfg[f"effective_min_{k}_mbit"] = round(effective_min_kbit(plan * 1000 * START_FRACTION, m * 1000, share) / 1000, 2)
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
