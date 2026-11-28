"""Turn our own gateway recordings (ml/record_session.py) into labelled feature rows.

Usage (training laptop):
    python ml/prepare_own.py --rec ~/veriqos-data/2026-11-29_day1 ~/veriqos-data/2026-11-30_day2 ... \
        --out features/own.parquet --gateway-out features/own_gw --qa results/own_labels.md \
        [--lockbox-device phone-c]

Writes
  <out>                 training rows (same columns as features/vnat.parquet; dataset = "own")
  <out stem>_lockbox.parquet
                        held-out rows: recordings made with --lockbox, and every session of a
                        --lockbox-device. Kept in a separate file so no training script can read them by accident.
  --gateway-out         <prefix>_steps.parquet / _halves.parquet: the gateway's 2-second view of each kept flow
                        (gateway_windows.py), training sessions only
  --qa                  a label check report: per activity, what was kept and anything that looks wrong

How a flow gets its label (fixed before any results, like the port rules in prepare_vnat.py)
  * A packet belongs to an activity if it is from/to that activity's device between its start and end.
    One device does one activity at a time (record_session.py refuses anything else), so device + time
    is the ground truth.
  * Packets are grouped into flows with the gateway's own key (protocol, home address and port, remote,
    remote port). DNS, DHCP, NTP, mDNS, NetBIOS, SSDP and LLMNR are dropped as background.
  * A flow keeps the activity's label only if it carries at least MIN_SHARE (10%) of the activity's bytes
    or of its packets. The rest is "minor" background (app telemetry, ads, another app syncing) and is left
    out of training, because nobody knows what it really was. Ports are used only for this cleaning and for
    the warnings in the report; they are never model features.
  * Labels "web" (browsing) rows are written but train.py ignores them (not one of its four classes); they are
    for false-alarm checks. "skip" activities are dropped.

Session ids: own:<recording>:<block>:<device alias>, so every split by session keeps one activity's flows together.
Extra text columns (day, device, condition, activity, recording) let you split by day or device too.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
from collections import Counter

import numpy as np
import pandas as pd

import features as F

MIN_SHARE = 0.10
NOISE_PORTS = {53, 67, 68, 123, 137, 138, 139, 1900, 5353, 5355}
TRAIN_LABELS = ("call", "streaming", "bulk", "interactive")
# targets from docs/OWN_DATASET.md (training + lockbox together)
TARGET_SESSIONS = {"call": 20, "interactive": 12, "streaming": 15, "bulk": 12, "web": 8}   # minimums; the 4 plans give a little more


def read_recording(folder):
    info = {}
    p = os.path.join(folder, "session.json")
    if os.path.exists(p):
        with open(p) as fh:
            info = json.load(fh)
    acts = []
    with open(os.path.join(folder, "activities.csv")) as fh:
        for r in csv.DictReader(fh):
            acts.append(r)
    hdr = pd.read_csv(os.path.join(folder, "headers.csv.gz"),
                      dtype={"t": float, "dir": str, "proto": str, "home": str, "home_port": int,
                             "remote": str, "remote_port": int, "length": int})
    return info, acts, hdr


def label_flows(folder, lockbox_devices=()):
    """-> (flows, qa). flows: list of (meta, flow dict, kept?) for every flow of every non-skip activity."""
    info, acts, hdr = read_recording(folder)
    rec = info.get("recording") or os.path.basename(os.path.normpath(folder))
    hdr = hdr.sort_values("t", kind="stable")
    out, qa = [], []
    for a in acts:
        if a["label"] == "skip":
            qa.append({"recording": rec, "activity": a["activity"], "label": "skip", "note": a.get("notes", "")})
            continue
        t0, t1 = float(a["start_epoch"]), float(a["end_epoch"])
        alias = a.get("device_alias") or a["device"]
        p = hdr[(hdr["home"] == a["device"]) & (hdr["t"] >= t0) & (hdr["t"] <= t1)]
        p = p[~p["remote_port"].isin(NOISE_PORTS) & ~p["home_port"].isin(NOISE_PORTS)]
        day = dt.datetime.fromtimestamp(t0).strftime("%Y-%m-%d")      # gateway local date
        sid = f"own:{rec}:{a.get('block', '')}:{alias}"
        lockbox = bool(info.get("lockbox")) or alias in lockbox_devices
        tot_b, tot_p = float(p["length"].sum()), float(len(p))
        q = {"recording": rec, "session_id": sid, "activity": a["activity"], "label": a["label"],
             "app": a.get("app", ""), "device": alias, "condition": a.get("condition", ""), "day": day,
             "minutes": round((t1 - t0) / 60, 1), "split": "lockbox" if lockbox else "train",
             "flows": 0, "kept": 0, "kept_byte_share": 0.0, "top": None, "warnings": []}
        for k, (key, g) in enumerate(p.groupby(["proto", "home_port", "remote", "remote_port"], sort=False)):
            q["flows"] += 1
            share = max(g["length"].sum() / max(tot_b, 1.0), len(g) / max(tot_p, 1.0))
            kept = share >= MIN_SHARE and len(g) >= F.MIN_PKTS
            proto = 17 if key[0] == "udp" else 6
            flow = {"ts": g["t"].to_numpy(), "size": g["length"].to_numpy(),
                    "dirn": np.where(g["dir"].to_numpy() == "up", 1, -1),   # +1 = from the home device, as live
                    "proto": proto, "sport": int(key[1]), "dport": int(key[3]), "flags": None, "heads": None}
            meta = {"dataset": "own", "session_id": sid, "file": rec, "flow_id": f"{sid}:{k}",
                    "label": a["label"], "app": a.get("app", ""), "vpn": 0, "day": day, "device": alias,
                    "condition": a.get("condition", ""), "activity": a["activity"], "recording": rec,
                    "split": q["split"]}
            out.append((meta, flow, kept))
            if kept:
                q["kept"] += 1
                q["kept_byte_share"] += g["length"].sum() / max(tot_b, 1.0)
                dur = max(g["t"].iloc[-1] - g["t"].iloc[0], 1e-3)
                top = {"proto": key[0], "remote_port": int(key[3]), "mbyte": g["length"].sum() / 1e6,
                       "pkts": len(g), "kbit_s": g["length"].sum() * 8 / dur / 1e3,
                       "up_byte_frac": g.loc[g["dir"] == "up", "length"].sum() / max(g["length"].sum(), 1)}
                if q["top"] is None or top["mbyte"] > q["top"]["mbyte"]:
                    q["top"] = top
        q["warnings"] = warnings_for(q, tot_p)
        qa.append(q)
    return out, qa


def warnings_for(q, n_pkts):
    w, lab, top, app = [], q["label"], q["top"], (q["app"] + " " + q["activity"]).lower()
    if n_pkts == 0:
        return ["no packets from this device in its time window: wrong IP in devices.csv, or the app did not start"]
    if top is None:
        return ["no flow is big enough to keep: nothing to train on"]
    if q["kept_byte_share"] < 0.5:
        w.append(f"only {q['kept_byte_share']:.0%} of the bytes are in kept flows: lots of background traffic")
    if lab == "call" and top["proto"] == "tcp":
        w.append("biggest call flow is TCP: the call may be relayed over TCP/TLS (fine, but note it)")
    if lab == "streaming" and "youtube" in app and "chrome" in app and top["proto"] == "tcp":
        w.append("YouTube in Chrome on TCP: QUIC was not used (check chrome://flags or the network)")
    if lab == "interactive" and top["kbit_s"] > 3000:
        w.append(f"game flow runs at {top['kbit_s']:.0f} kbit/s: a download or update may have been running")
    if lab == "bulk" and top["kbit_s"] < 500:
        w.append(f"download runs at only {top['kbit_s']:.0f} kbit/s: was the line busy, or did it stall?")
    if lab in ("call", "interactive") and q["kept"] > 3:
        w.append(f"{q['kept']} kept flows for one {lab}: check nothing else was running on the device")
    return w


def qa_report(qa, rows_df):
    lines = ["# Own dataset: label check", "",
             "Each activity, what was kept for training, and what looks wrong. Fix or re-record anything with a warning.", ""]
    act = [q for q in qa if q["label"] != "skip"]
    done = Counter((q["label"]) for q in act)
    lines += ["## Progress against the targets (docs/OWN_DATASET.md)", "",
              "| label | sessions | target | apps | devices | days | lockbox sessions |", "|---|---|---|---|---|---|---|"]
    for lab in list(TARGET_SESSIONS):
        qs = [q for q in act if q["label"] == lab]
        lines.append(f"| {lab} | {done[lab]} | {TARGET_SESSIONS[lab]} | {len({q['app'] for q in qs})} | "
                     f"{len({q['device'] for q in qs})} | {len({q['day'] for q in qs})} | "
                     f"{sum(q['split'] == 'lockbox' for q in qs)} |")
    lines += ["", f"Skipped (marked bad): {sum(q['label'] == 'skip' for q in qa)}", "",
              "## Activities", "",
              "| recording | activity | label | device | min | split | flows | kept | kept bytes | biggest kept flow | warnings |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
    for q in act:
        t = q["top"]
        top = (f"{t['proto']}:{t['remote_port']} {t['mbyte']:.1f} MB, {t['kbit_s']:.0f} kbit/s, up {t['up_byte_frac']:.0%}"
               if t else "-")
        lines.append(f"| {q['recording']} | {q['activity']} | {q['label']} | {q['device']} | {q['minutes']} | "
                     f"{q['split']} | {q['flows']} | {q['kept']} | {q['kept_byte_share']:.0%} | {top} | "
                     f"{'; '.join(q['warnings']) or 'ok'} |")
    if len(rows_df):
        lines += ["", "## Rows written", "", "```",
                  rows_df.groupby(["split", "label"]).agg(sessions=("session_id", "nunique"),
                                                          flows=("flow_id", "nunique"),
                                                          rows=("window", "size")).to_string(), "```"]
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rec", required=True, nargs="+", help="recording folders from record_session.py")
    ap.add_argument("--out", default="features/own.parquet")
    ap.add_argument("--gateway-out", help="also write <prefix>_steps.parquet and <prefix>_halves.parquet")
    ap.add_argument("--qa", default="results/own_labels.md")
    ap.add_argument("--lockbox-device", nargs="*", default=[],
                    help="device aliases whose sessions are ALL held out (a device never seen in training)")
    a = ap.parse_args()

    rows, qa, gw_steps, gw_halves, stats = [], [], [], [], Counter()
    for folder in a.rec:
        flows, q = label_flows(os.path.expanduser(folder), set(a.lockbox_device))
        qa.extend(q)
        for meta, flow, kept in flows:
            if not kept:
                stats["minor_flows_dropped"] += 1
                continue
            stats[f"kept_flows:{meta['split']}:{meta['label']}"] += 1
            rows.extend(F.segment_rows(flow, meta))
            if a.gateway_out and meta["split"] == "train":
                import gateway_windows as G
                s_, h_ = G.flatten(G.steps_for_flow(flow["ts"], flow["size"], flow["dirn"], flow["proto"]),
                                   {k: meta[k] for k in ("dataset", "session_id", "flow_id", "label", "app", "vpn")})
                gw_steps.extend(s_)
                gw_halves.extend(h_)

    df = pd.DataFrame(rows)
    for p in (a.out, a.qa):
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    lock_path = os.path.splitext(a.out)[0] + "_lockbox.parquet"
    if len(df):
        df[df["split"] == "train"].drop(columns="split").to_parquet(a.out, index=False)
        df[df["split"] == "lockbox"].drop(columns="split").to_parquet(lock_path, index=False)
    if a.gateway_out:
        pd.DataFrame(gw_steps).to_parquet(a.gateway_out + "_steps.parquet", index=False)
        pd.DataFrame(gw_halves).to_parquet(a.gateway_out + "_halves.parquet", index=False)
    with open(a.qa, "w") as fh:
        fh.write(qa_report(qa, df))
    print("Flow accounting:")
    for k, v in sorted(stats.items()):
        print(f"  {k:<40} {v}")
    print(f"rows: {int((df['split'] == 'train').sum()) if len(df) else 0} training -> {a.out}; "
          f"{int((df['split'] == 'lockbox').sum()) if len(df) else 0} lockbox -> {lock_path}")
    n_warn = sum(bool(q.get("warnings")) for q in qa)
    print(f"label check: {a.qa} ({n_warn} activities with warnings)")


if __name__ == "__main__":
    main()
