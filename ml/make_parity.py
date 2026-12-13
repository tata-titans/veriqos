#!/usr/bin/env python3
"""Build the ML parity fixture for tests/test_ml_classifier.py from SYNTHETIC traffic only (no dataset needed).

    python ml/make_parity.py            # writes tests/data/parity_model.json.gz + tests/data/ml_parity.json

What it checks, once the test runs on the gateway's pure-Python code:
  1. veriqos/ml_classifier.window_features() == ml/features.py (numpy) on the same packets, for every feature the
     shipped model uses;
  2. the pure-Python tree walker == scikit-learn's predict_proba, on a small forest exported in the same
     "veriqos-forest-1" format (ml/export_model.tree_json) as the shipped models.
The small forest is trained on the synthetic windows themselves and is only a test fixture: it is never used to
classify traffic. Synthetic windows (deterministic seed): call-like two-way UDP frames, game-like small two-way
packets, bulk downloads, bursty video chunks, plus edge cases (one-way, tiny, exact ties).
"""
from __future__ import annotations

import gzip
import json
import os
import sys

import numpy as np
import pandas as pd
from sklearn.ensemble import ExtraTreesClassifier

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import features as F          # noqa: E402
import train as T             # noqa: E402
from export_model import tree_json   # noqa: E402

SHIPPED = os.path.join(ROOT, "veriqos", "models", "own_gw2.json.gz")
OUT_MODEL = os.path.join(ROOT, "tests", "data", "parity_model.json.gz")
OUT_PARITY = os.path.join(ROOT, "tests", "data", "ml_parity.json")


def window(rng, kind, i):
    """One second of one flow, as the gateway sees it: ts from 0, IP lengths, +1 up / -1 down, UDP or not."""
    if kind == "call":            # ~30 frames/s each way, 1-3 packets per frame, medium sizes
        fr = np.arange(0, 1, 1 / rng.uniform(25, 35))
        ts, size, dirn = [], [], []
        for t in fr:
            for d in (1, -1):
                for k in range(int(rng.integers(1, 4))):
                    ts.append(t + rng.uniform(0, 0.004) + k * 0.0003)
                    size.append(int(rng.integers(300, 1200)))
                    dirn.append(d)
        udp, label = True, "call"
    elif kind == "game":          # small packets both ways at a high, steady rate
        n = int(rng.integers(40, 120))
        ts = np.sort(rng.uniform(0, 1, n)).tolist()
        size = rng.integers(60, 260, n).tolist()
        dirn = np.where(rng.random(n) < 0.5, 1, -1).tolist()
        udp, label = True, "interactive"
    elif kind == "bulk":          # full-size packets down, small ACKs up, continuous
        n = int(rng.integers(150, 380))
        ts = np.sort(rng.uniform(0, 1, n)).tolist()
        dirn = np.where(rng.random(n) < 0.3, 1, -1).tolist()
        size = [52 if d > 0 else 1378 for d in dirn]
        udp, label = bool(i % 3 == 0), "bulk"
    elif kind == "video":         # chunks: a burst of full packets, then idle
        ts, size, dirn = [], [], []
        start = rng.uniform(0, 0.3)
        for k in range(int(rng.integers(30, 120))):
            d = 1 if k % 6 == 0 else -1
            ts.append(start + k * rng.uniform(0.0005, 0.002))
            size.append(80 if d > 0 else 1350)
            dirn.append(d)
        udp, label = bool(i % 2 == 0), "streaming"
    else:                         # edge cases: one-way, tiny, bursty, exact ties
        n = int(rng.integers(5, 120))
        ts = (np.round(np.arange(n) * 0.02, 6) if i % 4 == 0 else np.sort(rng.uniform(0, 1, n))).tolist()
        size = (np.full(n, 1378) if i % 3 == 0 else rng.integers(40, 1500, n)).tolist()
        dirn = (np.ones(n, int) if i % 5 == 0 else np.where(rng.random(n) < 0.5, 1, -1)).tolist()
        udp, label = bool(i % 2), T.CLASSES[i % len(T.CLASSES)]
    o = np.argsort(ts, kind="stable")
    ts = np.asarray(ts, float)[o]
    ts = ts - ts[0]
    return {"src": f"synthetic:{kind}:{i}", "ts": np.round(ts, 6).tolist(), "size": np.asarray(size, int)[o].tolist(),
            "dirn": np.asarray(dirn, int)[o].tolist(), "proto_udp": udp}, label


def main():
    with gzip.open(SHIPPED, "rt") as fh:
        cols = json.load(fh)["features"]
    rng = np.random.default_rng(T.SEED)
    wins, labels = [], []
    for kind, n in (("call", 15), ("game", 15), ("bulk", 15), ("video", 15), ("edge", 20)):
        for i in range(n):
            w, y = window(rng, kind, i)
            wins.append(w)
            labels.append(T.CLASSES.index(y))
    for w in wins:
        f = F.window_features(np.asarray(w["ts"]), np.asarray(w["size"]), np.asarray(w["dirn"]),
                              17 if w["proto_udp"] else 6)
        w["features"] = {c: float(f[c]) for c in cols}
    X = pd.DataFrame([w["features"] for w in wins])[cols].fillna(-1.0)
    et = ExtraTreesClassifier(n_estimators=20, max_depth=8, min_samples_leaf=2, random_state=T.SEED).fit(X, labels)
    model = {"format": "veriqos-forest-1", "features": cols, "classes": list(T.CLASSES),
             "meta": {"what": "TEST FIXTURE ONLY: small ExtraTrees on synthetic windows (ml/make_parity.py); "
                              "never used to classify traffic",
                      "sklearn": __import__("sklearn").__version__},
             "trees": [tree_json(e) for e in et.estimators_]}
    with gzip.open(OUT_MODEL, "wt", compresslevel=9) as fh:
        json.dump(model, fh, separators=(",", ":"))
    P = et.predict_proba(X)
    for w, p in zip(wins, P):
        full = np.zeros(len(T.CLASSES))
        full[np.asarray(et.classes_, dtype=int)] = p
        w["proba"] = {c: float(v) for c, v in zip(T.CLASSES, full)}
    with open(OUT_PARITY, "w") as fh:
        json.dump({"model": os.path.basename(OUT_MODEL), "features_of": os.path.basename(SHIPPED),
                   "windows": wins}, fh, separators=(",", ":"))
    print(f"{len(wins)} synthetic windows, {len(cols)} features -> {OUT_PARITY} "
          f"({os.path.getsize(OUT_PARITY) / 1024:.0f} kB); model -> {OUT_MODEL} "
          f"({os.path.getsize(OUT_MODEL) / 1024:.0f} kB)")


if __name__ == "__main__":
    main()
