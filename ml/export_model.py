"""Train the gateway's random forest and export it as plain JSON (no pickle, no scikit-learn on the gateway).

Usage (on a training laptop with ml/requirements-ml.txt installed):
    python ml/export_model.py --data features/vnat.parquet --h5 VNAT_Dataframe_release_1.h5
        --out results/export/model.json.gz --parity results/export/parity.json

What it does
  1. Trains RandomForestClassifier(100 trees, max_depth 12, min_samples_leaf 2, balanced_subsample) - the
     "random_forest_small" setting compared in ml/train.py - on every 1-second ("t1") window in --data
     (non-VPN and VPN rows together: more examples, and the VPN rows were the hardest test).
  2. Writes the trees as JSON (format "veriqos-forest-1"), gzip-compressed.
  3. Writes a parity file: raw packet windows (real VNAT flows from --h5 plus synthetic ones), the features
     ml/features.py computes for them, and scikit-learn's probabilities.
  This was the recipe of the first, VNAT/Purdue-trained model. That model is no longer in the repository
  (the datasets' licences do not allow shipping it); the shipped models come from ml/own_cv.py on our own
  recordings, and the test fixture comes from ml/make_parity.py (synthetic traffic only). tree_json() below is
  the exporter all of them use.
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


def _purdue_hook(meta, flow):
    """First-second window of a kept Purdue flow, as the gateway would see it (prepare_purdue.py packets)."""
    ts = np.asarray(flow["ts"], float)
    o = np.argsort(ts, kind="stable")
    ts = ts[o] - ts[o][0]
    k = int(np.searchsorted(ts, 1.0, side="right"))
    if not F.MIN_PKTS <= k <= 400:
        return None
    return {"src": f"purdue:{meta['app']}:{meta['label']}", "ts": ts[:k].tolist(),
            "size": np.asarray(flow["size"])[o][:k].astype(int).tolist(),
            "dirn": np.asarray(flow["dirn"])[o][:k].astype(int).tolist(), "proto_udp": int(flow["proto"]) == 17}


def purdue_windows(zpath, per_app=5):
    """Real Purdue windows for the parity file: up to `per_app` call windows per app (+ bulk ones met on the way),
    from the first sessions of each app in name order (deterministic)."""
    import prepare_purdue as P
    src = P.Source(zpath)
    sessions, _ = P.find_sessions(src.names())
    out, got = [], {}
    for s in sessions:
        app = P.APPS[s[0]]
        if got.get(app, 0) >= per_app:
            continue
        res = P.process_session((zpath, s, False, _purdue_hook))
        for w in res[4]:
            if w is None:
                continue
            if w["src"].endswith(":call"):
                if got.get(app, 0) >= per_app:
                    continue
                got[app] = got.get(app, 0) + 1
            out.append(w)
        if len(got) == len(P.APPS) and min(got.values()) >= per_app:
            break
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True, nargs="+", help="one or more feature Parquet files")
    ap.add_argument("--equal-weight", action="store_true", help="equal total training weight per dataset")
    ap.add_argument("--purdue-zip", help="pam2026.zip: adds real Purdue call windows to the parity file")
    ap.add_argument("--trained-on", help="text for meta.trained_on")
    ap.add_argument("--validation", help="text for meta.validation")
    ap.add_argument("--warning", help="text for meta.warning")
    ap.add_argument("--h5", help="VNAT_Dataframe_release_1.h5 for real parity windows (optional)")
    ap.add_argument("--out", default="results/export/model.json.gz")
    ap.add_argument("--parity", default="results/export/parity.json")
    ap.add_argument("--n-real", type=int, default=40)
    a = ap.parse_args()

    frames = []
    for path in a.data:
        f = pd.read_parquet(path)
        if "dataset" not in f:
            f["dataset"] = os.path.basename(path).split(".")[0]
        frames.append(f)
    df = T.prepare(pd.concat(frames, ignore_index=True))
    d = df[df["window"] == "t1"].reset_index(drop=True)
    cols = T.feature_columns(d, strong=False, drop="all")
    X, y = d[cols].fillna(-1.0), d["y"].to_numpy()
    w = None
    if a.equal_weight:
        n = d["dataset"].map(d["dataset"].value_counts()).to_numpy(float)
        w = len(d) / (d["dataset"].nunique() * n)
    rf = RandomForestClassifier(**PARAMS).fit(X, y, sample_weight=w)

    counts = d.groupby(["dataset", "vpn", "label"]).agg(windows=("flow_id", "size"), flows=("flow_id", "nunique"),
                                                        sessions=("session_id", "nunique")).reset_index()
    model = {"format": "veriqos-forest-1", "features": cols, "classes": list(T.CLASSES),
             "meta": {"what": "random forest, 100 trees, max_depth 12, min_samples_leaf 2, balanced_subsample",
                      "window": "1 s (t1), >= 5 packets",
                      "trained_on": a.trained_on or "VNAT (MIT LL), non-VPN + VPN t1 windows",
                      "rows": int(len(d)), "per_class": counts.to_dict("records"),
                      "validation": a.validation or (
                          "same setting, VNAT non-VPN, session-held-out test: macro-F1 0.923, "
                          "5-fold grouped CV 0.887, train non-VPN -> test VPN 0.817 (ml/train.py, 27 Nov 2026)"),
                      "warning": a.warning or ("experimental: 'call' learned from 3 VoIP audio sessions, no video calls; "
                                               "not validated on our own traffic"),
                      "equal_weight_per_dataset": bool(a.equal_weight),
                      "sklearn": __import__("sklearn").__version__},
             "trees": [tree_json(e) for e in rf.estimators_]}
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    with gzip.open(a.out, "wt", compresslevel=9) as fh:
        json.dump(model, fh, separators=(",", ":"))
    print(f"model: {len(cols)} features, {len(rf.estimators_)} trees, "
          f"{sum(len(t['f']) for t in model['trees'])} nodes -> {a.out} ({os.path.getsize(a.out) / 1024:.0f} kB)")

    rng = np.random.default_rng(T.SEED)
    wins = raw_windows(a.h5, a.n_real, rng) if a.h5 else _synth(rng)
    if a.purdue_zip:
        pw = purdue_windows(a.purdue_zip)
        print(f"parity: {sum(w['src'].endswith(':call') for w in pw)} Purdue call windows, {len(pw)} Purdue windows in all")
        wins += pw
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
