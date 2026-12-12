#!/usr/bin/env python3
"""Real-network A/B test of "Prioritise my call / my device" (runbook: docs/INTENT_AB_TEST.md).

Runs on the gateway laptop (or any device on VeriQoS-Lab); needs only the dashboard API, no sudo.
While four real apps run at once (video call, YouTube, game, big download), it switches the gateway
between settings ("arms") on a timer and records what the gateway saw:

  off   VeriQoS off: CAKE removed, the network's normal queues      (POST /experiment {"mode": "none"})
  auto  VeriQoS on, no priority                                      (POST /experiment {"mode": "auto"})
  prio  VeriQoS on + "Prioritise my call" for the chosen device(s)   (auto, then POST /intent)
  rules VeriQoS on + automatic protection, rules classifier         (POST /classifier {"mode": "rules", "release": true})
  ml    VeriQoS on + automatic protection, ML classifier            (POST /classifier {"mode": "ml", "release": true})
The rules/ml arms are the classifier impact test (docs/IMPACT_TEST_PLAN.md): --arms off,rules,ml, with
detect.auto_protect = true. Each switch releases the previous arm's automatic protections, so nothing carries over.
4-arm test (--arms off,auto,ml,prio; the Test page's "full" preset): classifier and priority arms in one run. The
arms switch automatic protection live (POST /classifier {"auto_protect": true|false}): on in ml, off in auto/prio
(and off), and it is put back as it was when the run ends. Needs a gateway with that API (preflight checks it).

With --fixed D,U the "auto" and "prio" arms use a FIXED CAKE limit (POST /experiment {"mode": "fixed"}) instead of
autorate. Set it below the line's real speed so the queue forms in CAKE, where priority can act; with autorate
or a limit above the line, the queue sits upstream (phone, ISP) and priority cannot change anything.

Each round runs every arm once, in a rotated order (so a slow drift of the line hits all arms alike).
Each phase: switch, wait --settle-s (not scored), score the rest. The client probes (tools/ab_probe.py)
and the call's own WebRTC stats are recorded on the devices; tools/intent_ab_report.py joins everything.

  python3 tools/intent_ab.py --network hotspot \
      --device call=10.42.0.23 --device game=10.42.0.31 --device stream=10.42.0.40 --device bulk=10.42.0.12 \
      --prioritise call

The console does not say which arm is running (observers stay blind); --show-arms prints it.
Output: ~/veriqos-runs/intent-ab-<network>-<time>/ (setup.json, phases.json, samples.jsonl, per-phase
gateway metrics, observations.csv to fill in). Everything is MEASURED; nothing is computed here.
"""
import argparse, csv, json, math, os, subprocess, sys, time, urllib.error, urllib.request

ARMS = {"off": "VeriQoS off (normal queues)", "auto": "VeriQoS on, no priority",
        "prio": "VeriQoS on + Prioritise my call",
        "rules": "VeriQoS on + automatic protection (rules)", "ml": "VeriQoS on + automatic protection (ML)",
        "cake": "Plain CAKE, fixed limit (typed-in speed)", "cakemid": "Plain CAKE, compromise limit",
        "cakelow": "Plain CAKE, safe low limit"}
CLASSIFIER_ARMS = ("rules", "ml")
CAKE_ARMS = ("cake", "cakemid", "cakelow")  # line-drop test (docs/LINE_DROP_TEST.md): plain CAKE, no VeriQoS control
TC_SNAP_S = 30.0                     # line-drop test: save 'tc -s qdisc' this often (and at every step)
LINEQ_S = 1.0                        # line-drop test: read the emulated line's queue (netem backlog) this often
IFB_DEV = os.environ.get("IFB_DEV", "ifbvq0")   # the emulated line's device (tools/wan_cap.sh)
FLOOR_MARGIN = 0.9                   # VeriQoS's lowest limit must be <= 90% of the slow line, or it cannot follow it
WAN_CAP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wan_cap.sh")


def line_drop(arms):
    """Line-drop test: plain-CAKE arms next to VeriQoS. Then --fixed is the 'cake' arm's limit and the auto/prio
    arms always use autorate (the point of the test)."""
    return any(a in CAKE_ARMS for a in arms)


def parse_steps(text, phase_s=None):
    """'0:10,120:5,240:10' -> [(0.0, 10.0), (120.0, 5.0), (240.0, 10.0)]: emulated line speed (Mbit/s) from that
    second of every scored phase. None/'' -> []."""
    if not text:
        return []
    try:
        steps = sorted((float(a), float(b)) for a, b in (x.split(":") for x in text.split(",") if x.strip()))
    except ValueError:
        raise SystemExit(f"--line-steps wants SECOND:MBIT,... e.g. 0:10,120:5,240:10 (got {text!r})")
    if not steps or steps[0][0] != 0:
        raise SystemExit("--line-steps must start at second 0")
    if any(b <= 0 for _, b in steps) or len({a for a, _ in steps}) != len(steps):
        raise SystemExit("--line-steps: speeds must be > 0 and each second used once")
    if phase_s is not None and steps[-1][0] >= phase_s:
        raise SystemExit(f"--line-steps: the last step ({steps[-1][0]:g} s) must be inside the phase ({phase_s} s)")
    return steps


def mixed(arms):
    """4-arm test: classifier arms (automatic protection on) and auto/prio (or plain-CAKE) arms (off) in one run. The
    arms switch automatic protection live (POST /classifier {"auto_protect": ...}), so the config's value does not
    matter."""
    return any(a in CLASSIFIER_ARMS for a in arms) and any(a in ("auto", "prio") + CAKE_ARMS for a in arms)


def same_device(a):
    """One-laptop test (docs/ONE_LAPTOP_TEST.md): the call and the download/upload run on the SAME laptop. Plain CAKE
    and automatic protection may then share a run, and the line may stay constant (no --line-steps)."""
    return bool(getattr(a, "same_device", False))
OBS_COLS = ["phase", "planned_start", "call_quality_1to5", "call_freeze_or_robot_voice", "youtube_quality",
            "youtube_buffering", "game_lag_1to5", "notes"]


class Api:
    def __init__(self, base, timeout=5):
        self.base, self.timeout = base.rstrip("/"), timeout
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # local gateway: no proxy

    def call(self, method, path, body=None):
        """-> (status, json). Network errors raise OSError."""
        req = urllib.request.Request(self.base + path, method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=self.timeout) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.load(e)
            except ValueError:
                return e.code, {"error": str(e)}

    def get(self, path):
        code, js = self.call("GET", path)
        if code != 200:
            raise OSError(f"GET {path}: HTTP {code} {js}")
        return js

    def retry(self, method, path, body=None, tries=20, wait=1.0):
        """Retry while the controller is busy checking another change (HTTP 409)."""
        for i in range(tries):
            code, js = self.call(method, path, body)
            if code != 409:
                return code, js
            time.sleep(wait)
        return code, js


def rotation(arms, rnd):
    """Round r runs the arms rotated by r (Latin square): each arm takes every position equally often."""
    k = rnd % len(arms)
    return arms[k:] + arms[:k]


def parse_fixed(text):
    """'8.5,4' -> (8.5, 4.0); None/'' -> None."""
    if not text:
        return None
    try:
        d, u = (float(x) for x in text.split(","))
    except ValueError:
        raise SystemExit(f"--fixed wants DOWN,UP in Mbit/s, e.g. 8.5,4 (got {text!r})")
    if d <= 0 or u <= 0:
        raise SystemExit("--fixed limits must be > 0")
    return d, u


def wan_cap_rate(path, mbit):
    """Run  tools/wan_cap.sh rate MBIT  -> (ok, message). The dashboard runs as root; the command line tool needs
    passwordless sudo (sudo -n) for this one script."""
    cmd = [path, "rate", format(mbit, "g")]
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        cmd = ["sudo", "-n"] + cmd
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return p.returncode == 0, (p.stdout.strip() or p.stderr.strip())[-200:]
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)[:200]


def default_mid(a):
    """Compromise arm, rule fixed before data: the mean of the typed-in and the safe-low limit (each direction),
    unless --fixed-mid is given."""
    hi, lo = parse_fixed(a.fixed), parse_fixed(getattr(a, "fixed_low", None))
    if not getattr(a, "fixed_mid", None) and hi and lo:
        a.fixed_mid = f"{round((hi[0] + lo[0]) / 2, 2):g},{round((hi[1] + lo[1]) / 2, 2):g}"
    return a.fixed_mid


def check_line_drop(a, arms):
    """Line-drop test settings -> list of problems that stop the run. With line steps it also sets the emulated
    line to its first speed (harmless: the normal speed), which proves wan_cap.sh works before the apps start."""
    stop = []
    fixed, low = parse_fixed(a.fixed), parse_fixed(getattr(a, "fixed_low", None))
    if "cake" in arms and not fixed:
        stop.append("the 'cake' arm needs --fixed DOWN,UP (the speed a user would type in, e.g. 8.5,3)")
    if "cakelow" in arms and not low:
        stop.append("the 'cakelow' arm needs --fixed-low DOWN,UP (a limit safe for the slow line, e.g. 4.5,3; "
                    "pick it with tools/line_calibrate.py)")
    if "cakemid" in arms and not parse_fixed(getattr(a, "fixed_mid", None)):
        stop.append("the 'cakemid' arm needs --fixed-mid DOWN,UP (the compromise: the mean of --fixed and --fixed-low)")
    if line_drop(arms) and any(x in CLASSIFIER_ARMS for x in arms) and not same_device(a):
        stop.append("do not mix the plain-CAKE arms with the rules/ml arms")
    steps = parse_steps(getattr(a, "line_steps", None), a.phase_s)
    if steps:
        if any(at < a.settle_s for at, _ in steps[1:]):
            stop.append(f"--line-steps: change the speed only after the first {a.settle_s} s (not scored) of a phase")
        ok, msg = wan_cap_rate(getattr(a, "wan_cap", None) or WAN_CAP, steps[0][1])
        if not ok:
            stop.append(f"cannot set the emulated line ({msg or 'no output'}): turn it on first with "
                        f"'sudo tools/wan_cap.sh on {steps[0][1]:g}'")
    elif line_drop(arms) and not same_device(a):
        stop.append("the line-drop test needs --line-steps (e.g. 0:10,120:5,240:10) and the emulated line on")
    return stop


def check_floor(settings, a, arms, force=False):
    """Line-drop test, from the gateway's GET /settings -> list of problems that stop the run. VeriQoS never shapes
    below its floor (the higher of min_*_mbit and floor_of_start x the start limit), so a floor above the slow line
    makes it act like fixed CAKE there; a fixed CAKE limit below min_*_mbit would be raised to it without notice."""
    stop = []
    steps = parse_steps(getattr(a, "line_steps", None), a.phase_s)
    if not steps or not (line_drop(arms) or same_device(a) or force):   # force: the Evaluator page's line steps
        return stop
    low_line = min(m for _, m in steps)
    floor = (settings.get("floor_mbit") or {}).get("down")
    cfg_min = (settings.get("min_mbit") or {}).get("down")
    if any(x in arms for x in ("auto", "prio", "ml", "rules")) and floor is not None and floor > FLOOR_MARGIN * low_line:
        stop.append(f"VeriQoS's lowest download limit is {floor:g} Mbit/s, above {FLOOR_MARGIN:g} x the slow line "
                    f"({low_line:g}): set min_down_mbit to about {max(0.5, round(low_line / 3, 1)):g} and "
                    f"floor_of_start to 0.05 in the gateway config, then restart VeriQoS")
    for arm, lim in (("cake", a.fixed), ("cakemid", getattr(a, "fixed_mid", None)),
                     ("cakelow", getattr(a, "fixed_low", None))):
        f = parse_fixed(lim)
        if arm in arms and f and cfg_min is not None and f[0] < cfg_min:
            stop.append(f"the {arm} limit {f[0]:g} is below the config's min_down_mbit {cfg_min:g}, so the gateway "
                        f"would raise it: lower min_down_mbit in the gateway config and restart VeriQoS")
    return stop


def arm_names(fixed, fixed_low=None, drop=False, fixed_mid=None):
    if drop:
        out = dict(ARMS)
        out["auto"], out["prio"] = "VeriQoS on (autorate), no priority", "VeriQoS on (autorate) + Prioritise my call"
        if fixed:
            out["cake"] = f"Plain CAKE fixed {fixed[0]:g}/{fixed[1]:g} Mbit/s"
        if fixed_low:
            out["cakelow"] = f"Plain CAKE safe-low {fixed_low[0]:g}/{fixed_low[1]:g} Mbit/s"
        if fixed_mid:
            out["cakemid"] = f"Plain CAKE compromise {fixed_mid[0]:g}/{fixed_mid[1]:g} Mbit/s"
        return out
    if not fixed:
        return dict(ARMS)
    lim = f"fixed {fixed[0]:g}/{fixed[1]:g} Mbit/s"
    return {"off": ARMS["off"], "auto": f"VeriQoS {lim}, no priority",
            "prio": f"VeriQoS {lim} + Prioritise my call",
            "rules": f"VeriQoS {lim} + automatic protection (rules)",
            "ml": f"VeriQoS {lim} + automatic protection (ML)"}


def same_device_names(fixed, steps):
    """One-laptop test: constant line = every shaped arm at the same fixed limit (so only protection differs);
    changing line = plain CAKE at the typed-in limit, VeriQoS arms on autorate."""
    lim = f"{fixed[0]:g}/{fixed[1]:g} Mbit/s" if fixed else "?"
    vq = "VeriQoS (autorate)" if steps else f"VeriQoS fixed {lim}"
    return {"off": ARMS["off"], "cake": f"Plain CAKE fixed {lim}", "auto": f"{vq}, no priority",
            "ml": f"{vq} + automatic protection (ML)", "rules": f"{vq} + automatic protection (rules)",
            "prio": f"{vq} + Prioritise my call"}


def parse_devices(items):
    roles = {}
    for it in items:
        if "=" not in it:
            raise SystemExit(f"--device wants role=ip, got {it!r}")
        role, ips = it.split("=", 1)
        roles[role.strip()] = [x.strip() for x in ips.split(",") if x.strip()]
    return roles


QUIC_PORT = 443          # UDP to remote port 443 = QUIC (HTTP/3): a browser download, not a call (header fields only)
QUIC_MIN_KBPS = 300      # ...counted when the flow carries at least this much


def laptop_flows(flows, ips):
    """One-laptop test: the call laptop's traffic by protocol, from the detector's flow list (GET /flows; header
    fields only). "quic" = UDP flows to remote port 443 carrying >= QUIC_MIN_KBPS: a download or video over HTTP/3.
    "Prioritise my call" puts ALL of the laptop's UDP in the priority lane, so such a flow would get priority too."""
    out = {"udp_kbps": 0.0, "tcp_kbps": 0.0, "quic_kbps": 0.0, "n_quic": 0}
    for f in flows:
        if f.get("home") not in ips:
            continue
        k = float(f.get("kbit_s") or 0.0)
        if f.get("proto") == "udp":
            out["udp_kbps"] += k
            if f.get("remote_port") == QUIC_PORT and k >= QUIC_MIN_KBPS:
                out["quic_kbps"] += k
                out["n_quic"] += 1
        elif f.get("proto") == "tcp":
            out["tcp_kbps"] += k
    return {k: round(v, 1) for k, v in out.items()}


GAME_MIN_KBPS = 300.0     # a UDP flow this busy on a player's device is taken as the game's stream
DL_MIN_KBPS = 1000.0      # TCP this busy on a player's device = its background download is running


def player_view(flows, ips):
    """Cloud game test: laptop_flows() plus what the detector says each player's device is doing (header fields
    only): "game" = the busiest UDP flow (the game's stream) with its label and confidence, "dl" = the label carrying
    most of the device's TCP, "labels" = kbit/s per label. Shown live on /cloudgame; the report counts how often
    the game was called a game and the download a download."""
    out = laptop_flows(flows, ips)
    labels, udp, tcp = {}, [], {}
    for f in flows:
        if f.get("home") not in ips:
            continue
        k = float(f.get("kbit_s") or 0.0)
        lab = str(f.get("shown_label") or f.get("label") or "unknown")
        labels[lab] = labels.get(lab, 0.0) + k
        if f.get("proto") == "udp":
            udp.append(f)
        elif f.get("proto") == "tcp":
            tcp[lab] = tcp.get(lab, 0.0) + k
    out["labels"] = {k: round(v, 1) for k, v in labels.items()}
    g = max(udp, key=lambda f: float(f.get("kbit_s") or 0.0), default=None)
    if g is not None and float(g.get("kbit_s") or 0.0) >= GAME_MIN_KBPS:
        ml = g.get("shown_ml") or g.get("ml") or {}
        conf = ml.get("conf") if isinstance(ml, dict) and ml.get("conf") is not None else g.get("shown_confidence")
        out["game"] = {"label": str(g.get("shown_label") or g.get("label") or "unknown"),
                       "conf": round(float(conf), 2) if isinstance(conf, (int, float)) else None,
                       "kbps": round(float(g.get("kbit_s") or 0.0), 1)}
    if sum(tcp.values()) >= DL_MIN_KBPS:
        out["dl"] = max(tcp.items(), key=lambda kv: kv[1])[0]
    return out


def role_rates(devices, roles):
    """/devices -> {role: rate dict} plus 'others' (every other device summed): extra load shows up."""
    out, other = {}, {"down_mbit": 0.0, "up_mbit": 0.0, "n_active": 0}
    for d in devices:
        ips = {a["ip"] for a in d.get("addrs", [])}
        rate = d.get("rate") or {}
        role = next((r for r, want in roles.items() if ips & set(want)), None)
        if role:
            out[role] = {"down_mbit": rate.get("down_mbit"), "up_mbit": rate.get("up_mbit"),
                         "source": rate.get("source"), "status": d.get("status"), "active": d.get("active"),
                         "signal_dbm": (d.get("wifi") or {}).get("signal_dbm")}
        elif d.get("active"):
            other["down_mbit"] += rate.get("down_mbit") or 0.0
            other["up_mbit"] += rate.get("up_mbit") or 0.0
            other["n_active"] += 1
    out["others"] = {k: round(v, 3) if isinstance(v, float) else v for k, v in other.items()}
    return out


class Runner:
    def __init__(self, a, api, out, log=print, clock=time.time, sleep=time.sleep):
        self.a, self.api, self.out, self.log, self.clock, self.sleep = a, api, out, log, clock, sleep
        self.roles = parse_devices(a.device)
        self.prio_hosts = [ip for r in a.prioritise.split(",") if r for ip in self.roles.get(r, [])]
        self.samples = open(os.path.join(out, "samples.jsonl"), "a")
        self.phases = []
        self.offset = 0.0           # gateway clock - this clock (s); 0 when this runs on the gateway
        self.fixed = parse_fixed(a.fixed)
        self.fixed_low = parse_fixed(getattr(a, "fixed_low", None))
        self.fixed_mid = parse_fixed(getattr(a, "fixed_mid", None))
        self.tc_cmd = ["tc", "-s", "qdisc", "show"]   # where the queue really is: saved during line-drop phases
        self.steps = parse_steps(getattr(a, "line_steps", None))
        self.wan_cap = getattr(a, "wan_cap", None) or WAN_CAP
        self.line_now = None        # emulated line speed set last (Mbit/s)
        self.stop = None            # optional threading.Event: the dashboard's Stop button (veriqos/abtest.py)
        self.current = None         # the phase running now: {"phase", "round", "arm", "t_switch", "phase_s", "settle_s"}
        self.on_phase = None        # optional callback(event "start"/"end", phase, round, phase_s): dataset recording
        self.auto_protect_before = None   # 4-arm test: the gateway's automatic protection before the run
        self.last_row = None        # the last poll (the Test page shows the one-laptop QUIC warning from it)
        self.players = list(getattr(a, "players", None) or [])   # two-player cloud game test (docs/CLOUD_GAME_2P_TEST.md)

    # -- helpers
    def gw_now(self):
        return self.clock() + self.offset

    def measure_offset(self):
        vals = []
        for _ in range(5):
            t1 = self.clock()
            t = float(self.api.get("/health")["t"])
            t2 = self.clock()
            vals.append((t2 - t1, t - (t1 + t2) / 2))
        vals.sort()
        self.offset = vals[0][1]                           # the fastest request has the smallest error
        return round(self.offset * 1000, 1), round(vals[0][0] * 1000, 1)

    def event(self, phase_name, note=""):
        try:
            self.api.call("POST", "/run/event", {"kind": "phase", "phase": phase_name, "note": note, "who": "intent_ab"})
        except OSError:
            pass

    def set_line(self, mbit):
        """Line-drop test: change the emulated line's speed (tools/wan_cap.sh rate). -> (ok, message)."""
        ok, msg = wan_cap_rate(self.wan_cap, mbit)
        if ok:
            self.line_now = mbit
        return ok, msg

    def tc_snapshot(self, idx, note):
        """Line-drop test: append 'tc -s qdisc show' (every qdisc's backlog, drops, rate) to tc_<phase>.txt, so the
        report can show where packets queued: the emulated line's netem, or CAKE."""
        try:
            p = subprocess.run(self.tc_cmd, capture_output=True, text=True, timeout=5)
            txt = p.stdout if p.returncode == 0 else f"ERROR {p.returncode}: {p.stderr.strip()[:200]}"
        except (OSError, subprocess.SubprocessError) as e:
            txt = f"ERROR: {e}"
        with open(os.path.join(self.out, f"tc_{idx:02d}.txt"), "a") as f:
            f.write(f"### t={self.gw_now():.2f} {note} line={self.line_now}\n{txt}\n")

    def line_queue(self, idx):
        """Line-drop test: append the emulated line's queue (netem backlog on the IFB) to lineq_<phase>.jsonl, once a
        second. The report uses it to spot a dip of the real hotspot: high delay while neither this queue nor CAKE's
        holds packets means the queue sat somewhere we do not control."""
        row = {"t": round(self.gw_now(), 2), "line": self.line_now}
        try:
            p = subprocess.run(["tc", "-s", "-j", "qdisc", "show", "dev", IFB_DEV], capture_output=True, text=True,
                               timeout=2)
            q = next((x for x in json.loads(p.stdout or "[]") if x.get("kind") == "netem"), None) \
                if p.returncode == 0 else None
            if q:
                row.update(backlog_b=q.get("backlog"), qlen=q.get("qlen"), drops=q.get("drops"))
            else:
                row["error"] = (p.stderr or "no netem qdisc").strip()[:120]
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            row["error"] = str(e)[:120]
        with open(os.path.join(self.out, f"lineq_{idx:02d}.jsonl"), "a") as f:
            f.write(json.dumps(row) + "\n")

    def set_arm(self, arm):
        """-> list of API replies (kept in phases.json as proof of what was asked and answered)."""
        steps = []
        if arm in CAKE_ARMS:                     # plain CAKE: fixed limit, no autorate, nothing self-checked
            lim = {"cake": self.fixed, "cakemid": self.fixed_mid, "cakelow": self.fixed_low}[arm]
            body = {"mode": "fixed", "down_mbit": lim[0], "up_mbit": lim[1]}
            steps.append((f"POST /experiment fixed ({arm})",) + self.api.retry("POST", "/experiment", body))
            steps.append(("POST /classifier auto_protect off",) + self.api.retry(
                "POST", "/classifier", {"auto_protect": False, "release": True, "who": "intent_ab"}))
            return [{"step": s, "code": c, "reply": r} for s, c, r in steps]
        if arm == "off":
            steps.append(("POST /experiment none",) + self.api.retry("POST", "/experiment", {"mode": "none"}))
            if mixed(getattr(self.a, "arms_list", [])) or line_drop(getattr(self.a, "arms_list", [])):
                steps.append(("POST /classifier auto_protect off",) + self.api.retry(
                    "POST", "/classifier", {"auto_protect": False, "release": True, "who": "intent_ab"}))
        else:
            if self.fixed and not self.steps:      # line steps (line-drop / changing one-laptop): autorate
                body = {"mode": "fixed", "down_mbit": self.fixed[0], "up_mbit": self.fixed[1]}
            else:
                body = {"mode": "auto"}
            steps.append((f"POST /experiment {body['mode']}",) + self.api.retry("POST", "/experiment", body))
            if arm in CLASSIFIER_ARMS:
                body = {"mode": arm, "release": True, "who": "intent_ab"}
                if mixed(getattr(self.a, "arms_list", [])):
                    body["auto_protect"] = True
                steps.append((f"POST /classifier {arm}",) + self.api.retry("POST", "/classifier", body))
            elif mixed(getattr(self.a, "arms_list", [])) or line_drop(getattr(self.a, "arms_list", [])):
                # 4-arm and line-drop tests: no automatic protection in the auto / prio arms
                steps.append(("POST /classifier auto_protect off",) + self.api.retry(
                    "POST", "/classifier", {"auto_protect": False, "release": True, "who": "intent_ab"}))
            if arm == "prio":
                minutes = min(120, math.ceil(self.a.phase_s / 60) + 1)
                steps.append(("POST /intent",) + self.api.retry(
                    "POST", "/intent", {"hosts": self.prio_hosts, "minutes": minutes, "who": "intent_ab",
                                        "device": self.a.prioritise}))
        return [{"step": s, "code": c, "reply": r} for s, c, r in steps]

    def poll(self, phase_idx):
        row = {"t": round(self.gw_now(), 2), "phase": phase_idx}
        try:
            row["roles"] = role_rates(self.api.get("/devices").get("devices", []), self.roles)
        except OSError as e:
            row["devices_error"] = str(e)[:120]
        try:
            st = self.api.get("/status")
            row["intent"] = st.get("intent")
            row["limits_mbit"] = st.get("speed_limits_mbit")
            row["checking"] = st.get("checking_change")
            row["auto_protected"] = st.get("auto_protected")
            row["policy"] = st.get("policy")
        except OSError as e:
            row["status_error"] = str(e)[:120]
        if same_device(self.a):
            try:
                fl = self.api.get("/flows").get("flows", [])
                if self.players:            # two-player cloud game test: each player's device on its own
                    row["player_flows"] = {p: player_view(fl, self.roles.get(p, [])) for p in self.players}
                else:
                    row["laptop_flows"] = laptop_flows(fl, self.roles.get("call", []))
            except OSError as e:
                row["flows_error"] = str(e)[:120]
        self.last_row = row
        self.samples.write(json.dumps(row) + "\n")
        self.samples.flush()
        return row

    def save(self, name, path):
        try:
            js = self.api.get(path)
        except OSError as e:
            js = {"error": str(e)}
        with open(os.path.join(self.out, name), "w") as f:
            json.dump(js, f)
        return js

    def _hook(self, event, idx, rnd, phase_s, label):
        """Scored phases only (not the idle baseline). Never told the arm, so a recording stays blind."""
        if self.on_phase and idx > 0 and not label:
            try:
                self.on_phase(event, idx, rnd, phase_s)
            except Exception as e:                   # noqa: BLE001  recording must never break the test
                self.log(f"dataset recording, phase {idx} {event}: {e}")

    def run_phase(self, idx, rnd, arm, phase_s, settle_s, label=None):
        name = label or f"ab-{idx:02d}"
        t_switch = self.gw_now()
        replies = self.set_arm(arm)
        self.event(name)
        bad = [r for r in replies if r["code"] != 200]
        shown = f" arm={arm}" if self.a.show_arms or label else ""
        self.log(f"{time.strftime('%H:%M:%S')} phase {idx:02d} (round {rnd}){shown} started"
                 + (f"  WARNING: {bad}" if bad else ""))
        held = n = 0
        self.current = {"phase": idx, "round": rnd, "arm": arm, "label": name, "t_switch": t_switch,
                        "phase_s": phase_s, "settle_s": settle_s}
        self._hook("start", idx, rnd, phase_s, label)
        todo = [] if label else list(self.steps)     # line-drop test: the line's speed steps inside scored phases
        done = []
        next_snap = t_switch + TC_SNAP_S / 2
        next_q = t_switch
        while self.gw_now() < t_switch + phase_s:
            if self.stop is not None and self.stop.is_set():
                break
            if self.steps and not label and self.gw_now() >= next_snap:
                self.tc_snapshot(idx, "periodic")
                next_snap += TC_SNAP_S
            while todo and self.gw_now() >= t_switch + todo[0][0]:
                at, mbit = todo.pop(0)
                if at > 0:
                    self.tc_snapshot(idx, f"just before the step to {mbit:g}")
                t = self.gw_now()
                ok, msg = (True, "already at this speed") if (at == 0 and self.line_now == mbit) else self.set_line(mbit)
                done.append({"at_s": at, "mbit": mbit, "t": round(t, 2), "ok": ok, "msg": msg})
                if not ok:
                    self.log(f"   WARNING: line step to {mbit:g} Mbit/s failed: {msg}")
            if self.steps and not label and self.gw_now() >= next_q:
                self.line_queue(idx)
                next_q = max(next_q + LINEQ_S, self.gw_now())
            row = self.poll(idx)
            if self.gw_now() >= t_switch + settle_s:
                n += 1
                held += bool(row.get("intent"))
            nxt = (t_switch + todo[0][0] - self.gw_now()) if todo else self.a.poll_s
            if self.steps and not label:
                nxt = min(nxt, next_q - self.gw_now())
            self.sleep(max(0.05, min(self.a.poll_s, nxt)))
        t_end = self.gw_now()
        self._hook("end", idx, rnd, phase_s, label)
        tag = f"{idx:02d}_{arm}"
        self.save(f"metrics_{tag}.json", f"/metrics?since={t_switch}")
        self.save(f"queue_{tag}.json", f"/queue-view?since={t_switch}")
        pri = self.save(f"priority_{tag}.json", "/priority")
        led = None
        for r in replies:
            if r["step"] == "POST /intent":
                lid = (r["reply"] or {}).get("ledger_id")
                led = next((e for e in pri.get("entries", []) if e.get("id") == lid), None)
        ph = {"phase": idx, "round": rnd, "arm": arm, "label": name, "t_switch": round(t_switch, 2),
              "t_score_from": round(t_switch + settle_s, 2), "t_end": round(t_end, 2), "replies": replies,
              "intent_held_pct": round(100 * held / n, 1) if (arm == "prio" and n) else None,
              "line_steps": done or None,
              "intent_ledger": None if not led else {"state": led.get("state"), "receipt": led.get("receipt"),
                                                     "stages": [s.get("stage") for s in led.get("stages", [])]}}
        self.phases.append(ph)
        self.dump()
        if arm == "prio" and ph["intent_held_pct"] is not None and ph["intent_held_pct"] < 90:
            self.log(f"   note: priority was active only {ph['intent_held_pct']}% of phase {idx:02d} "
                     f"({(ph['intent_ledger'] or {}).get('state')}); kept and flagged in the report")
        return ph

    def dump(self):
        with open(os.path.join(self.out, "phases.json"), "w") as f:
            json.dump(self.phases, f, indent=1)

    def cleanup(self):
        steps = [("DELETE", "/intent", None), ("POST", "/experiment", {"mode": "auto"})]
        if any(x in CLASSIFIER_ARMS for x in getattr(self.a, "arms_list", [])):   # back to the default classifier
            body = {"mode": "rules", "release": True, "who": "intent_ab"}
            if getattr(self, "auto_protect_before", None) is not None:          # 4-arm test: as it was before
                body["auto_protect"] = self.auto_protect_before
            steps.append(("POST", "/classifier", body))
        elif line_drop(getattr(self.a, "arms_list", [])) and getattr(self, "auto_protect_before", None) is not None:
            steps.append(("POST", "/classifier", {"auto_protect": self.auto_protect_before, "release": True,
                                                  "who": "intent_ab"}))
        for m, p, b in steps:
            try:
                self.api.retry(m, p, b, tries=10)
            except OSError as e:
                self.log(f"cleanup {m} {p} failed: {e}  -> run it by hand")
        if self.steps:                                    # line-drop test: leave the emulated line at its normal speed
            top = max(m for _, m in self.steps)
            ok, msg = self.set_line(top)
            self.log(f"emulated line back to {top:g} Mbit/s" if ok else f"emulated line NOT reset ({msg}): "
                     f"run  sudo tools/wan_cap.sh rate {top:g}  by hand")
        self.event("idle", "intent_ab finished")
        self.log("gateway back to VeriQoS auto, no priority")


def preflight(api, roles, prio_roles, allow_auto_protect=False, arms=("off", "auto", "prio")):
    """-> (info dict, list of problems that stop the run, list of warnings)."""
    stop, warn = [], []
    info = api.get("/info")
    st = api.get("/status")
    devs = api.get("/devices").get("devices", [])
    auto_on = bool(st.get("detector") and st["detector"].get("auto_protect"))
    if any(a in CLASSIFIER_ARMS for a in arms) or line_drop(arms):
        if mixed(arms) or line_drop(arms):
            # needs a gateway that can switch automatic protection live (no side effect: same value sent back)
            try:
                code, rep = api.call("POST", "/classifier", {"auto_protect": auto_on, "who": "intent_ab"})
            except OSError as e:
                code, rep = 0, {"error": str(e)}
            if code != 200 or "auto_protect" not in (rep or {}):
                stop.append("this gateway cannot switch automatic protection live (needed by the 4-arm and "
                            "line-drop tests): update VeriQoS (git pull main) and restart it")
        elif not auto_on:
            stop.append("the rules/ml arms need automatic protection: set detect.auto_protect true in the config "
                        "and restart VeriQoS")
        if "ml" in arms:
            try:
                cl = api.get("/flows").get("classifier") or {}
            except OSError:
                cl = {}
            if not cl.get("ml_available"):
                stop.append(f"the ml arm needs the ML model loaded: {cl.get('ml_error') or 'no classifier status'}")
            else:
                warn.append(f"ML model: {(cl.get('ml_model') or {}).get('file')}, call/game votes need confidence "
                            f">= {(cl.get('ml_model') or {}).get('realtime_min_conf')}")
    elif auto_on and not allow_auto_protect:
        stop.append("auto_protect is ON: the 'auto' arm would also protect the call. Set detect.auto_protect "
                    "false in the config (or pass --allow-auto-protect and say so in the results).")
    if st.get("intent"):
        warn.append(f"an intent is active now ({st['intent']}); it will be cancelled")
    if st.get("checking_change"):
        warn.append(f"a change is being checked now ({st['checking_change']})")
    for r in prio_roles:
        if r not in roles:
            stop.append(f"--prioritise {r}: no --device {r}=<ip> given")
    seen = {a["ip"]: d for d in devs for a in d.get("addrs", [])}
    for role, ips in roles.items():
        hit = [ip for ip in ips if ip in seen]
        if not hit:
            warn.append(f"{role} ({', '.join(ips)}) not in the gateway's device list yet: is it on VeriQoS-Lab?")
    return info, stop, warn


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--network", required=True, help="label of the WAN, e.g. hotspot or college")
    p.add_argument("--api", default="http://10.42.0.1:8080")
    p.add_argument("--device", action="append", default=[], help="role=ip (repeat): call, game, stream, bulk")
    p.add_argument("--prioritise", default="call", help="role(s) the intent prioritises, comma separated")
    p.add_argument("--arms", default="off,auto,prio")
    p.add_argument("--rounds", type=int, default=6)
    p.add_argument("--phase-s", type=int, default=120)
    p.add_argument("--settle-s", type=int, default=30)
    p.add_argument("--idle-s", type=int, default=60, help="idle baseline before the apps start (0 = skip)")
    p.add_argument("--warmup-s", type=int, default=30, help="after the apps start, before round 1 (not scored)")
    p.add_argument("--poll-s", type=float, default=2.0)
    p.add_argument("--show-arms", action="store_true", help="print which arm runs (observers then are not blind)")
    p.add_argument("--fixed", help="DOWN,UP Mbit/s: auto/prio arms use this fixed CAKE limit instead of autorate "
                   "(line-drop test: the 'cake' arm's limit; auto/prio then stay on autorate)")
    p.add_argument("--fixed-low", help="DOWN,UP Mbit/s: the 'cakelow' arm's limit (line-drop test)")
    p.add_argument("--fixed-mid", help="DOWN,UP Mbit/s: the 'cakemid' arm's limit (line-drop test compromise; "
                   "default: the mean of --fixed and --fixed-low)")
    p.add_argument("--line-steps", help="line-drop test: emulated line speed during every scored phase, "
                   "SECOND:MBIT,... e.g. 0:10,120:5,240:10 (needs 'sudo tools/wan_cap.sh on 10' first)")
    p.add_argument("--wan-cap", default=WAN_CAP, help="path of wan_cap.sh")
    p.add_argument("--line", default="real", help="what the WAN line was, for the report, e.g. "
                   "'real iPhone hotspot' or 'emulated 10 Mbit/s cap (tools/wan_cap.sh)'")
    p.add_argument("--same-device", action="store_true", help="one-laptop test (docs/ONE_LAPTOP_TEST.md): the call "
                   "and the download run on the call laptop; arms e.g. off,cake,ml,prio; --line-steps optional")
    p.add_argument("--activities", default="call,download", help="one-laptop test: what ran on the call laptop "
                   "(call,download,upload,youtube), for the report")
    p.add_argument("--allow-auto-protect", action="store_true")
    p.add_argument("--yes", action="store_true", help="do not wait for Enter at the prompts")
    p.add_argument("--out")
    a = p.parse_args()
    a.activities = [x.strip() for x in a.activities.split(",") if x.strip()] if a.same_device else []
    arms = [x.strip() for x in a.arms.split(",") if x.strip()]
    a.arms_list = arms
    if any(x not in ARMS for x in arms) or not arms:
        sys.exit(f"--arms must be from {', '.join(ARMS)}")
    if a.settle_s >= a.phase_s:
        sys.exit("--settle-s must be shorter than --phase-s")
    api = Api(a.api)
    roles = parse_devices(a.device)
    prio_roles = [r for r in a.prioritise.split(",") if r]
    try:
        info, stop, warn = preflight(api, roles, prio_roles if "prio" in arms else [], a.allow_auto_protect, arms)
    except OSError as e:
        sys.exit(f"gateway API {a.api} not reachable: {e}\nIs VeriQoS running (router/veriqos-router.sh status)?")
    default_mid(a)
    stop += check_line_drop(a, arms)
    if line_drop(arms):
        stop += check_floor(api.get("/settings"), a, arms)
    for w in warn:
        print("WARNING:", w)
    if stop:
        sys.exit("STOP: " + "\n      ".join(stop))
    out = a.out or os.path.expanduser(f"~/veriqos-runs/intent-ab-{a.network}-{time.strftime('%Y%m%d-%H%M')}")
    run, setup = prepare(a, api, arms, out, info, warn, prio_roles, roles)
    ask = (lambda msg: print(msg)) if a.yes else (lambda msg: input(msg + "  [Enter] "))
    execute(run, a, arms, ask)
    print(f"DONE. Stop the apps and the probes. Copy each device's probe CSV (and webrtc dump) into\n  {out}\n"
          f"then: python3 tools/intent_ab_report.py {out}")


def prepare(a, api, arms, out, info, warn, prio_roles, roles, log=print):
    """Run folder, Runner, setup.json. -> (runner, setup). Shared with the dashboard's Test page (abtest.py)."""
    os.makedirs(out, exist_ok=False)
    run = Runner(a, api, out, log=log)
    if mixed(arms) or line_drop(arms):  # 4-arm / line-drop test: automatic protection back as it was at the end
        try:
            run.auto_protect_before = bool((api.get("/status").get("detector") or {}).get("auto_protect"))
        except OSError:
            run.auto_protect_before = None
    off_ms, rtt_ms = run.measure_offset()
    n_phases = a.rounds * len(arms)
    total = a.idle_s + a.warmup_s + n_phases * a.phase_s
    setup = {"tool": "intent_ab/1", "network": a.network, "args": {k: v for k, v in vars(a).items()
                                                                   if isinstance(v, (str, int, float, bool, list, type(None)))},
             "roles": roles, "prioritise": prio_roles, "prio_hosts": run.prio_hosts, "arms": arms,
             "arm_names": (same_device_names(run.fixed, run.steps) if same_device(a) else
                           arm_names(run.fixed, run.fixed_low, line_drop(arms), run.fixed_mid)),
             "same_device": same_device(a), "activities": list(getattr(a, "activities", None) or []),
             "players": list(getattr(a, "players", None) or []),
             "player_activities": dict(getattr(a, "player_activities", None) or {}),
             "shaper": (("autorate (plain-CAKE arm: fixed)" if run.steps else
                         f"fixed {run.fixed[0]:g}/{run.fixed[1]:g} Mbit/s in every shaped arm") if same_device(a) and run.fixed
                        else "autorate (plain-CAKE arms: fixed)" if line_drop(arms) else
                        f"fixed {run.fixed[0]:g}/{run.fixed[1]:g} Mbit/s" if run.fixed else "autorate"), "line": a.line,
             "line_steps": [[at, mb] for at, mb in run.steps] or None,
             "gateway_info": info, "clock_offset_ms": off_ms, "clock_rtt_ms": rtt_ms,
             "started_gateway_t": round(run.gw_now(), 2), "started_local": time.strftime("%Y-%m-%d %H:%M:%S %z"),
             "n_phases": n_phases, "warnings": warn}
    with open(os.path.join(out, "setup.json"), "w") as f:
        json.dump(setup, f, indent=1)
    log(f"Run folder: {out}\n{a.rounds} rounds x {len(arms)} arms x {a.phase_s} s (+ idle {a.idle_s} s, "
        f"warm-up {a.warmup_s} s) = about {total / 60:.0f} min. Priority for: {', '.join(prio_roles)} "
        f"= {', '.join(run.prio_hosts) or '-'}")
    return run, setup


def execute(run, a, arms, ask):
    """Idle baseline, warm-up, then every round's phases in rotated order; always cleans up."""
    n_phases = a.rounds * len(arms)
    stopped = lambda: run.stop is not None and run.stop.is_set()
    try:
        idx = 0
        if run.steps:                       # line-drop test: every phase starts on the normal line
            ok, msg = run.set_line(run.steps[0][1])
            run.log(f"emulated line at {run.steps[0][1]:g} Mbit/s; steps every phase: "
                    + ", ".join(f"{m:g} from {at:g} s" for at, m in run.steps) + ("" if ok else f"  WARNING: {msg}"))
        if a.idle_s:
            ask("IDLE BASELINE: probes running, but NO call, video, game or download on any test device.")
            run.run_phase(0, 0, "rules" if any(x in CLASSIFIER_ARMS for x in arms) else "auto",
                          a.idle_s, min(10, a.idle_s // 3), label="idle")
        ask("START NOW on the test devices: the video call, the YouTube video, the game and the download.\n"
            "Keep all four running until this script says DONE.")
        run.set_arm("rules" if any(x in CLASSIFIER_ARMS for x in arms) else "auto")
        run.event("warmup")
        t_w = time.time()
        while time.time() < t_w + a.warmup_s and not stopped():
            run.sleep(min(1.0, a.warmup_s))
        t0 = time.time()
        with open(os.path.join(run.out, "observations.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(OBS_COLS)
            for i in range(n_phases):
                w.writerow([i + 1, time.strftime("%H:%M:%S", time.localtime(t0 + i * a.phase_s))] +
                           [""] * (len(OBS_COLS) - 2))
        run.log("Observer schedule (phase -> planned start; arms are hidden): "
                + ", ".join(f"{i + 1:02d} {time.strftime('%H:%M', time.localtime(t0 + i * a.phase_s))}"
                            for i in range(n_phases)))
        for rnd in range(1, a.rounds + 1):
            for arm in rotation(arms, rnd - 1):
                if stopped():
                    raise KeyboardInterrupt
                idx += 1
                run.run_phase(idx, rnd, arm, a.phase_s, a.settle_s)
    except KeyboardInterrupt:
        run.log("stopped early: the phases finished so far are kept")
    finally:
        run.current = None
        run.cleanup()
        run.dump()
        run.samples.close()


if __name__ == "__main__":
    main()
