"""Robust model comparison: repeated session-grouped cross-validation.

Usage:
    python compare_cv.py --data features/vnat.parquet --query "vpn == 0" \
        --transfer-query "vpn == 1" --out results/vnat_cv

Why: with only a handful of sessions per class (e.g. 3 VoIP captures), a single
train/test split is very noisy. Here every session is tested exactly once per
repeat, and the split is repeated with 5 different shuffles. We report the mean
and the spread (std) across repeats. Folds are by session, never by row.

Feature sets:
    all       - every header/timing feature
    no_proto  - same minus the TCP/UDP flag. In VNAT only VoIP is UDP, so 'UDP = call'
                is a dataset shortcut that fails on QUIC video (UDP) and VPN tunnels.
"""
from __future__ import annotations

import argparse
import json
import os
import time

import numpy as np
import pandas as pd
from sklearn.model_selection import StratifiedGroupKFold

import train as T

FEATURE_SETS = {k: (lambda c, k=k: [x for x in c if x not in T.DROP_SETS[k]]) for k in T.DROP_SETS}


def repeated_cv(d, cols, models, repeats=5, k=5):
    X = d[cols].fillna(-1.0)
    meta = d[["sport", "dport"]].assign(proto_udp=d["proto_udp"], sig_call_port=d["sig_call_port"])
    y, g = d["y"].to_numpy(), d["session_id"].to_numpy()
    seg0 = d["segment"].to_numpy() == 0
    out = {n: [] for n in models}
    for rep in range(repeats):
        folds = list(StratifiedGroupKFold(n_splits=k, shuffle=True, random_state=rep).split(X, y, g))
        preds = {n: np.zeros(len(y), int) for n in models}
        for tr, va in folds:
            assert not set(g[tr]) & set(g[va])
            for n, m in models.items():
                fm = T.fit_model(n, m, X.iloc[tr], y[tr], meta.iloc[tr])
                preds[n][va] = T.proba_full(fm, X.iloc[va], meta.iloc[va], n).argmax(1)
        for n in models:
            r = T.metrics(y, preds[n])
            r["flowstart_macro_f1"] = T.metrics(y[seg0], preds[n][seg0])["macro_f1"]
            out[n].append(r)
    return out


def transfer(dtr, dte, cols, models):
    m = lambda d: d[["sport", "dport"]].assign(proto_udp=d["proto_udp"], sig_call_port=d["sig_call_port"])
    res = {}
    for n, mod in models.items():
        fm = T.fit_model(n, mod, dtr[cols].fillna(-1.0), dtr["y"].to_numpy(), m(dtr))
        p = T.proba_full(fm, dte[cols].fillna(-1.0), m(dte), n).argmax(1)
        res[n] = T.metrics(dte["y"].to_numpy(), p)
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--query")
    ap.add_argument("--transfer-query", help="rows of --data used as an out-of-domain test (e.g. 'vpn == 1')")
    ap.add_argument("--out", default="results/cv")
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--windows", default="n10,n20,n50,t1,t3,t5")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    raw = pd.read_parquet(args.data)
    df = T.prepare(raw.query(args.query) if args.query else raw)
    tdf = T.prepare(raw.query(args.transfer_query)) if args.transfer_query else None
    models = T.make_models()

    rows, full = [], {}
    t_start, n_steps, step = time.perf_counter(), 2 * len(args.windows.split(",")), 0
    for w in args.windows.split(","):
        d = df[df["window"] == w].reset_index(drop=True)
        base = T.feature_columns(d, strong=False)
        for fs, fn in FEATURE_SETS.items():
            cols = fn(base)
            t0 = time.perf_counter()
            res = repeated_cv(d, cols, models, repeats=args.repeats)
            tr_res = None
            if tdf is not None:
                dt = tdf[tdf["window"] == w].reset_index(drop=True)
                tr_res = transfer(d, dt, [c for c in cols if c in dt], models)
            for n, lst in res.items():
                f1 = np.array([r["macro_f1"] for r in lst])
                row = {"window": w, "features": fs, "model": n,
                       "macro_f1_mean": f1.mean(), "macro_f1_std": f1.std(),
                       "accuracy_mean": np.mean([r["accuracy"] for r in lst]),
                       "flowstart_macro_f1": np.mean([r["flowstart_macro_f1"] for r in lst])}
                for c in T.CLASSES:
                    row[f"{c}_f1"] = np.mean([r[f"{c}_f1"] for r in lst])
                row["call_precision"] = np.mean([r["call_precision"] for r in lst])
                row["call_recall"] = np.mean([r["call_recall"] for r in lst])
                if tr_res:
                    row["transfer_macro_f1"] = tr_res[n]["macro_f1"]
                    row["transfer_accuracy"] = tr_res[n]["accuracy"]
                    row["transfer_call_precision"] = tr_res[n]["call_precision"]
                rows.append(row)
                full[f"{w}|{fs}|{n}"] = {"cv": lst, "transfer": tr_res[n] if tr_res else None}
            step += 1
            eta = (time.perf_counter() - t_start) / step * (n_steps - step) / 60
            print(f"[{step}/{n_steps}, ~{eta:.0f} min left] {w:>4} {fs:<8} {time.perf_counter() - t0:5.1f}s | " +
                  " ".join(f"{n}={np.mean([r['macro_f1'] for r in res[n]]):.3f}" for n in models), flush=True)

    s = pd.DataFrame(rows)
    s.to_csv(os.path.join(args.out, "cv_summary.csv"), index=False)
    with open(os.path.join(args.out, "cv_full.json"), "w") as fh:
        json.dump(full, fh, default=float)
    print(f"\nWrote {args.out}/cv_summary.csv")


if __name__ == "__main__":
    main()
