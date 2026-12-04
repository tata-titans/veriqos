#!/usr/bin/env python3
"""Record a labelled traffic session on the gateway: header fields only, labelled by a timed plan.

Run on the gateway (needs sudo for the packet socket and the connection table):

    sudo python3 ml/record_session.py --config configs/laptop-router.json \
        --plan ml/plans/day1.csv --devices ~/veriqos-data/devices.csv --out ~/veriqos-data/2026-11-29_day1

It does two things at once:
  1. Records packet headers on the SAME interface and side as the live detector (detect.side, default the
     internet side), maps every flow back to its home device with conntrack (the detector's own code,
     flowwatch.FlowWatch.un_nat), and writes one row per packet to headers.csv.gz:
         t, dir (up = from the home device), proto, home, home_port, remote, remote_port, length
     At most 80 bytes of each packet are copied and only these fields are kept; payload is never stored.
     The remote address is replaced by a keyed hash (random key per recording, never written down), so the
     file does not say which servers were visited. Only devices named in the plan are kept.
  2. Walks you through the plan: it tells you what to start on which device, starts the clock when you press
     Enter, beeps when time is up, leaves a quiet gap, and writes activities.csv as it goes (so a crash keeps
     every finished label). activities.csv also works with ml/score_live.py.

Plan CSV (one row per device and activity; rows with the same block run at the same time):
    block,device,app,activity,label,minutes,condition
    1,laptop-a,meet,meet call camera on,call,4,quiet
    5,laptop-a,meet,meet call during download,call,5,busy
    5,phone-b,ubuntu-iso,ubuntu iso in chrome,bulk,5,busy
label: call | streaming | bulk | interactive (game) | web (browsing: test only) | skip
device: an alias from --devices (CSV: alias,ip) or an IP address.

While an activity runs: press Enter to stop early. After it: type a note, or "bad" to label it skip
(call dropped, VPN was on, wrong app...). Ctrl-C ends the recording cleanly.
Then copy the output folder to the training laptop and run ml/prepare_own.py (docs/OWN_DATASET.md).
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import hashlib
import hmac
import ipaddress
import json
import os
import select
import socket
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "veriqos"))
import classifier as C   # noqa: E402
import config as CFG     # noqa: E402
import flowwatch as FW   # noqa: E402

LABELS = ("call", "streaming", "bulk", "interactive", "web", "skip")
TARGET_SESSIONS = {"call": 20, "interactive": 12, "streaming": 15, "bulk": 12, "web": 8}   # minimums; the 4 plans give a little more
LIVE_FILE = "recording.json"     # in the gateway's state_dir; the dashboard's Dataset page (/dataset) reads it
HEADER_COLS = ["t", "dir", "proto", "home", "home_port", "remote", "remote_port", "length"]
ACT_COLS = ["start", "end", "device", "activity", "label", "device_alias", "app", "condition", "block",
            "start_epoch", "end_epoch", "recording", "notes"]


# ---------------------------------------------------------------- plan
def load_devices(path):
    if not path:
        return {}
    out = {}
    with open(path) as fh:
        for r in csv.DictReader(fh):
            out[r["alias"].strip()] = r["ip"].strip()
    return out


def load_plan(path, devices):
    """-> list of blocks; each block = list of plan rows (dicts) that run at the same time."""
    blocks, order = {}, []
    with open(path) as fh:
        for i, r in enumerate(csv.DictReader(fh), start=2):
            r = {k: (v or "").strip() for k, v in r.items() if k}
            if not r.get("device") or r.get("device", "").startswith("#"):
                continue
            if r["label"] not in LABELS:
                raise ValueError(f"{path}:{i}: label must be one of {', '.join(LABELS)}, not {r['label']!r}")
            alias = r["device"]
            ip = devices.get(alias, alias)
            try:
                ipaddress.ip_address(ip)
            except ValueError:
                raise ValueError(f"{path}:{i}: device {alias!r} is not an IP and not in the devices file") from None
            row = {"block": r.get("block") or str(i), "device": ip, "device_alias": alias,
                   "app": r.get("app", ""), "activity": r.get("activity") or r.get("app", ""),
                   "label": r["label"], "minutes": float(r.get("minutes") or 3), "condition": r.get("condition", "")}
            if row["block"] not in blocks:
                blocks[row["block"]] = []
                order.append(row["block"])
            if any(x["device"] == ip for x in blocks[row["block"]]):
                raise ValueError(f"{path}:{i}: device {alias} has two activities in block {row['block']}; "
                                 "one activity per device at a time keeps the labels clean")
            blocks[row["block"]].append(row)
    return [blocks[b] for b in order]


# ---------------------------------------------------------------- privacy: remote address -> keyed hash
class Pseudonym:
    def __init__(self, key=None):
        self.key = key or os.urandom(32)          # kept in memory only; never written

    def __call__(self, ip):
        return "r" + hmac.new(self.key, ip.encode(), hashlib.sha256).hexdigest()[:12]


# ---------------------------------------------------------------- capture
class _NatMapper:
    """The detector's own NAT mapping (FlowWatch.load_conntrack / un_nat), without the rest of FlowWatch."""
    load_conntrack = FW.FlowWatch.load_conntrack
    un_nat = FW.FlowWatch.un_nat

    def __init__(self, lan, side):
        self.lan, self.side, self.nat, self.nat_t = lan, side, {}, 0.0


def to_header_rows(rows, lan, keep_homes, pseud):
    """Detector rows (after un_nat) -> header rows. Drops rows with no home device or an unlisted device."""
    out, dropped = [], 0
    for r in rows:
        if C.is_home(r["src"], lan):
            home, hport, rem, rport = r["src"], r["sport"], r["dst"], r["dport"]
        elif C.is_home(r["dst"], lan):
            home, hport, rem, rport = r["dst"], r["dport"], r["src"], r["sport"]
        else:
            dropped += 1
            continue
        if keep_homes is not None and home not in keep_homes:
            dropped += 1
            continue
        out.append([f"{r['t']:.6f}", r["dir"], r["proto"], home, int(hport), pseud(rem), int(rport), int(r["length"])])
    return out, dropped


class Recorder:
    def __init__(self, dev, side, lan, keep_homes, path, pseud=None):
        self.dev, self.side, self.lan, self.keep = dev, side, lan, keep_homes
        self.nat = _NatMapper(lan, side)
        self.pseud = pseud or Pseudonym()
        self.fh = gzip.open(path, "wt", newline="", compresslevel=6)
        self.w = csv.writer(self.fh)
        self.w.writerow(HEADER_COLS)
        self.buf, self.lock, self.running = [], threading.Lock(), True
        self.written, self.dropped, self.error = 0, 0, None
        self.per_home = {}

    def write(self, rows):
        """rows = detector rows ({t, dir, proto, src, sport, dst, dport, length}) for one ~2 s batch."""
        rows = self.nat.un_nat(rows)
        out, d = to_header_rows(rows, self.lan, self.keep, self.pseud)
        self.w.writerows(out)
        self.written += len(out)
        self.dropped += d
        for r in out:
            self.per_home[r[3]] = self.per_home.get(r[3], 0) + 1

    def _capture(self):
        try:
            s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.ntohs(0x0003))
            s.bind((self.dev, 0))
            s.settimeout(0.5)
        except OSError as e:
            self.error = f"cannot listen on {self.dev}: {e} (run with sudo?)"
            return
        buf = bytearray(80)
        while self.running:
            try:
                n, addr = s.recvfrom_into(buf, 80)       # headers only: at most 80 bytes are copied
            except (socket.timeout, OSError):
                continue
            rec = C.parse(bytes(buf[:n]))
            if not rec:
                continue
            out = addr[2] == socket.PACKET_OUTGOING      # same direction rule as flowwatch.FlowWatch._capture
            row = {"t": time.time(), "dir": ("up" if out else "down") if self.side == "wan" else ("down" if out else "up"),
                   "proto": rec[0], "src": rec[1], "sport": rec[2], "dst": rec[3], "dport": rec[4], "length": rec[5]}
            with self.lock:
                self.buf.append(row)

    def _writer(self):
        while self.running:
            time.sleep(2.0)
            self.flush()

    def flush(self):
        with self.lock:
            rows, self.buf = self.buf, []
        if rows:
            self.write(rows)
            self.fh.flush()

    def start(self):
        for fn in (self._capture, self._writer):
            threading.Thread(target=fn, daemon=True).start()

    def stop(self):
        self.running = False
        time.sleep(0.6)
        self.flush()
        self.fh.close()


# ---------------------------------------------------------------- live state for the dashboard
class LiveStatus:
    """Publishes the session's state to <state_dir>/recording.json for the dashboard's Dataset page.

    Display only: the recording never depends on it, so a write that fails is ignored. The file holds what the
    dashboard already shows (device addresses and aliases) plus the plan; no packet data."""
    def __init__(self, path, base=None):
        self.path, self.base, self.state, self.lock = path, dict(base or {}), {}, threading.Lock()

    def __call__(self, **changes):
        with self.lock:
            self.state.update(changes)
            doc = dict(self.base, **self.state, updated=time.time())
            if not self.path:
                return doc
            tmp = self.path + ".tmp"
            try:
                with open(tmp, "w") as fh:
                    json.dump(doc, fh)
                os.chmod(tmp, 0o644)
                os.replace(tmp, self.path)
            except OSError:
                pass
            return doc


def count_sessions(parent, current=None, current_lockbox=False):
    """Sessions recorded so far in every recording folder under `parent`: {"all": {label: n}, "lockbox": {...}}.
    A session is one activity on one device (one activities.csv row); rows marked bad (skip) do not count.
    `current` is the folder being recorded now: its session.json is only written at the end."""
    out = {"all": dict.fromkeys(TARGET_SESSIONS, 0), "lockbox": dict.fromkeys(TARGET_SESSIONS, 0), "recordings": 0}
    try:
        names = sorted(os.listdir(parent))
    except OSError:
        return out
    for name in names:
        acts = os.path.join(parent, name, "activities.csv")
        if not os.path.isfile(acts):
            continue
        out["recordings"] += 1
        lockbox = bool(current_lockbox) if name == current else False
        try:
            with open(os.path.join(parent, name, "session.json")) as fh:
                lockbox = bool(json.load(fh).get("lockbox"))
        except (OSError, ValueError):
            pass
        try:
            with open(acts, newline="") as fh:
                for r in csv.DictReader(fh):
                    lab = (r.get("label") or "").strip()
                    if lab in out["all"]:
                        out["all"][lab] += 1
                        if lockbox:
                            out["lockbox"][lab] += 1
        except OSError:
            continue
    return out


def _plan_row(r):
    return {k: r[k] for k in ("device_alias", "device", "app", "activity", "label", "minutes", "condition")}


# ---------------------------------------------------------------- the guided session
class Console:
    """Terminal prompts. Tests replace this with a scripted fake."""
    def say(self, text):
        print(text, flush=True)

    def ask(self, prompt):
        return input(prompt)

    def countdown(self, seconds, label):
        """Waits `seconds`; Enter stops early. Returns the seconds actually waited."""
        t0 = time.time()
        while True:
            left = seconds - (time.time() - t0)
            if left <= 0:
                break
            sys.stdout.write(f"\r  {label}: {int(left) // 60}:{int(left) % 60:02d} left (Enter = stop early)  ")
            sys.stdout.flush()
            r, _, _ = select.select([sys.stdin], [], [], min(1.0, left))
            if r:
                sys.stdin.readline()
                break
        sys.stdout.write("\a\n")
        return time.time() - t0

    def now(self):
        return time.time()


def describe(block):
    return "\n".join(f"    - on {r['device_alias']} ({r['device']}): {r['activity']}  [{r['label']}, {r['minutes']:g} min]"
                     for r in block)


def run_plan(blocks, acts_path, recording, ui, gap_s=30.0, status=None, live=None):
    """Guides through every block and appends one activities.csv row per plan row. Returns rows written.
    `live(**fields)`, if given, is told each step (LiveStatus: the dashboard's Dataset page)."""
    live = live or (lambda **kw: None)
    done = []                      # finished blocks, newest last, for the dashboard
    new = not os.path.exists(acts_path)
    fh = open(acts_path, "a", newline="")
    w = csv.DictWriter(fh, fieldnames=ACT_COLS)
    if new:
        w.writeheader()
    written = 0
    try:
        for i, block in enumerate(blocks, 1):
            ui.say(f"\n=== Block {i} of {len(blocks)} ===\nStart this now:\n{describe(block)}")
            live(phase="start", block_no=i, blocks_total=len(blocks), block=[_plan_row(r) for r in block],
                 since=ui.now(), deadline=None)
            if status:
                ui.say(status())
            ans = ui.ask("Press Enter as soon as it is really running (call connected, video playing)."
                         " s = skip this block, q = quit: ").strip().lower()
            if ans == "q":
                break
            if ans == "s":
                done.append({"block_no": i, "skipped": True, "rows": [_plan_row(r) for r in block]})
                live(done=done[-40:])
                continue
            start = ui.now()
            minutes = max(r["minutes"] for r in block)
            live(phase="recording", since=start, deadline=start + minutes * 60)
            ui.countdown(minutes * 60, "recording")
            end = ui.now()
            live(phase="stop", since=end, deadline=None)
            note = ui.ask("STOP it now. Then type a note, or 'bad' if something went wrong (Enter = all fine): ").strip()
            for r in block:
                row = {"start": dt.datetime.fromtimestamp(start).strftime("%H:%M:%S"),
                       "end": dt.datetime.fromtimestamp(end).strftime("%H:%M:%S"),
                       "device": r["device"], "activity": r["activity"],
                       "label": "skip" if note.lower().startswith("bad") else r["label"],
                       "device_alias": r["device_alias"], "app": r["app"], "condition": r["condition"],
                       "block": r["block"], "start_epoch": f"{start:.3f}", "end_epoch": f"{end:.3f}",
                       "recording": recording, "notes": note}
                w.writerow(row)
                written += 1
            fh.flush()
            done.append({"block_no": i, "start": start, "end": end, "bad": note.lower().startswith("bad"),
                         "note": note, "rows": [_plan_row(r) for r in block]})
            live(done=done[-40:], written=written)
            if i < len(blocks) and gap_s > 0:
                t = ui.now()
                live(phase="gap", since=t, deadline=t + gap_s)
                ui.countdown(gap_s, "quiet gap, start nothing new")
    finally:
        fh.close()
    return written


def git_commit():
    try:
        return subprocess.run(["git", "-C", ROOT, "rev-parse", "--short", "HEAD"], capture_output=True,
                              text=True, timeout=5).stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True, help="the gateway config, e.g. configs/laptop-router.json")
    ap.add_argument("--plan", required=True)
    ap.add_argument("--devices", help="CSV alias,ip (write it at the start of each day: dashboard -> devices)")
    ap.add_argument("--out", required=True, help="a new folder for this recording")
    ap.add_argument("--gap", type=float, default=30.0, help="quiet seconds between blocks (default 30)")
    ap.add_argument("--lockbox", action="store_true",
                    help="mark this whole recording as held-out test data (never used for training)")
    ap.add_argument("--all-devices", action="store_true", help="keep every home device, not only the plan's")
    ap.add_argument("--wan-note", default="", help="e.g. 'iPhone hotspot, Jio 5G'")
    ap.add_argument("--state-dir", help="where the dashboard's Dataset page looks for live progress "
                                        "(default: the config's state_dir)")
    a = ap.parse_args()

    cfg = CFG.load(a.config)
    side = cfg["detect"].get("side", "wan")
    dev = cfg["up_dev"] if side == "wan" else cfg["lan_dev"]
    lan = CFG.lan_networks(cfg)
    blocks = load_plan(a.plan, load_devices(a.devices))
    homes = sorted({r["device"] for b in blocks for r in b})
    os.makedirs(a.out, exist_ok=True)
    name = os.path.basename(os.path.normpath(a.out))
    if os.path.exists(os.path.join(a.out, "headers.csv.gz")):
        sys.exit(f"{a.out} already has a recording; use a new folder")

    rec = Recorder(dev, side, lan, None if a.all_devices else set(homes), os.path.join(a.out, "headers.csv.gz"))
    rec.start()
    time.sleep(1.0)
    if rec.error:
        sys.exit(rec.error)
    info = {"recording": name, "started": time.time(), "dev": dev, "side": side,
            "lan_prefixes": cfg["lan_prefixes"], "devices": homes, "lockbox": bool(a.lockbox),
            "plan": os.path.basename(a.plan), "git_commit": git_commit(), "wan_note": a.wan_note,
            "fields": HEADER_COLS, "remote": "keyed hash, key not stored", "payload": "never read or stored"}
    state_dir = a.state_dir or cfg.get("state_dir")
    parent = os.path.dirname(os.path.abspath(a.out))
    live_path = None
    if state_dir:
        try:
            os.makedirs(state_dir, exist_ok=True)
            live_path = os.path.join(state_dir, LIVE_FILE)
        except OSError:
            pass
    live = LiveStatus(live_path, {"recording": name, "plan": os.path.basename(a.plan), "lockbox": bool(a.lockbox),
                                  "dev": dev, "side": side, "started": info["started"], "wan_note": a.wan_note,
                                  "devices": [{"alias": al, "ip": ip} for al, ip in
                                              sorted({(r["device_alias"], r["device"]) for b in blocks for r in b})],
                                  "plan_blocks": [[_plan_row(r) for r in b] for b in blocks],
                                  "targets": TARGET_SESSIONS})

    def totals():
        return count_sessions(parent, current=name, current_lockbox=a.lockbox)

    def publish(**changes):
        if "done" in changes:                        # a block just finished: recount this day and earlier days
            changes["totals"] = totals()
        live(**changes)

    publish(phase="ready", totals=totals(), packets={}, packets_total=0, done=[])

    def heartbeat():                                 # keeps the page's packet counts fresh, and proves we're alive
        while rec.running:
            live(packets=dict(rec.per_home), packets_total=rec.written)
            time.sleep(2.0)
    threading.Thread(target=heartbeat, daemon=True).start()
    print(f"Recording headers on {dev} ({side} side) for {', '.join(homes)} -> {a.out}")
    if live_path:
        print(f"Live progress on the dashboard: http://{cfg.get('api_bind', '<gateway>')}:{cfg.get('api_port', 8080)}/dataset")
    print("Before you start: close other apps on these devices, pause cloud photo sync and app updates.")

    def status():
        return f"  (recorded so far: {rec.written} packets; per device: " + \
               ", ".join(f"{h} {rec.per_home.get(h, 0)}" for h in homes) + ")"
    n, phase = 0, "finished"
    try:
        n = run_plan(blocks, os.path.join(a.out, "activities.csv"), name, Console(), a.gap, status, publish)
        finished = [d["block_no"] for d in live.state.get("done", [])]
        if not finished or finished[-1] != len(blocks):     # quit with q before the last block
            phase = "stopped"
    except KeyboardInterrupt:
        phase = "stopped"
        print("\nstopped by Ctrl-C; finished activities are saved")
    finally:
        rec.stop()
        info.update({"ended": time.time(), "activities_written": n, "packets_written": rec.written,
                     "packets_dropped_no_listed_device": rec.dropped, "packets_per_device": rec.per_home})
        with open(os.path.join(a.out, "session.json"), "w") as fh:
            json.dump(info, fh, indent=1)
        live(phase=phase, ended=info["ended"], deadline=None, packets=dict(rec.per_home),
             packets_total=rec.written, totals=totals())
    print(f"done: {n} activities, {rec.written} packet headers. Silent devices: "
          f"{', '.join(h for h in homes if not rec.per_home.get(h)) or 'none'}")


if __name__ == "__main__":
    main()
