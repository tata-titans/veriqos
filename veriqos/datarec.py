"""Dataset recording from the dashboard: click a use case for a device, and that session is saved for training.

The live detector (flowwatch.FlowWatch) already captures header-only packets on the right interface and maps them
back to home devices with conntrack. This module taps those rows (FlowWatch.tap), so recording needs no second
capture and no terminal: the dashboard's /dataset page starts and stops sessions.

Each session is saved as its own folder, in the same format as ml/record_session.py, so ml/prepare_own.py reads
it unchanged:
    <dataset_dir>/<date>_<use case>_<device>_<HHMMSS>/
        headers.csv.gz   t, dir, proto, home, home_port, remote, remote_port, length (one row per packet)
        activities.csv   one row: the session's device, use case, label and start/end time
        session.json     what was recorded and how
and one CSV per use case lists every session of that use case:
    <dataset_dir>/by_use_case/<use case>.csv

Privacy, as in record_session.py: only header fields are kept (the detector copies at most 80 bytes of a packet),
the remote address is replaced by a keyed hash whose key is random per session and never written down, and only
the chosen device's packets are kept.
"""
from __future__ import annotations

import csv
import datetime as dt
import gzip
import hashlib
import hmac
import ipaddress
import json
import os
import pwd
import re
import threading
import time

import classifier as C

# use case (button) -> dataset label (docs/OWN_DATASET.md), suggested minutes, example apps
USE_CASES = {
    "video_call": {"title": "Video call", "label": "call", "minutes": 5,
                   "apps": ["meet", "zoom", "teams", "whatsapp", "discord"]},
    "voice_call": {"title": "Voice call", "label": "call", "minutes": 4,
                   "apps": ["whatsapp", "meet", "zoom", "teams", "discord"]},
    "game": {"title": "Online game", "label": "interactive", "minutes": 5,
             "apps": ["bgmi", "free-fire", "cod-mobile", "clash-royale", "pc-game"]},
    "streaming": {"title": "Video streaming", "label": "streaming", "minutes": 4,
                  "apps": ["youtube-chrome", "youtube-app", "netflix", "prime", "jiohotstar", "reels-shorts"]},
    "music": {"title": "Music", "label": "streaming", "minutes": 4, "apps": ["spotify", "youtube-music", "jiosaavn"]},
    "download": {"title": "Download / upload", "label": "bulk", "minutes": 4,
                 "apps": ["ubuntu-iso", "steam", "app-update", "drive-upload", "photo-backup"]},
    "browsing": {"title": "Browsing", "label": "web", "minutes": 3,
                 "apps": ["news", "shopping", "gmail-docs", "wikipedia-reddit"]},
}
TARGET_SESSIONS = {"call": 20, "interactive": 12, "streaming": 15, "bulk": 12, "web": 8}   # = ml/record_session.py
HEADER_COLS = ["t", "dir", "proto", "home", "home_port", "remote", "remote_port", "length"]
ACT_COLS = ["start", "end", "device", "activity", "label", "device_alias", "app", "condition", "block",
            "start_epoch", "end_epoch", "recording", "notes"]                          # = ml/record_session.py
INDEX_COLS = ["recording", "start", "end", "minutes", "device", "device_alias", "device_name", "use_case", "app", "label",
              "condition", "lockbox", "result", "packets", "notes"]
MAX_MINUTES = 30
QUIET_GAP_S = 30.0          # leave a device quiet this long between sessions, so flows don't mix
SETTLE_S = 4.0              # after a session ends, wait for the detector's last batch (2 s windows) before closing
_SLUG = re.compile(r"[^a-z0-9]+")


def slug(text, n=32):
    return _SLUG.sub("-", str(text or "").lower()).strip("-")[:n]


def resolve_dir(configured, config_path):
    """-> (dataset folder, uid, gid). The controller runs as root; files belong to the config file's owner so the
    team can copy them without sudo. Unset = ~/veriqos-data of that owner."""
    uid = gid = None
    if config_path:
        try:
            st = os.stat(config_path)
            uid, gid = st.st_uid, st.st_gid
        except OSError:
            pass
    if configured:
        return os.path.abspath(os.path.expanduser(configured)), uid, gid
    home = None
    if uid is not None:
        try:
            home = pwd.getpwuid(uid).pw_dir
        except KeyError:
            pass
    return os.path.join(home or os.path.expanduser("~"), "veriqos-data"), uid, gid


def to_header_rows(rows, lan, keep, pseud):
    """Detector rows (after un_nat) -> header rows for the devices in `keep`. Same as record_session.to_header_rows."""
    out = []
    for r in rows:
        if C.is_home(r["src"], lan):
            home, hport, rem, rport = r["src"], r["sport"], r["dst"], r["dport"]
        elif C.is_home(r["dst"], lan):
            home, hport, rem, rport = r["dst"], r["dport"], r["src"], r["sport"]
        else:
            continue
        if home not in keep:
            continue
        out.append([f"{r['t']:.6f}", r["dir"], r["proto"], home, int(hport), pseud(rem), int(rport), int(r["length"])])
    return out


class _Session:
    def __init__(self, sid, folder, device, alias, use_case, app, condition, lockbox, minutes, start, name=None):
        self.id, self.folder, self.device, self.alias = sid, folder, device, alias
        self.name = name or alias            # as shown on the dashboard; `alias` is the file-safe form
        self.use_case, self.app, self.condition, self.lockbox = use_case, app, condition, lockbox
        self.label = USE_CASES[use_case]["label"]
        self.minutes, self.start, self.deadline = minutes, start, start + minutes * 60
        self.end = None                      # set by stop / time-up; rows after it are not kept
        self.state = "recording"             # recording -> closing -> saved
        self.result, self.note, self.packets = "ok", "", 0
        self.key = os.urandom(32)            # remote-address hash key: memory only, never written
        self.fh = gzip.open(os.path.join(folder, "headers.csv.gz"), "wt", newline="", compresslevel=6)
        self.w = csv.writer(self.fh)
        self.w.writerow(HEADER_COLS)

    def pseud(self, ip):
        return "r" + hmac.new(self.key, ip.encode(), hashlib.sha256).hexdigest()[:12]

    def public(self, now):
        d = {k: getattr(self, k) for k in ("id", "device", "alias", "name", "use_case", "app", "label", "condition",
                                           "lockbox", "minutes", "start", "deadline", "end", "state", "result",
                                           "note", "packets")}
        d["title"] = USE_CASES[self.use_case]["title"]
        d["recording"] = os.path.basename(self.folder)
        d["elapsed_s"] = round((self.end or now) - self.start, 1)
        return d


class DatasetRecorder:
    def __init__(self, folder, lan, uid=None, gid=None, clock=time.time, error=None):
        self.dir, self.lan, self.uid, self.gid, self.clock = folder, lan, uid, gid, clock
        self.error = error                   # e.g. "the live detector is off": recording unavailable
        self.last_error = None               # a disk error while saving: shown on the page, recording goes on
        self.lock = threading.Lock()
        self.active = {}                     # id -> _Session (recording or closing)
        self.recent = []                     # saved sessions (public dicts), newest first
        self.last_end = {}                   # device -> end time, for the quiet gap
        self.running = True
        self.recent = self._load_recent()

    # ---------------- files ----------------
    def _own(self, path):
        if self.uid is not None:
            try:
                os.chown(path, self.uid, self.gid if self.gid is not None else -1)
            except OSError:
                pass

    def _mkdir(self, path):
        if not os.path.isdir(path):
            os.makedirs(path, exist_ok=True)
            self._own(path)

    def _load_recent(self):
        """Sessions saved earlier (also before a controller restart), from the use-case CSVs."""
        out = []
        idx = os.path.join(self.dir, "by_use_case")
        try:
            names = sorted(os.listdir(idx))
        except OSError:
            return out
        for name in names:
            if not name.endswith(".csv"):
                continue
            try:
                with open(os.path.join(idx, name), newline="") as fh:
                    for r in csv.DictReader(fh):
                        uc = r.get("use_case", "")
                        if uc not in USE_CASES:
                            continue
                        out.append({"id": r["recording"], "recording": r["recording"], "device": r["device"],
                                    "alias": r["device_alias"], "name": r.get("device_name") or r["device_alias"],
                                    "use_case": uc, "title": USE_CASES[uc]["title"],
                                    "app": r["app"], "label": r["label"], "condition": r["condition"],
                                    "lockbox": r["lockbox"] == "1", "start": _epoch(r["start"]), "end": _epoch(r["end"]),
                                    "result": r["result"], "note": r["notes"], "packets": int(r["packets"] or 0),
                                    "state": "saved"})
            except (OSError, KeyError, ValueError):
                continue
        out.sort(key=lambda s: s["start"] or 0, reverse=True)
        return out

    # ---------------- API ----------------
    def start(self, body, aliases=None):
        if self.error:
            return 409, {"error": self.error}
        body = body if isinstance(body, dict) else {}
        uc = body.get("use_case")
        if uc not in USE_CASES:
            return 400, {"error": "use_case must be one of " + ", ".join(USE_CASES)}
        try:
            ip = str(ipaddress.ip_address(str(body.get("device", "")).strip()))
        except ValueError:
            return 400, {"error": "device must be the address of a home device"}
        if not C.is_home(ip, self.lan):
            return 400, {"error": f"{ip} is not on the home network"}
        try:
            m = body.get("minutes")
            minutes = float(USE_CASES[uc]["minutes"] if m is None or m == "" else m)
        except (TypeError, ValueError):
            return 400, {"error": "minutes must be a number"}
        if not 0.25 <= minutes <= MAX_MINUTES:
            return 400, {"error": f"minutes must be between 0.25 and {MAX_MINUTES}"}
        app = slug(body.get("app")) or "unspecified"   # never guess an app: a wrong app tag is worse than none
        shown = " ".join(str(body.get("alias") or (aliases or {}).get(ip) or "").split())[:40] or ip
        alias = slug(shown, 24) or ip.replace(".", "-").replace(":", "-")
        lockbox = bool(body.get("lockbox"))
        now = self.clock()
        with self.lock:
            if any(s.device == ip for s in self.active.values() if s.state == "recording"):
                return 409, {"error": f"{alias} is already recording: one activity per device at a time"}
            wait = self.last_end.get(ip, -1e9) + QUIET_GAP_S - now
            if wait > 0 and not body.get("skip_gap"):
                return 409, {"error": f"leave {alias} quiet for {int(wait) + 1} s more so flows don't mix",
                             "wait_s": round(wait, 1)}
            others = [s for s in self.active.values() if s.state == "recording"]
            condition = body.get("condition") if body.get("condition") in ("quiet", "busy") else \
                ("busy" if others else "quiet")
            stamp = dt.datetime.fromtimestamp(now)
            name = f"{stamp:%Y-%m-%d}_{uc}_{alias}_{stamp:%H%M%S}"
            folder = os.path.join(self.dir, name)
            if os.path.exists(folder):
                return 409, {"error": "a session with this name already exists; wait a second and try again"}
            try:
                self._mkdir(self.dir)
                self._mkdir(folder)
                s = _Session(name, folder, ip, alias, uc, app, condition, lockbox, minutes, now, shown)
            except OSError as e:
                return 500, {"error": f"cannot write to {self.dir}: {e}"}
            self.active[s.id] = s
            return 200, {"status": "recording", "session": s.public(now)}

    def stop(self, body):
        body = body if isinstance(body, dict) else {}
        now = self.clock()
        with self.lock:
            s = self.active.get(body.get("id"))
            if not s or s.state != "recording":
                return 404, {"error": "no such session recording"}
            s.end = min(now, s.deadline)
            s.state = "closing"
            if body.get("result") == "bad":
                s.result = "bad"
            s.note = str(body.get("note") or "")[:200]
            self.last_end[s.device] = s.end
            return 200, {"status": "closing", "session": s.public(now)}

    def mark(self, body):
        """Mark a session bad (it is kept but labelled skip, so training ignores it) or good again, with a note,
        and/or correct its app tag ({"id", "app"}). Only the tag changes; the label comes from the use case."""
        body = body if isinstance(body, dict) else {}
        result = body.get("result")
        app = slug(body.get("app")) if body.get("app") is not None else None
        if result is None and app is None:
            return 400, {"error": "give result (ok or bad) and/or app"}
        if result is not None and result not in ("ok", "bad"):
            return 400, {"error": "result must be ok or bad"}
        if app == "":
            return 400, {"error": "app must contain letters or digits"}
        note = body.get("note")
        with self.lock:
            s = self.active.get(body.get("id"))
            if s:
                if result is not None:
                    s.result = result
                if app is not None:
                    s.app = app
                if note is not None:
                    s.note = str(note)[:200]
                return 200, {"status": "saved", "session": s.public(self.clock())}
            pub = next((p for p in self.recent if p["id"] == body.get("id")), None)
            if not pub:
                return 404, {"error": "no such session"}
            if result is not None:
                pub["result"] = result
            if app is not None:
                pub["app"] = app
            if note is not None:
                pub["note"] = str(note)[:200]
            try:
                self._rewrite_label(pub)
            except OSError as e:
                return 500, {"error": f"cannot update the session files: {e}"}
            return 200, {"status": "saved", "session": pub}

    def delete(self, body):
        """Delete a saved session: its row leaves the use-case CSV (so the page and totals forget it) and its folder
        moves to <dataset_dir>/deleted/, so prepare_own.py no longer finds it there. Not erased: the dashboard has no
        login, so a wrong click must be undoable (move the folder back and re-add its row from session.json)."""
        body = body if isinstance(body, dict) else {}
        sid = body.get("id")
        with self.lock:
            if sid in self.active:
                return 409, {"error": "this session is still recording: stop it first"}
            pub = next((p for p in self.recent if p["id"] == sid), None)
            if not pub:
                return 404, {"error": "no such session"}
            name = os.path.basename(pub["recording"])
            src = os.path.join(self.dir, name)
            trash = os.path.join(self.dir, "deleted")
            try:
                path = os.path.join(self.dir, "by_use_case", pub["use_case"] + ".csv")
                if os.path.exists(path):
                    with open(path, newline="") as fh:
                        rows = [r for r in csv.DictReader(fh) if r["recording"] != name]
                    _write_csv(path, INDEX_COLS, rows)
                if name and os.path.isdir(src):
                    self._mkdir(trash)
                    dst = os.path.join(trash, name)
                    if os.path.exists(dst):
                        dst += time.strftime("_%Y%m%d%H%M%S")
                    os.rename(src, dst)
            except OSError as e:
                return 500, {"error": f"cannot delete the session files: {e}"}
            self.recent = [p for p in self.recent if p["id"] != sid]
            return 200, {"status": "deleted", "id": sid, "moved_to": trash}

    def state(self):
        now = self.clock()
        with self.lock:
            active = [s.public(now) for s in self.active.values()]
            recent = [dict(p) for p in self.recent[:200]]      # the table shows the newest 200
            every = [dict(p) for p in self.recent]             # the totals count every saved session
            gaps = {ip: round(t + QUIET_GAP_S - now, 1) for ip, t in self.last_end.items() if t + QUIET_GAP_S > now}
        good = [p for p in every if p["result"] == "ok"]
        totals = {"all": dict.fromkeys(TARGET_SESSIONS, 0), "lockbox": dict.fromkeys(TARGET_SESSIONS, 0),
                  "seconds": dict.fromkeys(TARGET_SESSIONS, 0.0)}   # recorded time per label (the page shows hours)
        for p in good:
            if p["label"] in totals["all"]:
                totals["all"][p["label"]] += 1
                try:
                    totals["seconds"][p["label"]] += max(0.0, float(p["end"]) - float(p["start"]))
                except (TypeError, ValueError):
                    pass
                if p["lockbox"]:
                    totals["lockbox"][p["label"]] += 1
        return {"available": not self.error, "error": self.error, "last_error": self.last_error, "dir": self.dir, "active": active,
                "recent": recent, "n_saved": len(every), "quiet_gap": gaps, "quiet_gap_s": QUIET_GAP_S, "totals": totals,
                "targets": TARGET_SESSIONS, "max_minutes": MAX_MINUTES,
                "use_cases": {k: {"title": v["title"], "label": v["label"], "minutes": v["minutes"],
                                  "apps": v["apps"]} for k, v in USE_CASES.items()}}

    # ---------------- packets (called from the detector's thread every 2 s) ----------------
    def feed(self, rows):
        if not rows:
            return
        with self.lock:
            sessions = [s for s in self.active.values() if s.state in ("recording", "closing")]
            if not sessions:
                return
            for s in sessions:
                lo, hi = s.start, (s.end if s.end is not None else s.deadline)
                rs = [r for r in rows if lo <= r["t"] <= hi]
                if not rs:
                    continue
                out = to_header_rows(rs, self.lan, {s.device}, s.pseud)
                if out:
                    s.w.writerows(out)
                    s.packets += len(out)
            for s in sessions:
                s.fh.flush()

    def tick(self):
        """Time-up and closing. Called about once a second."""
        now = self.clock()
        with self.lock:
            for s in list(self.active.values()):
                if s.state == "recording" and now >= s.deadline:
                    s.end, s.state = s.deadline, "closing"
                    self.last_end[s.device] = s.end
                if s.state == "closing" and now >= s.end + SETTLE_S:
                    del self.active[s.id]            # first: a failing save must not retry every second
                    self._save(s, now)

    def run(self):
        while self.running:
            try:
                self.tick()
            except Exception as e:           # never let a disk error stop the loop; show it instead
                self.last_error = f"{time.strftime('%H:%M:%S')} could not save a session: {e}"
            time.sleep(1.0)

    def shutdown(self):
        """Controller stopping: save what is running (marked as cut short)."""
        self.running = False
        now = self.clock()
        with self.lock:
            for s in list(self.active.values()):
                del self.active[s.id]
                if s.end is None:
                    s.end = min(now, s.deadline)
                    s.note = (s.note + " " if s.note else "") + "(controller stopped)"
                try:
                    self._save(s, now)
                except OSError:
                    pass

    # ---------------- saving ----------------
    def _act_row(self, s, result, note):
        return {"start": _hms(s.start), "end": _hms(s.end), "device": s.device,
                "activity": f"{USE_CASES[s.use_case]['title']} ({s.app})",
                "label": "skip" if result == "bad" else s.label, "device_alias": s.alias, "app": s.app,
                "condition": s.condition, "block": "1", "start_epoch": f"{s.start:.3f}", "end_epoch": f"{s.end:.3f}",
                "recording": os.path.basename(s.folder), "notes": note}

    def _save(self, s, now):
        s.fh.close()
        name = os.path.basename(s.folder)
        _write_csv(os.path.join(s.folder, "activities.csv"), ACT_COLS, [self._act_row(s, s.result, s.note)])
        info = {"recording": name, "started": s.start, "ended": s.end, "source": "dashboard (veriqos/datarec.py)",
                "dev_side": "the live detector's interface", "devices": [s.device], "lockbox": s.lockbox,
                "use_case": s.use_case, "activities_written": 1, "packets_written": s.packets,
                "packets_per_device": {s.device: s.packets}, "fields": HEADER_COLS,
                "remote": "keyed hash, key not stored", "payload": "never read or stored"}
        with open(os.path.join(s.folder, "session.json"), "w") as fh:
            json.dump(info, fh, indent=1)
        for f in ("headers.csv.gz", "activities.csv", "session.json"):
            self._own(os.path.join(s.folder, f))
        s.state = "saved"
        pub = s.public(now)
        self._append_index(pub)
        self.recent.insert(0, pub)

    def _index_row(self, p):
        return {"recording": p["recording"], "start": _iso(p["start"]), "end": _iso(p["end"]),
                "minutes": round(((p["end"] or 0) - (p["start"] or 0)) / 60, 2), "device": p["device"],
                "device_alias": p["alias"], "device_name": p.get("name") or p["alias"], "use_case": p["use_case"], "app": p["app"], "label": p["label"],
                "condition": p["condition"], "lockbox": "1" if p["lockbox"] else "0", "result": p["result"],
                "packets": p["packets"], "notes": p["note"]}

    def _append_index(self, p):
        idx = os.path.join(self.dir, "by_use_case")
        self._mkdir(idx)
        path = os.path.join(idx, p["use_case"] + ".csv")
        new = not os.path.exists(path)
        with open(path, "a", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=INDEX_COLS)
            if new:
                w.writeheader()
            w.writerow(self._index_row(p))
        if new:
            self._own(path)

    def _rewrite_label(self, p):
        """A saved session was marked bad/good or its app corrected: update its activities.csv and use-case CSV row."""
        folder = os.path.join(self.dir, p["recording"])
        acts = os.path.join(folder, "activities.csv")
        with open(acts, newline="") as fh:
            rows = list(csv.DictReader(fh))
        for r in rows:
            r["label"] = "skip" if p["result"] == "bad" else p["label"]
            r["notes"] = p["note"]
            r["app"] = p["app"]
            r["activity"] = f"{USE_CASES[p['use_case']]['title']} ({p['app']})"
        _write_csv(acts, ACT_COLS, rows)
        path = os.path.join(self.dir, "by_use_case", p["use_case"] + ".csv")
        with open(path, newline="") as fh:
            rows = list(csv.DictReader(fh))
        for r in rows:
            if r["recording"] == p["recording"]:
                r["result"], r["notes"], r["app"] = p["result"], p["note"], p["app"]
        _write_csv(path, INDEX_COLS, rows)


def _write_csv(path, cols, rows):
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    try:
        st = os.stat(path)
        os.chown(tmp, st.st_uid, st.st_gid)
    except OSError:
        pass
    os.replace(tmp, path)


def _hms(t):
    return dt.datetime.fromtimestamp(t).strftime("%H:%M:%S")


def _iso(t):
    return dt.datetime.fromtimestamp(t).isoformat(timespec="seconds") if t else ""


def _epoch(text):
    try:
        return dt.datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return None
