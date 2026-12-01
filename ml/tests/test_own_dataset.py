"""Checks for the own-dataset tools: record_session.py, prepare_own.py, eval_own.py (scoring only)."""
import csv
import datetime as dt
import ipaddress
import json
import os
import subprocess
import sys
import time

import numpy as np
import pandas as pd
import pytest

ML = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ML)
import record_session as R  # noqa: E402
import prepare_own as P     # noqa: E402

LAN = [ipaddress.ip_network("10.42.0.0/24")]
PUB = "172.20.10.2"          # the gateway's address on the phone hotspot (WAN side)


def write(path, text):
    path.write_text(text)
    return str(path)


# ---------------------------------------------------------------- plan
def test_plan_blocks_devices_and_guards(tmp_path):
    dev = write(tmp_path / "devices.csv", "alias,ip\nlaptop-a,10.42.0.23\nphone-b,10.42.0.30\n")
    plan = write(tmp_path / "plan.csv", "block,device,app,activity,label,minutes,condition\n"
                 "1,laptop-a,meet,meet camera on,call,4,quiet\n"
                 "2,laptop-a,meet,meet during download,call,5,busy\n"
                 "2,phone-b,ubuntu-iso,iso download,bulk,5,busy\n"
                 "3,10.42.0.40,bgmi,bgmi match,interactive,5,quiet\n")
    blocks = R.load_plan(plan, R.load_devices(dev))
    assert [len(b) for b in blocks] == [1, 2, 1]
    assert blocks[1][1]["device"] == "10.42.0.30" and blocks[1][1]["device_alias"] == "phone-b"
    assert blocks[2][0]["device"] == "10.42.0.40"
    bad = write(tmp_path / "bad.csv", "block,device,app,activity,label,minutes\n1,laptop-a,x,x,video,3\n")
    with pytest.raises(ValueError, match="label"):
        R.load_plan(bad, R.load_devices(dev))
    two = write(tmp_path / "two.csv", "block,device,app,activity,label,minutes\n"
                "1,laptop-a,meet,a,call,3\n1,laptop-a,youtube,b,streaming,3\n")
    with pytest.raises(ValueError, match="one activity per device"):
        R.load_plan(two, R.load_devices(dev))
    with pytest.raises(ValueError, match="not an IP"):
        R.load_plan(write(tmp_path / "x.csv", "block,device,app,activity,label,minutes\n1,nobody,a,a,call,3\n"), {})


# ---------------------------------------------------------------- privacy + NAT
def test_pseudonym_is_keyed_and_hides_the_address():
    a, b = R.Pseudonym(b"k" * 32), R.Pseudonym(b"j" * 32)
    assert a("142.250.1.1") == a("142.250.1.1") != a("142.250.1.2")
    assert a("142.250.1.1") != b("142.250.1.1")
    assert "142" not in a("142.250.1.1")


def test_wan_rows_are_mapped_to_home_devices_and_unlisted_dropped():
    m = R._NatMapper(LAN, "wan")
    m.nat = {("udp", PUB, 50000, "142.250.1.1", 19305): ("10.42.0.23", 61000),
             ("tcp", PUB, 50001, "1.2.3.4", 443): ("10.42.0.99", 52000)}
    m.nat_t = time.time() + 60                        # do not read the real conntrack table in a test
    rows = [{"t": 1.0, "dir": "up", "proto": "udp", "src": PUB, "sport": 50000, "dst": "142.250.1.1", "dport": 19305, "length": 1100},
            {"t": 1.1, "dir": "down", "proto": "udp", "src": "142.250.1.1", "sport": 19305, "dst": PUB, "dport": 50000, "length": 900},
            {"t": 1.2, "dir": "down", "proto": "tcp", "src": "1.2.3.4", "sport": 443, "dst": PUB, "dport": 50001, "length": 1500},
            {"t": 1.3, "dir": "down", "proto": "tcp", "src": "9.9.9.9", "sport": 443, "dst": PUB, "dport": 1, "length": 60}]
    out, dropped = R.to_header_rows(m.un_nat(rows), LAN, {"10.42.0.23"}, R.Pseudonym(b"k" * 32))
    assert [(r[1], r[3], r[4], r[6]) for r in out] == [("up", "10.42.0.23", 61000, 19305), ("down", "10.42.0.23", 61000, 19305)]
    assert all(r[5].startswith("r") and "142" not in r[5] for r in out)
    assert dropped == 1                               # 10.42.0.99 is not in the plan; the unmapped row never arrives


# ---------------------------------------------------------------- guided session
class FakeUI:
    def __init__(self, answers, t0):
        self.answers, self.t, self.said = list(answers), t0, []

    def say(self, text):
        self.said.append(text)

    def ask(self, prompt):
        return self.answers.pop(0)

    def countdown(self, seconds, label):
        self.t += seconds
        return seconds

    def now(self):
        return self.t


def test_run_plan_writes_score_live_compatible_rows(tmp_path):
    blocks = [[{"block": "1", "device": "10.42.0.23", "device_alias": "laptop-a", "app": "meet", "activity": "meet",
                "label": "call", "minutes": 4, "condition": "quiet"}],
              [{"block": "2", "device": "10.42.0.23", "device_alias": "laptop-a", "app": "zoom", "activity": "zoom",
                "label": "call", "minutes": 3, "condition": "busy"},
               {"block": "2", "device": "10.42.0.30", "device_alias": "phone-b", "app": "iso", "activity": "iso",
                "label": "bulk", "minutes": 5, "condition": "busy"}],
              [{"block": "3", "device": "10.42.0.30", "device_alias": "phone-b", "app": "x", "activity": "x",
                "label": "web", "minutes": 2, "condition": ""}]]
    t0 = dt.datetime(2026, 11, 29, 14, 0, 0).timestamp()
    ui = FakeUI(["", "", "", "bad - call dropped", "s"], t0)
    path = str(tmp_path / "activities.csv")
    assert R.run_plan(blocks, path, "rec1", ui, gap_s=30) == 3
    rows = list(csv.DictReader(open(path)))
    assert rows[0]["start"] == "14:00:00" and rows[0]["end"] == "14:04:00" and rows[0]["label"] == "call"
    assert float(rows[1]["start_epoch"]) == t0 + 240 + 30          # after the quiet gap
    assert float(rows[1]["end_epoch"]) - float(rows[1]["start_epoch"]) == 300   # the block's longest activity
    assert [r["label"] for r in rows[1:]] == ["skip", "skip"]       # 'bad' marks the whole block
    assert rows[1]["notes"] == "bad - call dropped"


# ---------------------------------------------------------------- recording -> rows
def _synthetic_recording(folder, lockbox=False, t0=None):
    """A call on laptop-a (big UDP media flow + small TCP signalling) and a download on phone-b."""
    os.makedirs(folder, exist_ok=True)
    t0 = t0 or dt.datetime(2026, 11, 29, 14, 0, 0).timestamp()
    rec = R.Recorder.__new__(R.Recorder)                     # no socket: feed rows by hand
    rec.lan, rec.keep, rec.pseud = LAN, {"10.42.0.23", "10.42.0.30"}, R.Pseudonym(b"k" * 32)
    rec.nat = R._NatMapper(LAN, "lan")                        # home-side rows: nothing to un-NAT
    rec.written, rec.dropped, rec.per_home = 0, 0, {}
    import gzip
    rec.fh = gzip.open(os.path.join(folder, "headers.csv.gz"), "wt", newline="")
    rec.w = csv.writer(rec.fh)
    rec.w.writerow(R.HEADER_COLS)
    rng = np.random.default_rng(0)
    rows = []
    for k in range(int(60 / 0.02)):                           # 60 s of call media, 50 pkt/s each way
        t = t0 + 5 + k * 0.02
        rows.append({"t": t, "dir": "up", "proto": "udp", "src": "10.42.0.23", "sport": 61000,
                     "dst": "142.250.1.1", "dport": 19305, "length": int(rng.integers(200, 1100))})
        rows.append({"t": t + 0.005, "dir": "down", "proto": "udp", "src": "142.250.1.1", "sport": 19305,
                     "dst": "10.42.0.23", "dport": 61000, "length": int(rng.integers(200, 1200))})
    for k in range(20):                                       # signalling: tiny, rare
        rows.append({"t": t0 + 5 + 3 * k, "dir": "up", "proto": "tcp", "src": "10.42.0.23", "sport": 52000,
                     "dst": "142.250.2.2", "dport": 443, "length": 120})
    for k in range(4000):                                     # download on the phone
        rows.append({"t": t0 + 5 + k * 0.012, "dir": "down", "proto": "tcp", "src": "91.189.91.1", "sport": 443,
                     "dst": "10.42.0.30", "dport": 53000, "length": 1500})
    rows.append({"t": t0 + 6, "dir": "up", "proto": "udp", "src": "10.42.0.30", "sport": 5353,
                 "dst": "224.0.0.251", "dport": 5353, "length": 80})          # mDNS: dropped as noise
    rows.sort(key=lambda r: r["t"])
    rec.write(rows)
    rec.fh.close()
    with open(os.path.join(folder, "activities.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=R.ACT_COLS)
        w.writeheader()
        for dev, alias, app, lab in (("10.42.0.23", "laptop-a", "meet", "call"),
                                     ("10.42.0.30", "phone-b", "ubuntu-iso", "bulk")):
            w.writerow({"start": "14:00:00", "end": "14:01:10", "device": dev, "activity": f"{app} test",
                        "label": lab, "device_alias": alias, "app": app, "condition": "busy", "block": "1",
                        "start_epoch": f"{t0:.3f}", "end_epoch": f"{t0 + 70:.3f}",
                        "recording": os.path.basename(folder), "notes": ""})
    with open(os.path.join(folder, "session.json"), "w") as fh:
        json.dump({"recording": os.path.basename(folder), "lockbox": lockbox}, fh)
    return t0


def test_label_flows_keeps_main_flows_and_drops_background(tmp_path):
    _synthetic_recording(str(tmp_path / "day1"))
    flows, qa = P.label_flows(str(tmp_path / "day1"))
    kept = [(m["label"], m["device"], f["proto"]) for m, f, k in flows if k]
    minor = [(m["label"], f["proto"]) for m, f, k in flows if not k]
    assert sorted(kept) == [("bulk", "phone-b", 6), ("call", "laptop-a", 17)]
    assert minor == [("call", 6)]                                  # signalling is not labelled "call"
    call = next(f for m, f, k in flows if k and m["label"] == "call")
    assert set(np.unique(call["dirn"])) == {1, -1}
    assert call["dirn"][0] == 1                                    # up = from the home device, as live
    q = {x["label"]: x for x in qa}
    assert q["call"]["kept"] == 1 and q["call"]["top"]["proto"] == "udp" and q["call"]["warnings"] == []
    assert all(m["session_id"].startswith("own:day1:1:") for m, _, _ in flows)


def test_prepare_own_cli_splits_lockbox_and_writes_report(tmp_path):
    _synthetic_recording(str(tmp_path / "day1"))
    _synthetic_recording(str(tmp_path / "day4"), lockbox=True, t0=dt.datetime(2026, 12, 2, 14, 0).timestamp())
    out = tmp_path / "f" / "own.parquet"
    subprocess.run([sys.executable, os.path.join(ML, "prepare_own.py"), "--rec", str(tmp_path / "day1"),
                    str(tmp_path / "day4"), "--out", str(out), "--qa", str(tmp_path / "qa.md"),
                    "--gateway-out", str(tmp_path / "f" / "own_gw")], check=True, capture_output=True, text=True)
    tr, lb = pd.read_parquet(out), pd.read_parquet(tmp_path / "f" / "own_lockbox.parquet")
    assert set(tr["recording"]) == {"day1"} and set(lb["recording"]) == {"day4"}
    assert not set(tr["session_id"]) & set(lb["session_id"])
    assert set(tr["label"]) == {"call", "bulk"} and set(tr["day"]) == {"2026-11-29"}
    # nothing that identifies a device, a server or a port can become a feature
    sys.path.insert(0, ML)
    import train as T
    cols = T.feature_columns(T.prepare(tr), strong=False)
    assert not {"device", "day", "recording", "condition", "activity", "sport", "dport", "app"} & set(cols)
    assert "proto_udp" in cols and len(cols) > 30
    qa = (tmp_path / "qa.md").read_text()
    assert "| call | 2 | 20 |" in qa and "lockbox" in qa
    assert len(pd.read_parquet(tmp_path / "f" / "own_gw_steps.parquet")) > 0


def test_eval_own_scoring_and_verdicts():
    pytest.importorskip("sklearn")
    import eval_own as E
    rows = []
    for model, call_prot, yt_prot in (("rules", 10, 0), ("candidate", 30, 0), ("shipped", 30, 5)):
        rows += [{"session_id": "c1", "flow_id": "c1:0", "label": "call", "app": "meet", "device": "a", "bytes": 9,
                  "model": model, "steps": 30, "protected_steps": call_prot},
                 {"session_id": "c1", "flow_id": "c1:1", "label": "call", "app": "meet", "device": "a", "bytes": 1,
                  "model": model, "steps": 30, "protected_steps": 0},          # minor flow: not the main one
                 {"session_id": "s1", "flow_id": "s1:0", "label": "streaming", "app": "youtube", "device": "b",
                  "bytes": 9, "model": model, "steps": 30, "protected_steps": yt_prot}]
    s = E.score(pd.DataFrame(rows))
    assert s["rules"]["C"] == (0, 1) and s["candidate"]["C"] == (1, 1)
    assert s["shipped"]["A"] == (1, 1) and s["candidate"]["A"] == (0, 1)
    rep, dfl = E.verdicts(s)
    assert all(rep.values()) and all(dfl.values())


# ---------------------------------------------------------------- live state for the dashboard's Dataset page
def test_run_plan_tells_the_dashboard_each_step(tmp_path):
    blocks = [[{"block": "1", "device": "10.42.0.23", "device_alias": "laptop-a", "app": "meet", "activity": "meet",
                "label": "call", "minutes": 4, "condition": "quiet"}],
              [{"block": "2", "device": "10.42.0.30", "device_alias": "phone-b", "app": "iso", "activity": "iso",
                "label": "bulk", "minutes": 2, "condition": ""}],
              [{"block": "3", "device": "10.42.0.30", "device_alias": "phone-b", "app": "x", "activity": "x",
                "label": "web", "minutes": 1, "condition": ""}]]
    t0 = dt.datetime(2026, 11, 29, 14, 0, 0).timestamp()
    path = str(tmp_path / "recording.json")
    live = R.LiveStatus(path, {"recording": "rec1"})
    seen = []

    def spy(**kw):
        seen.append(dict(kw))
        live(**kw)
    R.run_plan(blocks, str(tmp_path / "activities.csv"), "rec1", FakeUI(["", "", "", "bad - wrong app", "s"], t0),
               gap_s=30, live=spy)
    phases = [(s["phase"], s.get("block_no")) for s in seen if "phase" in s]
    assert phases == [("start", 1), ("recording", None), ("stop", None), ("gap", None),
                      ("start", 2), ("recording", None), ("stop", None), ("gap", None), ("start", 3)]
    rec = next(s for s in seen if s.get("phase") == "recording")
    assert rec["deadline"] - rec["since"] == 240                      # the page counts down to this
    doc = json.load(open(path))                                       # what the controller serves
    assert doc["recording"] == "rec1" and doc["phase"] == "start" and doc["block_no"] == 3
    assert [(b["block_no"], b.get("bad"), b.get("skipped")) for b in doc["done"]] == \
        [(1, False, None), (2, True, None), (3, None, True)]
    assert doc["done"][1]["note"] == "bad - wrong app"


def test_live_status_never_breaks_the_recording(tmp_path):
    live = R.LiveStatus(str(tmp_path / "missing-dir" / "recording.json"))
    assert live(phase="start")["phase"] == "start"                    # write fails quietly, state is kept
    assert R.LiveStatus(None)(phase="gap")["phase"] == "gap"


def test_count_sessions_counts_good_rows_and_the_lockbox(tmp_path):
    def rec(name, labels, lockbox=None):
        os.makedirs(tmp_path / name)
        with open(tmp_path / name / "activities.csv", "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=R.ACT_COLS)
            w.writeheader()
            for lab in labels:
                w.writerow({"label": lab})
        if lockbox is not None:
            json.dump({"lockbox": lockbox}, open(tmp_path / name / "session.json", "w"))
    rec("day1", ["call", "call", "skip", "bulk"], lockbox=False)
    rec("day4", ["call", "web"], lockbox=True)
    rec("today", ["interactive"])                                     # being recorded: no session.json yet
    os.makedirs(tmp_path / "not-a-recording")
    out = R.count_sessions(str(tmp_path), current="today", current_lockbox=True)
    assert out["recordings"] == 3
    assert out["all"] == {"call": 3, "interactive": 1, "streaming": 0, "bulk": 1, "web": 1}
    assert out["lockbox"] == {"call": 1, "interactive": 1, "streaming": 0, "bulk": 0, "web": 1}
    assert R.count_sessions(str(tmp_path / "nowhere"))["recordings"] == 0


# ---------------------------------------------------------------- sessions recorded from the dashboard (veriqos/datarec.py)
sys.path.insert(0, os.path.join(os.path.dirname(ML), "veriqos"))
import datarec as DR  # noqa: E402


def test_dashboard_and_terminal_recorders_write_the_same_rows():
    rows = [{"t": 1.5, "dir": "up", "proto": "udp", "src": "10.42.0.23", "sport": 5000, "dst": "8.8.8.8", "dport": 443, "length": 900},
            {"t": 1.6, "dir": "down", "proto": "tcp", "src": "8.8.4.4", "sport": 443, "dst": "10.42.0.30", "dport": 6000, "length": 60},
            {"t": 1.7, "dir": "up", "proto": "udp", "src": "10.42.0.99", "sport": 1, "dst": "8.8.8.8", "dport": 2, "length": 70}]
    ps = R.Pseudonym(b"k" * 32)
    keep = {"10.42.0.23", "10.42.0.30"}
    assert DR.to_header_rows(rows, LAN, keep, ps) == R.to_header_rows(rows, LAN, keep, ps)[0]
    assert DR.HEADER_COLS == R.HEADER_COLS and DR.ACT_COLS == R.ACT_COLS
    assert DR.TARGET_SESSIONS == R.TARGET_SESSIONS
    assert {u["label"] for u in DR.USE_CASES.values()} <= set(R.LABELS)


def test_prepare_own_reads_a_dashboard_session(tmp_path):
    t0 = dt.datetime(2026, 11, 29, 14, 0, 0).timestamp()
    clock = [t0]
    rec = DR.DatasetRecorder(str(tmp_path), LAN, clock=lambda: clock[0])
    sid = rec.start({"use_case": "video_call", "device": "10.42.0.23", "alias": "laptop-a", "app": "meet", "minutes": 1})[1]["session"]["id"]
    rows = []
    for k in range(int(55 / 0.02)):                       # 55 s of call media, 50 pkt/s each way
        t = t0 + k * 0.02
        rows.append({"t": t, "dir": "up", "proto": "udp", "src": "10.42.0.23", "sport": 50000, "dst": "142.250.1.1", "dport": 19305, "length": 1000})
        rows.append({"t": t + 0.01, "dir": "down", "proto": "udp", "src": "142.250.1.1", "sport": 19305, "dst": "10.42.0.23", "dport": 50000, "length": 1100})
    for i in range(0, len(rows), 200):
        rec.feed(rows[i:i + 200])
    clock[0] = t0 + 61 + DR.SETTLE_S
    rec.tick()
    flows, qa = P.label_flows(str(tmp_path / sid))
    kept = [(m["label"], m["device"], f["proto"]) for m, f, k in flows if k]
    assert kept == [("call", "laptop-a", 17)]
    assert qa[0]["label"] == "call" and qa[0]["kept"] == 1
