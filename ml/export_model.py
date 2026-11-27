"""Train the gateway's random forest and export it as plain JSON (no pickle, no scikit-learn on the gateway).

Usage (on a training laptop with ml/requirements-ml.txt installed):
    python ml/export_model.py --data features/vnat.parquet --h5 VNAT_Dataframe_release_1.h5
        --out veriqos/models/rf_t1.json.gz --parity tests/data/ml_parity.json

What it does
  1. Trains RandomForestClassifier(100 trees, max_depth 12, min_samples_leaf 2, balanced_subsample) - the
     "random_forest_small" setting compared in ml/train.py - on every 1-second ("t1") window in --data
     (non-VPN and VPN rows together: more examples, and the VPN rows were the hardest test).
  2. Writes the trees as JSON (format "veriqos-forest-1"), gzip-compressed.
  3. Writes a parity file: raw packet windows (real VNAT flows from --h5 plus synthetic ones), the features
     ml/features.py computes for them, and scikit-learn's probabilities. tests/test_ml_classifier.py checks
     that veriqos/ml_classifier.py reproduces both from the raw packets.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import features as F          # noqa: E402
import train as T             # noqa: E402

PARAMS = dict(n_estimators=100, max_depth=12, min_samples_leaf=2, class_weight="balanced_subsample",
              random_state=T.SEED, n_jobs=-1)


def tree_json(est):
    t = est.tree_
    leaf = t.children_left == -1
    val = t.value[:, 0, :]
    val = val / np.maximum(val.sum(1, keepdims=True), 1e-300)
    full = np.zeros((t.node_count, len(T.CLASSES)))
    full[:, np.asarray(est.classes_, dtype=int)] = val       # columns in T.CLASSES order
    return {"f": [int(x) if not lf else -1 for x, lf in zip(t.feature, leaf)],
            "t": [float(x) if not lf else 0.0 for x, lf in zip(t.threshold, leaf)],
            "l": [int(x) for x in t.children_left], "r": [int(x) for x in t.children_right],
            "v": [[round(float(p), 6) for p in row] if lf else [] for row, lf in zip(full, leaf)]}


def raw_windows(h5, n_real, rng):
    """First-second windows of real VNAT flows (both directions), as the gateway would see them."""
    import prepare_vnat as P
    df = pd.read_hdf(h5)
    out = []
    for r in df.sample(frac=1.0, random_state=1).itertuples(index=False):
        m = P.FNAME.match(r.file_names)
        if not m:
            continue
        vpn, app = m.group(1) is None, m.group(2)
        _, sp, _, dp, proto = r.connection
        if app not in P.APP2CLASS or not P.keep(app, vpn, int(proto), int(sp), int(dp)):
            continue
        ts = np.asarray(r.timestamps, dtype=float)
        o = np.argsort(ts, kind="stable")
        ts = ts[o] - ts[o][0]
        d = np.asarray(r.directions)[o]
        k = int(np.searchsorted(ts, 1.0, side="right"))
        if not F.MIN_PKTS <= k <= 400:
            continue
        out.append({"src": f"vnat:{app}", "ts": ts[:k].tolist(), "size": np.asarray(r.sizes)[o][:k].astype(int).tolist(),
                    "dirn": np.where(d[:k] == d[0], 1, -1).astype(int).tolist(), "proto_udp": int(proto) == 17})
        if len(out) >= n_real:
            break
    for i in range(20):                       # synthetic edge cases: one-way, tiny, bursty, exact ties
        n = int(rng.integers(5, 120))
        ts = np.sort(rng.uniform(0, 1, n)) if i % 4 else np.round(np.arange(n) * 0.02, 6)
        size = rng.integers(40, 1500, n) if i % 3 else np.full(n, 1378)
        dirn = np.ones(n, int) if i % 5 == 0 else np.where(rng.random(n) < 0.5, 1, -1)
        out.append({"src": f"synthetic:{i}", "ts": ts.tolist(), "size": size.astype(int).tolist(),
                    "dirn": dirn.astype(int).tolist(), "proto_udp": bool(i % 2)})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--h5", help="VNAT_Dataframe_release_1.h5 for real parity windows (optional)")
    ap.add_argument("--out", default="veriqos/models/rf_t1.json.gz")
    ap.add_argument("--parity", default="tests/data/ml_parity.json")
    ap.add_argument("--n-real", type=int, default=40)
    a = ap.parse_args()

    df = T.prepare(pd.read_parquet(a.data))
    d = df[df["window"] == "t1"].reset_index(drop=True)
    cols = T.feature_columns(d, strong=False, drop="all")
    X, y = d[cols].fillna(-1.0), d["y"].to_numpy()
    rf = RandomForestClassifier(**PARAMS).fit(X, y)

    counts = d.groupby(["vpn", "label"]).agg(windows=("flow_id", "size"), flows=("flow_id", "nunique"),
                                             sessions=("session_id", "nunique")).reset_index()
    model = {"format": "veriqos-forest-1", "features": cols, "classes": list(T.CLASSES),
             "meta": {"what": "random forest, 100 trees, max_depth 12, min_samples_leaf 2, balanced_subsample",
                      "window": "1 s (t1), >= 5 packets", "trained_on": "VNAT (MIT LL), non-VPN + VPN t1 windows",
                      "rows": int(len(d)), "per_class": counts.to_dict("records"),
                      "validation": ("same setting, VNAT non-VPN, session-held-out test: macro-F1 0.923, "
                                     "5-fold grouped CV 0.887, train non-VPN -> test VPN 0.817 (ml/train.py, 27 Nov 2026)"),
                      "warning": ("experimental: 'call' learned from 3 VoIP audio sessions, no video calls; "
                                  "not validated on our own traffic"),
                      "sklearn": __import__("sklearn").__version__},
             "trees": [tree_json(e) for e in rf.estimators_]}
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    with gzip.open(a.out, "wt", compresslevel=9) as fh:
        json.dump(model, fh, separators=(",", ":"))
    print(f"model: {len(cols)} features, {len(rf.estimators_)} trees, "
          f"{sum(len(t['f']) for t in model['trees'])} nodes -> {a.out} ({os.path.getsize(a.out) / 1024:.0f} kB)")

    rng = np.random.default_rng(T.SEED)
    wins = raw_windows(a.h5, a.n_real, rng) if a.h5 else _synth(rng)
    for w in wins:
        f = F.window_features(np.asarray(w["ts"]), np.asarray(w["size"]), np.asarray(w["dirn"]),
                              17 if w["proto_udp"] else 6)
        w["features"] = {c: float(f[c]) for c in cols}
    Xp = pd.DataFrame([w["features"] for w in wins])[cols].fillna(-1.0)
    P = rf.predict_proba(Xp)
    for w, p in zip(wins, P):
        full = np.zeros(len(T.CLASSES))
        full[np.asarray(rf.classes_, dtype=int)] = p
        w["proba"] = {c: float(v) for c, v in zip(T.CLASSES, full)}
    os.makedirs(os.path.dirname(a.parity) or ".", exist_ok=True)
    with open(a.parity, "w") as fh:
        json.dump({"model": os.path.basename(a.out), "windows": wins}, fh, separators=(",", ":"))
    print(f"parity: {len(wins)} windows -> {a.parity} ({os.path.getsize(a.parity) / 1024:.0f} kB)")


def _synth(rng):
    out = []
    for i in range(40):
        n = int(rng.integers(5, 120))
        ts = np.sort(rng.uniform(0, 1, n))
        out.append({"src": f"synthetic:{i}", "ts": ts.tolist(), "size": rng.integers(40, 1500, n).tolist(),
                    "dirn": np.where(rng.random(n) < 0.5, 1, -1).tolist(), "proto_udp": bool(i % 2)})
    return out


if __name__ == "__main__":
    main()
