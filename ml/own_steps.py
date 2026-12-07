"""Cut every kept flow of our own recordings into the gateway's exact 2-second steps, once.

Usage (training laptop):
    python ml/own_steps.py --rec ~/veriqos-data/2026-12-0* --out features/own_steps

Writes (training sessions and lockbox sessions in SEPARATE files, like prepare_own.py)
  <out>_flows.parquet          one row per kept flow: flow_id, session_id, label, app, device, condition, bytes, proto
  <out>_steps.parquet          one row per non-empty 2 s step: the rules answer (or none if < 10 packets)
  <out>_halves.parquet         the gateway-computed features of each 1 s half with >= 5 packets
  <out>_lockbox_*.parquet      the same three tables for the lockbox sessions (only own_cv.py --final reads them)

Why: the shipped recipe trains on a few "first second of the flow" windows per flow, but the gateway scores
EVERY second of a flow. A YouTube flow spends most seconds between chunks, where it looks nothing like its first
second. These tables hold exactly what the gateway computes (veriqos/classifier.py and veriqos/ml_classifier.py,
called directly, not copied), so a model can be trained on them and its decisions simulated without replay.
Unlike gateway_windows.py there is no cap on steps per flow: the decision logic needs every step in order.
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)
import prepare_own as P                       # noqa: E402
from veriqos import classifier as RC          # noqa: E402
from veriqos import ml_classifier as MC       # noqa: E402

HOME_IP, REMOTE_IP = "10.0.1.2", "198.51.100.7"
LAN = [ipaddress.ip_network("10.0.1.0/24")]

# --clean-labels (added 7 Dec 2026). A recording labels EVERY flow of the device with the activity's label, so a call
# session also teaches "call" from the laptop's background QUIC flows, and a game session teaches "interactive" from
# the phone's ads/updates over HTTPS. Ports are used here ONLY to decide which flows carry the label; they are never
# a feature, and the gateway never sees them in the model.
CALL_MEDIA_PORTS = {3478, 3479, 3480, 3481, 14514, *range(19302, 19310)}   # Teams/Meet media and TURN relays
GAME_PORTS = {9339}                                                        # Supercell (Clash Royale) game servers


def clean_keep(meta, flow, main_bytes):
    """True if this kept flow should carry its session's label under --clean-labels.
    call: the session's biggest flow (the media, also when it is relayed over TCP 443) or a flow to a media port.
    interactive: only flows to the game's own servers (a session with none is dropped).
    Other labels (the negatives) are left as they are."""
    if meta["label"] == "call":
        return float(np.sum(flow["size"])) >= main_bytes or int(flow["dport"]) in CALL_MEDIA_PORTS
    if meta["label"] == "interactive":
        return int(flow["dport"]) in GAME_PORTS
    return True


def flow_steps(ts, size, dirn, proto):
    """-> list of (step, rules_label|None, rules_conf, [half feature dicts]) for every non-empty step."""
    ts = np.asarray(ts, dtype=float)
    o = np.argsort(ts, kind="stable")
    ts, size, dirn = ts[o] - ts[o][0], np.asarray(size)[o], np.asarray(dirn)[o]
    pname = "udp" if int(proto) == 17 else "tcp"
    step_of = (ts // RC.WINDOW_S).astype(np.int64)
    bounds = np.flatnonzero(np.diff(step_of)) + 1
    out = []
    for a, b in zip(np.concatenate([[0], bounds]), np.concatenate([bounds, [len(ts)]])):
        s = int(step_of[a])
        t0 = s * RC.WINDOW_S
        rows = [{"t": float(t), "dir": "up" if d > 0 else "down", "proto": pname,
                 "src": HOME_IP if d > 0 else REMOTE_IP, "sport": 40000 if d > 0 else 443,
                 "dst": REMOTE_IP if d > 0 else HOME_IP, "dport": 443 if d > 0 else 40000, "length": int(z)}
                for t, d, z in zip(ts[a:b], dirn[a:b], size[a:b])]
        wins = [w for w in RC.flow_windows_rows(rows, t0=t0, lan=LAN) if w["window"] == 0]
        rl, rc = (None, 0.0)
        if wins:
            rl, rc, _ = RC.rules_classify(wins[0])
        pk = [(r["t"], r["dir"], r["length"]) for r in rows]
        halves = [MC.window_features([p[0] for p in ps], [p[2] for p in ps],
                                     [1 if p[1] == "up" else -1 for p in ps], int(proto) == 17)
                  for ps in MC.sub_windows(pk, t0)]
        out.append((s, rl, float(rc), halves))
    return out


def _job(args):
    meta, flow = args
    steps = flow_steps(flow["ts"], flow["size"], flow["dirn"], flow["proto"])
    srows, hrows = [], []
    for s, rl, rc, halves in steps:
        srows.append({"flow_id": meta["flow_id"], "step": s, "rules_label": rl, "rules_conf": rc,
                      "n_halves": len(halves)})
        for k, f in enumerate(halves):
            hrows.append(dict({"flow_id": meta["flow_id"], "step": s, "half": k}, **f))
    frow = {k: meta[k] for k in ("flow_id", "session_id", "label", "app", "device", "condition", "day",
                                 "recording", "split")}
    frow.update(bytes=int(np.sum(flow["size"])), pkts=len(flow["ts"]), proto=int(flow["proto"]),
                seconds=float(np.ptp(flow["ts"])))
    return frow, srows, hrows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rec", nargs="+", required=True)
    ap.add_argument("--out", default="features/own_steps")
    ap.add_argument("--lockbox-device", nargs="*", default=[])
    ap.add_argument("--lockbox-list", help="CSV with a 'recording' column (e.g. ~/veriqos-data/lockbox_selection.csv): "
                                           "those recordings are held out, as if recorded with --lockbox")
    ap.add_argument("--workers", type=int, default=os.cpu_count())
    ap.add_argument("--clean-labels", action="store_true",
                    help="call sessions keep only the media flow(s), game sessions only flows to the game's servers "
                         "(see clean_keep); without it every kept flow carries the session label, as for own_gw")
    ap.add_argument("--include-lockbox", action="store_true",
                    help="train on sessions recorded with --lockbox too (only once that lockbox has been scored and is "
                         "spent, as the 4 Dec one is)")
    a = ap.parse_args()
    jobs = []
    dropped = 0
    held = set(pd.read_csv(os.path.expanduser(a.lockbox_list))["recording"]) if a.lockbox_list else set()
    for folder in a.rec:
        if not os.path.exists(os.path.join(folder, "activities.csv")):
            continue
        flows, _ = P.label_flows(os.path.expanduser(folder), set(a.lockbox_device))
        main = {}
        for m, f, kept in flows:
            if kept:
                main[m["session_id"]] = max(main.get(m["session_id"], 0.0), float(np.sum(f["size"])))
        for m, f, kept in flows:
            if kept and a.clean_labels and not clean_keep(m, f, main[m["session_id"]]):
                dropped += 1
                continue
            if kept and m["label"] in (*P.TRAIN_LABELS, "web"):
                if a.include_lockbox:
                    m["split"] = "train"
                if m["recording"] in held:
                    m["split"] = "lockbox"
                jobs.append((m, f))
    print(f"{len(jobs)} kept flows" + (f" ({dropped} dropped by --clean-labels)" if a.clean_labels else ""),
          flush=True)
    F, S, H = [], [], []
    with ProcessPoolExecutor(a.workers) as ex:
        for fr, sr, hr in ex.map(_job, jobs, chunksize=1):
            F.append(fr); S += sr; H += hr
    F, S, H = pd.DataFrame(F), pd.DataFrame(S), pd.DataFrame(H)
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    for split, tag in (("train", ""), ("lockbox", "_lockbox")):
        ids = set(F.loc[F["split"] == split, "flow_id"])
        F[F["flow_id"].isin(ids)].to_parquet(f"{a.out}{tag}_flows.parquet", index=False)
        S[S["flow_id"].isin(ids)].to_parquet(f"{a.out}{tag}_steps.parquet", index=False)
        H[H["flow_id"].isin(ids)].to_parquet(f"{a.out}{tag}_halves.parquet", index=False)
        print(f"{split}: {len(ids)} flows, {S['flow_id'].isin(ids).sum()} steps, {H['flow_id'].isin(ids).sum()} halves")


if __name__ == "__main__":
    main()
