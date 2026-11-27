"""Gateway-view windows for comparing the ML model with the gateway's own rules.

The gateway does not see "t1 windows from ml/features.py". It cuts each flow into
2-second detector steps (veriqos/classifier.py flow_windows_rows) and
  * the rules score each step with rules_classify() (>= 10 packets per step);
  * the ML switch splits each step into two 1-second halves, scores each half with
    >= 5 packets, and averages the probabilities (veriqos/ml_classifier.py classify).

steps_for_flow() replays one labelled flow through exactly that code, so both
classifiers are judged on the same steps of the same flows. It returns, per step,
the rules answer and the gateway-computed features of each usable 1-second half;
any exported forest can then be scored on those halves later (score_steps()).

Ports and addresses only build the detector rows (the gateway needs them to key
flows); the rules and the forest never use them as features.
"""
from __future__ import annotations

import ipaddress
import os
import sys

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
from veriqos import classifier as RC   # noqa: E402
from veriqos import ml_classifier as MC  # noqa: E402

HOME_IP, REMOTE_IP = "10.0.1.2", "198.51.100.7"
LAN = [ipaddress.ip_network("10.0.1.0/24")]
MAX_STEPS = 30          # per flow, spread evenly, so a few very long calls cannot dominate
TO_CTRL = MC.TO_CONTROLLER          # call -> video_call, streaming -> bulk, ...
CTRL = ["interactive", "video_call", "bulk"]


def steps_for_flow(ts, size, dirn, proto: int, max_steps: int = MAX_STEPS) -> list[dict]:
    """ts (s), size (IP length), dirn (+1 = from the home device). Returns
    [{"step", "rules_label", "rules_conf", "halves": [feature dict, ...]}]."""
    ts = np.asarray(ts, dtype=float)
    o = np.argsort(ts, kind="stable")
    ts, size, dirn = ts[o] - ts[o][0], np.asarray(size)[o], np.asarray(dirn)[o]
    pname = "udp" if proto == 17 else "tcp"
    step_of = (ts // RC.WINDOW_S).astype(int)
    steps = np.unique(step_of)
    if len(steps) > max_steps:
        steps = steps[np.unique(np.linspace(0, len(steps) - 1, max_steps).round().astype(int))]
    out = []
    for s in steps:
        m = step_of == s
        rows = [{"t": float(t), "dir": "up" if d > 0 else "down", "proto": pname,
                 "src": HOME_IP if d > 0 else REMOTE_IP, "sport": 40000 if d > 0 else 443,
                 "dst": REMOTE_IP if d > 0 else HOME_IP, "dport": 443 if d > 0 else 40000, "length": int(z)}
                for t, d, z in zip(ts[m], dirn[m], size[m])]
        wins = RC.flow_windows_rows(rows, t0=float(s) * RC.WINDOW_S, lan=LAN)
        if wins:
            rl, rc, _ = RC.rules_classify(wins[0])
        else:
            rl, rc = "too_few_pkts", 0.0
        pk = [(r["t"], r["dir"], r["length"]) for r in rows]
        halves = [MC.window_features([p[0] for p in ps], [p[2] for p in ps],
                                     [1 if p[1] == "up" else -1 for p in ps], proto == 17)
                  for ps in MC.sub_windows(pk, float(s) * RC.WINDOW_S)]
        out.append({"step": int(s), "rules_label": rl, "rules_conf": float(rc), "halves": halves})
    return out


def flatten(steps: list[dict], meta: dict) -> tuple[list[dict], list[dict]]:
    """-> (step rows, half rows) for two DataFrames joined on (flow_id, step)."""
    srows, hrows = [], []
    for st in steps:
        srows.append(dict(meta, step=st["step"], rules_label=st["rules_label"], rules_conf=st["rules_conf"],
                          n_halves=len(st["halves"])))
        for k, f in enumerate(st["halves"]):
            hrows.append(dict({"flow_id": meta["flow_id"], "step": st["step"], "half": k}, **f))
    return srows, hrows


def forest_proba(forest):
    """(proba_fn, classes, features) for a veriqos-forest-1 model loaded with ml_classifier.Forest."""
    fn = lambda X: np.array([[p[c] for c in forest.classes] for p in (forest.proba(r) for r in X.to_dict("records"))])
    return fn, list(forest.classes), list(forest.features)


def sklearn_proba(model, classes, features):
    """(proba_fn, classes, features) for a fitted scikit-learn style model (NaN -> -1, as in training)."""
    return (lambda X: model.predict_proba(X[features].fillna(-1.0))), list(classes), list(features)


def score_steps(steps: pd.DataFrame, halves: pd.DataFrame, scorer) -> pd.DataFrame:
    """Gateway ML answer per step: average the halves' probabilities, merge to controller
    labels, 'unknown' below ml_classifier.UNKNOWN_BELOW. scorer = forest_proba(...) or sklearn_proba(...)."""
    fn, classes, feats = scorer
    if halves.empty:
        return steps.assign(ml_label="too_few_pkts", ml_conf=0.0)
    P = fn(halves[feats])
    h = halves[["flow_id", "step"]].copy()
    for k, c in enumerate(classes):
        h[c] = P[:, k]
    avg = h.groupby(["flow_id", "step"])[classes].mean()
    merged = pd.DataFrame({c: sum((avg[m] for m in classes if TO_CTRL[m] == c), pd.Series(0.0, index=avg.index))
                           for c in CTRL})
    lab = merged.idxmax(axis=1)
    conf = merged.max(axis=1)
    lab = lab.where(conf >= MC.UNKNOWN_BELOW, "unknown")
    res = pd.DataFrame({"ml_label": lab, "ml_conf": conf}).reset_index()
    out = steps.merge(res, on=["flow_id", "step"], how="left")
    out["ml_label"] = out["ml_label"].fillna("too_few_pkts")
    out["ml_conf"] = out["ml_conf"].fillna(0.0)
    return out
