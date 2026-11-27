"""Train and compare VeriQoS traffic classifiers on header-only flow features.

Usage
    python train.py --data features/vnat.parquet --out results/vnat
    python train.py --data features/vnat.parquet --test-data features/iscx.parquet --out results/vnat_to_iscx

Protocol (designed to avoid fake-good results)
  1. Hold out 25% of capture *sessions* (never rows) as a final test set.
  2. On the remaining 75% ("dev"): 5-fold StratifiedGroupKFold by session.
     Out-of-fold (OOF) predictions -> model comparison, calibration check, and
     choosing the confidence threshold. Rule thresholds are tuned inside each
     training fold only.
  3. Refit each model on all dev sessions and score it once on the held-out sessions.
  4. Optional cross-dataset test: train on all of --data, test on --test-data.
Each window type (n10, n20, n50, t1, t3, t5) is a separate experiment, so the
windows of one flow never end up in both train and test.
"""
from __future__ import annotations

import argparse
import io
import itertools
import json
import os
import time
import tracemalloc
import warnings

import joblib
import numpy as np
import pandas as pd
from sklearn.base import BaseEstimator, ClassifierMixin, clone
from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import RandomForestClassifier
from sklearn.inspection import permutation_importance
from sklearn.metrics import (accuracy_score, confusion_matrix, f1_score,
                             precision_recall_fscore_support)
from sklearn.model_selection import StratifiedGroupKFold
from sklearn.neighbors import KNeighborsClassifier
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.tree import DecisionTreeClassifier, export_text
from sklearn.utils.class_weight import compute_sample_weight

import features as F

warnings.filterwarnings("ignore", category=UserWarning)
SEED = 42
CLASSES = ["call", "streaming", "bulk", "interactive"]
TARGET_PRECISION = 0.95


# --------------------------------------------------------------------------
# Baselines
# --------------------------------------------------------------------------
class PortBaseline(ClassifierMixin, BaseEstimator):
    """Label by port only: known call ports -> call; otherwise the majority
    training label for that (protocol, service port); unseen -> train majority."""

    def fit(self, X, y, meta=None):
        self.classes_ = np.arange(len(CLASSES))
        key = self._keys(meta)
        df = pd.DataFrame({"k": key, "y": y})
        self.table_ = df.groupby("k")["y"].agg(lambda s: s.value_counts().idxmax()).to_dict()
        self.default_ = int(pd.Series(y).value_counts().idxmax())
        return self

    @staticmethod
    def _keys(meta):
        sp, dp, udp = meta["sport"].to_numpy(), meta["dport"].to_numpy(), meta["proto_udp"].to_numpy()
        svc = np.where(dp < 1024, dp, np.where(sp < 1024, sp, np.minimum(sp, dp)))
        svc = np.where(svc >= 49152, -1, svc)        # ephemeral<->ephemeral: no service port
        return [f"{int(u)}:{int(s)}" for u, s in zip(udp, svc)]

    def predict(self, X, meta=None):
        keys = self._keys(meta)
        call = meta["sig_call_port"].to_numpy() > 0
        out = np.array([self.table_.get(k, self.default_) for k in keys])
        out[call] = CLASSES.index("call")
        return out

    def predict_proba(self, X, meta=None):
        p = np.zeros((len(X), len(CLASSES)))
        p[np.arange(len(X)), self.predict(X, meta)] = 1.0
        return p


class RuleBaseline(ClassifierMixin, BaseEstimator):
    """Hand-written rules with explicit thresholds, grid-tuned on training data only.
       call        : UDP, two-way, frame-clock gaps (10-40 ms) common, moderate sizes
       bulk        : one-way and mostly full-size packets
       streaming   : one-way-ish download that is NOT mostly full size, or has on/off bursts
       interactive : small packets, two-way
       otherwise   : the training majority class"""
    GRID = {"call_iat": [0.3, 0.5, 0.7], "call_size": [250, 400, 700],
            "oneway": [0.1, 0.2, 0.3], "bulk_large": [0.5, 0.7, 0.85],
            "int_size": [150, 300, 500]}

    def _apply(self, X, p):
        g = lambda c: X[c].to_numpy()
        twoway = (g("up_byte_frac") > p["oneway"]) & (g("up_byte_frac") < 1 - p["oneway"])
        oneway = ~twoway
        big = np.maximum(g("up_size_frac_large"), g("dn_size_frac_large"))
        out = np.full(len(X), self.default_)
        inter = twoway & (g("all_size_mean") <= p["int_size"])
        stream = oneway & ((big < p["bulk_large"]) | (g("idle_count") >= 1))
        bulk = oneway & (big >= p["bulk_large"])
        udp = g("proto_udp") > 0 if "proto_udp" in X else np.ones(len(X), bool)
        call = udp & twoway & (g("all_iat_frac_10_40ms") >= p["call_iat"]) \
            & (g("all_size_mean") <= p["call_size"])
        for mask, c in ((inter, "interactive"), (stream, "streaming"), (bulk, "bulk"), (call, "call")):
            out[mask] = CLASSES.index(c)          # later rules win -> call has top priority
        return out

    def fit(self, X, y, meta=None):
        self.classes_ = np.arange(len(CLASSES))
        self.default_ = int(pd.Series(y).value_counts().idxmax())
        best, keys = -1.0, list(self.GRID)
        for vals in itertools.product(*self.GRID.values()):
            p = dict(zip(keys, vals))
            s = f1_score(y, self._apply(X, p), average="macro", labels=self.classes_, zero_division=0)
            if s > best:
                best, self.params_ = s, p
        return self

    def predict(self, X, meta=None):
        return self._apply(X, self.params_)

    def predict_proba(self, X, meta=None):
        p = np.zeros((len(X), len(CLASSES)))
        p[np.arange(len(X)), self.predict(X)] = 1.0
        return p


class XGBLabelSafe(ClassifierMixin, BaseEstimator):
    """XGBoost needs labels 0..k-1; a training fold may miss a class, so re-encode."""

    def __init__(self, **params):
        self.params = params

    def get_params(self, deep=True):
        return dict(self.params)

    def set_params(self, **p):
        self.params.update(p)
        if hasattr(self, "model_"):
            self.model_.set_params(**p)
        return self

    def fit(self, X, y, sample_weight=None):
        from xgboost import XGBClassifier
        self.classes_ = np.unique(y)
        enc = np.searchsorted(self.classes_, y)
        self.model_ = XGBClassifier(**self.params).fit(X, enc, sample_weight=sample_weight)
        return self

    def predict_proba(self, X):
        return self.model_.predict_proba(X)

    def predict(self, X):
        return self.classes_[self.predict_proba(X).argmax(1)]

    @property
    def n_jobs(self):
        return self.params.get("n_jobs")


def make_models():
    from lightgbm import LGBMClassifier
    return {
        "port_baseline": PortBaseline(),
        "rule_baseline": RuleBaseline(),
        "tree_d4": DecisionTreeClassifier(max_depth=4, class_weight="balanced", random_state=SEED),
        "tree_d6": DecisionTreeClassifier(max_depth=6, class_weight="balanced", random_state=SEED),
        "tree_d8": DecisionTreeClassifier(max_depth=8, class_weight="balanced", random_state=SEED),
        "random_forest": RandomForestClassifier(n_estimators=300, min_samples_leaf=2, n_jobs=-1,
                                                class_weight="balanced_subsample", random_state=SEED),
        "random_forest_small": RandomForestClassifier(n_estimators=100, max_depth=12, min_samples_leaf=2,
                                                      n_jobs=-1, class_weight="balanced_subsample",
                                                      random_state=SEED),
        "lightgbm": LGBMClassifier(n_estimators=300, learning_rate=0.05, num_leaves=31,
                                   subsample=0.8, subsample_freq=1, colsample_bytree=0.8,
                                   class_weight="balanced", random_state=SEED, verbose=-1, n_jobs=-1),
        "xgboost": XGBLabelSafe(n_estimators=300, learning_rate=0.1, max_depth=6, subsample=0.8,
                                 colsample_bytree=0.8, tree_method="hist", random_state=SEED,
                                 n_jobs=-1, eval_metric="mlogloss"),
        "knn5": make_pipeline(StandardScaler(), KNeighborsClassifier(n_neighbors=5)),
    }


BASELINES = {"port_baseline", "rule_baseline"}


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def fit_model(name, model, X, y, meta):
    m = clone(model)
    if name in BASELINES:
        return m.fit(X, y, meta)
    if name == "xgboost" or name == "knn5":
        sw = compute_sample_weight("balanced", y)
        if name == "xgboost":
            return m.fit(X, y, sample_weight=sw)
        return m.fit(X, y)                       # kNN has no weights; scaler fitted on train only
    return m.fit(X, y)


def proba_full(m, X, meta=None, name=""):
    """predict_proba with columns for all classes even if a class was absent in training."""
    p = m.predict_proba(X, meta) if name in BASELINES else m.predict_proba(X)
    out = np.zeros((len(X), len(CLASSES)))
    out[:, np.asarray(m.classes_, dtype=int)] = p
    return out


def calibrate(name, model, X, y, groups, meta):
    """Sigmoid calibration with session-grouped inner folds (train data only)."""
    if name in BASELINES:
        return fit_model(name, model, X, y, meta)
    n_inner = min(3, len(set(groups)))
    if n_inner < 2:
        return fit_model(name, model, X, y, meta)
    inner = list(StratifiedGroupKFold(n_splits=n_inner, shuffle=True, random_state=SEED).split(X, y, groups))
    base = clone(model)
    cal = CalibratedClassifierCV(base, method="sigmoid", cv=inner)
    if name == "xgboost":
        cal.fit(X, y, sample_weight=compute_sample_weight("balanced", y))
    else:
        cal.fit(X, y)
    return cal


def metrics(y, pred):
    labels = np.arange(len(CLASSES))
    p, r, f, s = precision_recall_fscore_support(y, pred, labels=labels, zero_division=0)
    out = {"accuracy": accuracy_score(y, pred), "macro_f1": f1_score(y, pred, labels=labels, average="macro", zero_division=0)}
    for i, c in enumerate(CLASSES):
        out.update({f"{c}_precision": p[i], f"{c}_recall": r[i], f"{c}_f1": f[i], f"{c}_support": int(s[i])})
    out["confusion"] = confusion_matrix(y, pred, labels=labels).tolist()
    return out


def reliability(conf, correct, bins=10):
    edges = np.linspace(0, 1, bins + 1)
    rows, ece = [], 0.0
    for lo, hi in zip(edges[:-1], edges[1:]):
        m = (conf > lo) & (conf <= hi)
        if m.sum():
            rows.append({"bin": f"{lo:.1f}-{hi:.1f}", "n": int(m.sum()),
                         "mean_conf": float(conf[m].mean()), "accuracy": float(correct[m].mean())})
            ece += m.mean() * abs(conf[m].mean() - correct[m].mean())
    return rows, float(ece)


def pick_threshold(conf, correct, target=TARGET_PRECISION):
    """Lowest threshold whose labelled flows reach the target precision."""
    for t in np.round(np.arange(0.30, 1.0001, 0.01), 2):
        m = conf >= t
        if m.sum() >= 20 and correct[m].mean() >= target:
            return float(t)
    return None


def pick_class_thresholds(P, y, target=TARGET_PRECISION, min_n=10):
    """One threshold per predicted class: the lowest confidence at which flows
    predicted as that class reach the target precision (on OOF data).
    A class that never reaches it gets 1.01 = always 'unknown'."""
    conf, pred = P.max(1), P.argmax(1)
    thr = {}
    for c in range(len(CLASSES)):
        thr[c] = 1.01
        for t in np.round(np.arange(0.30, 1.0001, 0.01), 2):
            m = (pred == c) & (conf >= t)
            if m.sum() >= min_n and (y[m] == c).mean() >= target:
                thr[c] = float(t)
                break
    return thr


def abstain_report_cls(P, y, thr):
    conf, pred = P.max(1), P.argmax(1)
    lab = conf >= np.array([thr[c] for c in pred])
    out = {"thresholds": {CLASSES[c]: t for c, t in thr.items()}, "coverage": float(lab.mean()),
           "precision_labelled": float((pred[lab] == y[lab]).mean()) if lab.any() else None}
    for c, name in enumerate(CLASSES):
        m = lab & (pred == c)
        out[f"{name}_precision_labelled"] = float((y[m] == c).mean()) if m.any() else None
        out[f"{name}_coverage"] = float(lab[y == c].mean()) if (y == c).any() else None
    return out


def abstain_report(P, y, t, hard=False):
    conf, pred = P.max(1), P.argmax(1)
    if hard:   # rule baselines: no confidence score, so they always label everything
        cm = pred == CLASSES.index("call")
        return {"threshold": "n/a (no score)", "coverage": 1.0, "precision_labelled": float((pred == y).mean()),
                "call_precision_labelled": float((y[cm] == CLASSES.index("call")).mean()) if cm.any() else None,
                "macro_f1_labelled": float(f1_score(y, pred, labels=np.arange(len(CLASSES)), average="macro", zero_division=0))}
    if t is None:
        return {"threshold": None, "coverage": 0.0, "precision_labelled": None, "call_precision_labelled": None}
    m = conf >= t
    cm = m & (pred == CLASSES.index("call"))
    return {"threshold": t, "coverage": float(m.mean()),
            "precision_labelled": float((pred[m] == y[m]).mean()) if m.any() else None,
            "call_precision_labelled": float((y[cm] == CLASSES.index("call")).mean()) if cm.any() else None,
            "macro_f1_labelled": float(f1_score(y[m], pred[m], labels=np.arange(len(CLASSES)), average="macro", zero_division=0)) if m.any() else None}


def speed_and_size(name, m, X, meta):
    buf = io.BytesIO()
    joblib.dump(m, buf, compress=3)
    Xb = X.iloc[:min(len(X), 2000)]
    mb = meta.iloc[:len(Xb)]
    proba_full(m, Xb, mb, name)                               # warm-up
    t0 = time.perf_counter()
    for _ in range(3):
        proba_full(m, Xb, mb, name)
    batch_us = (time.perf_counter() - t0) / 3 / len(Xb) * 1e6
    # single-flow latency, as a gateway would call it: one numpy row, one thread
    est = m.steps[-1][1] if hasattr(m, "steps") else m
    if hasattr(est, "n_jobs"):
        est.set_params(n_jobs=1)
    lat = []
    for i in range(min(200, len(Xb))):
        if name in BASELINES:
            row, mrow = Xb.iloc[i:i + 1], mb.iloc[i:i + 1]
            t0 = time.perf_counter()
            m.predict(row, mrow)
        else:
            row = Xb.to_numpy()[i:i + 1]
            t0 = time.perf_counter()
            m.predict_proba(row)
        lat.append(time.perf_counter() - t0)
    if hasattr(est, "n_jobs"):
        est.set_params(n_jobs=-1)
    tracemalloc.start()
    proba_full(m, Xb, mb, name)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {"us_per_flow_batch": batch_us, "us_single_flow_median": float(np.median(lat) * 1e6),
            "model_kb": len(buf.getvalue()) / 1024, "predict_peak_mb_2000": peak / 2**20}


# --------------------------------------------------------------------------
# Experiment
# --------------------------------------------------------------------------
DROP_SETS = {"all": set(), "no_proto": {"proto_udp"},
             # min packet size also encodes TCP vs UDP (52-byte pure ACKs), so drop it too
             "no_proto_strict": {"proto_udp", "all_size_min", "up_size_min", "dn_size_min"}}


def feature_columns(df, strong: bool, drop: str = "all"):
    return [c for c in _feature_columns(df, strong) if c not in DROP_SETS[drop]]


def _feature_columns(df, strong: bool):
    banned = set(F.META_COLS) | {"y"}           # never the label, ids, IPs or ports
    cols = [c for c in df.columns if c not in banned and pd.api.types.is_numeric_dtype(df[c])]
    assert not {"y", "label", "sport", "dport", "session_id"} & set(cols), "label/port leak into features"
    if not strong:
        cols = [c for c in cols if c not in F.STRONG_COLS]
    return [c for c in cols if df[c].notna().any()]          # drop all-NaN (source lacks them)


def prepare(df):
    df = df[df["label"].isin(CLASSES)].copy()
    df["y"] = df["label"].map({c: i for i, c in enumerate(CLASSES)}).astype(int)
    return df.reset_index(drop=True)


def holdout_split(df, frac=0.25):
    """Pick ~frac of sessions per class as held-out test (session-level stratification)."""
    rng = np.random.default_rng(SEED)
    sess = df.groupby("session_id")["y"].agg(lambda s: s.value_counts().idxmax())
    test = []
    for c, ss in sess.groupby(sess):
        ids = ss.index.to_numpy()
        rng.shuffle(ids)
        k = int(round(len(ids) * frac))
        if len(ids) >= 3:
            test.extend(ids[:max(k, 1)])
    te = df["session_id"].isin(test).to_numpy()
    return ~te, te


def run_window(df, window, strong, models, n_splits=5, do_extras=True, out_dir=None, drop="all"):
    d = df[df["window"] == window].reset_index(drop=True)
    cols = feature_columns(d, strong, drop)
    X = d[cols].fillna(-1.0)
    meta = d[["sport", "dport"]].assign(proto_udp=d["proto_udp"], sig_call_port=d["sig_call_port"])
    y, groups = d["y"].to_numpy(), d["session_id"].to_numpy()
    dev, te = holdout_split(d)
    Xd, yd, gd, md = X[dev], y[dev], groups[dev], meta[dev]
    Xt, yt, mt = X[te], y[te], meta[te]
    # every session lands in exactly one validation fold; a class with fewer
    # sessions than folds simply appears in fewer validation folds
    k = int(min(n_splits, len(set(gd))))
    folds = list(StratifiedGroupKFold(n_splits=k, shuffle=True, random_state=SEED).split(Xd, yd, gd))
    for tr, va in folds:
        assert not set(gd[tr]) & set(gd[va]), "session leak between folds"
    assert not set(groups[dev]) & set(groups[te]), "session leak into holdout"

    results = {}
    for name, model in models.items():
        t0 = time.perf_counter()
        oof = np.zeros((len(yd), len(CLASSES)))
        oof_cal = np.zeros_like(oof)
        for tr, va in folds:
            m = fit_model(name, model, Xd.iloc[tr], yd[tr], md.iloc[tr])
            oof[va] = proba_full(m, Xd.iloc[va], md.iloc[va], name)
            if do_extras:
                mc = calibrate(name, model, Xd.iloc[tr], yd[tr], gd[tr], md.iloc[tr])
                oof_cal[va] = proba_full(mc, Xd.iloc[va], md.iloc[va], name)
        r = {"window": window, "strong_signals": strong, "n_features": len(cols),
             "n_dev_flows": int(len(yd)), "n_test_flows": int(len(yt)),
             "n_dev_sessions": int(len(set(gd))), "n_test_sessions": int(len(set(groups[te]))),
             "cv_folds": k}
        r.update({f"cv_{a}": b for a, b in metrics(yd, oof.argmax(1)).items()})
        final = fit_model(name, model, Xd, yd, md)
        pt = proba_full(final, Xt, mt, name).argmax(1)
        r.update({f"test_{a}": b for a, b in metrics(yt, pt).items()})
        s0 = d.loc[te, "segment"].to_numpy() == 0 if "segment" in d else np.ones(len(yt), bool)
        r["test_flowstart_macro_f1"] = metrics(yt[s0], pt[s0])["macro_f1"] if s0.any() else None
        if do_extras:
            conf, correct = oof_cal.max(1), oof_cal.argmax(1) == yd
            r["cv_reliability"], r["cv_ece"] = reliability(conf, correct)
            thr = pick_threshold(conf, correct)
            hard = name in BASELINES
            r["cv_abstain"] = abstain_report(oof_cal, yd, thr, hard)
            final_cal = calibrate(name, model, Xd, yd, gd, md)
            Pt = proba_full(final_cal, Xt, mt, name)
            r["test_abstain"] = abstain_report(Pt, yt, thr, hard)
            if not hard:
                cthr = pick_class_thresholds(oof_cal, yd)
                r["cv_abstain_cls"] = abstain_report_cls(oof_cal, yd, cthr)
                r["test_abstain_cls"] = abstain_report_cls(Pt, yt, cthr)
            r["test_reliability"], r["test_ece"] = reliability(Pt.max(1), Pt.argmax(1) == yt)
            r.update(speed_and_size(name, final, Xt if len(Xt) else Xd, mt if len(Xt) else md))
            if out_dir:
                joblib.dump({"model": final, "calibrated": final_cal, "features": cols, "classes": CLASSES,
                             "threshold": thr}, os.path.join(out_dir, f"model_{name}_{window}_{'S' if strong else 'B'}.joblib"))
        r["train_seconds"] = time.perf_counter() - t0
        results[name] = r
        print(f"  {window:>4} strong={int(strong)} {name:<14} cv_macroF1={r['cv_macro_f1']:.3f} "
              f"test_macroF1={r['test_macro_f1']:.3f} call_prec(test)={r['test_call_precision']:.3f}", flush=True)
    return results, (X, y, dev, te, cols, meta)


def cross_dataset(train_df, test_df, window, strong, models, drop="all"):
    tr = train_df[train_df["window"] == window].reset_index(drop=True)
    te = test_df[test_df["window"] == window].reset_index(drop=True)
    cols = [c for c in feature_columns(tr, strong, drop) if c in te.columns and te[c].notna().any()]
    meta = lambda d: d[["sport", "dport"]].assign(proto_udp=d["proto_udp"], sig_call_port=d["sig_call_port"])
    out = {}
    for name, model in models.items():
        m = fit_model(name, model, tr[cols].fillna(-1.0), tr["y"].to_numpy(), meta(tr))
        pred = proba_full(m, te[cols].fillna(-1.0), meta(te), name).argmax(1)
        out[name] = metrics(te["y"].to_numpy(), pred)
        print(f"  cross {window} {name:<14} macroF1={out[name]['macro_f1']:.3f} acc={out[name]['accuracy']:.3f}")
    return out


def tree_to_python(tree, cols, fn="classify_flow"):
    t = tree.tree_
    lines = [f"def {fn}(f):", '    """Auto-generated from DecisionTreeClassifier. f = dict of features.',
             '    Returns (label, confidence) where confidence = leaf class share."""']

    def rec(node, depth):
        ind = "    " * depth
        if t.children_left[node] == -1:
            v = t.value[node][0]
            share = v / v.sum()
            k = int(np.argmax(share))
            lines.append(f"{ind}return {CLASSES[int(tree.classes_[k])]!r}, {share[k]:.3f}")
            return
        c, thr = cols[t.feature[node]], t.threshold[node]
        lines.append(f"{ind}if f[{c!r}] <= {thr:.6g}:")
        rec(t.children_left[node], depth + 1)
        lines.append(f"{ind}else:")
        rec(t.children_right[node], depth + 1)

    rec(0, 1)
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--test-data", help="other dataset for a cross-dataset test")
    ap.add_argument("--out", default="results")
    ap.add_argument("--main-window", default="n20")
    ap.add_argument("--models", default="all")
    ap.add_argument("--features", default="all", choices=["all", "no_proto", "no_proto_strict"])
    ap.add_argument("--windows", default=None, help="comma list for the time-to-first-label sweep (default: all)")
    ap.add_argument("--query", help="pandas query on --data, e.g. 'vpn == 0'")
    ap.add_argument("--test-query", help="pandas query on --test-data, e.g. 'vpn == 1'")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    np.random.seed(SEED)

    raw = pd.read_parquet(args.data)
    df = prepare(raw.query(args.query) if args.query else raw)
    print("rows per window/label:\n", df.groupby(["window", "label"]).size().unstack(fill_value=0))
    print("sessions per label:\n", df.groupby("label")["session_id"].nunique())
    models = make_models()
    if args.models != "all":
        models = {k: v for k, v in models.items() if k in args.models.split(",")}

    all_res = {}
    print("\n== Main window, full evaluation ==")
    md0 = df[df["window"] == args.main_window]
    has_strong = any(md0[c].notna().any() and md0[c].nunique() > 1 for c in F.STRONG_COLS if c in md0)
    if not has_strong:
        print("  (strong header signals unavailable or constant in this data -> 'with signals' run skipped)")
    for strong in ((False, True) if has_strong else (False,)):
        res, ctx = run_window(df, args.main_window, strong, models, out_dir=args.out, drop=args.features)
        all_res[f"{args.main_window}_{'S' if strong else 'B'}"] = res
    print("\n== Time to first label (all windows, no extras) ==")
    for w in (args.windows.split(",") if args.windows else sorted(df["window"].unique())):
        if w == args.main_window:
            continue
        res, _ = run_window(df, w, False, models, do_extras=False, drop=args.features)
        all_res[f"{w}_B"] = res

    # feature importance + tree export for the main window (base features)
    d = df[df["window"] == args.main_window].reset_index(drop=True)
    cols = feature_columns(d, False, args.features)
    X = d[cols].fillna(-1.0)
    y = d["y"].to_numpy()
    dev, te = holdout_split(d)
    imp = {}
    for name in ("lightgbm", "random_forest", "tree_d6"):
        if name in models:
            m = fit_model(name, models[name], X[dev], y[dev], None)
            pi = permutation_importance(m, X[te], y[te], scoring="f1_macro", n_repeats=5, random_state=SEED, n_jobs=1)
            imp[name] = sorted(zip(cols, pi.importances_mean, pi.importances_std), key=lambda z: -z[1])[:10]
    for depth in (4, 6, 8):
        name = f"tree_d{depth}"
        if name in models:
            m = fit_model(name, models[name], X[dev], y[dev], None)
            with open(os.path.join(args.out, f"{name}_rules.txt"), "w") as fh:
                fh.write(export_text(m, feature_names=cols, class_names=[CLASSES[i] for i in m.classes_], show_weights=True))
            code = tree_to_python(m, cols)
            with open(os.path.join(args.out, f"{name}_classifier.py"), "w") as fh:
                fh.write(code)
            # check the exported code agrees with sklearn, and time it
            ns = {}
            exec(code, ns)
            recs = X[te].to_dict("records")
            t0 = time.perf_counter()
            labs = [ns["classify_flow"](r)[0] for r in recs]
            us = (time.perf_counter() - t0) / max(len(recs), 1) * 1e6
            agree = np.mean(np.array(labs) == np.array([CLASSES[i] for i in m.predict(X[te])]))
            imp[f"_{name}_export"] = [("agreement_with_sklearn", float(agree), 0.0), ("us_per_flow_pure_python", us, 0.0)]
            print(f"  exported {name}: agreement={agree:.4f}, {us:.2f} us/flow in pure Python")

    cross = {}
    if args.test_data:
        print("\n== Cross-dataset ==")
        traw = pd.read_parquet(args.test_data)
        td = prepare(traw.query(args.test_query) if args.test_query else traw)
        for strong in ((False, True) if has_strong else (False,)):
            cross[f"{args.main_window}_{'S' if strong else 'B'}"] = cross_dataset(df, td, args.main_window, strong, models, args.features)

    with open(os.path.join(args.out, "results.json"), "w") as fh:
        json.dump({"results": all_res, "importance": imp, "cross": cross}, fh, indent=1, default=float)
    write_summary(all_res, imp, cross, args)


def write_summary(all_res, imp, cross, args):
    rows = []
    for key, res in all_res.items():
        for name, r in res.items():
            row = {"setting": key, "model": name, "cv_macro_f1": r["cv_macro_f1"], "cv_accuracy": r["cv_accuracy"],
                   "cv_call_precision": r["cv_call_precision"], "test_macro_f1": r["test_macro_f1"],
                   "test_accuracy": r["test_accuracy"], "test_call_precision": r["test_call_precision"],
                   "test_call_recall": r["test_call_recall"],
                   "test_flowstart_macro_f1": r.get("test_flowstart_macro_f1")}
            if "test_abstain" in r:
                row.update({"cv_ece": r["cv_ece"], "threshold": r["test_abstain"]["threshold"],
                            "test_coverage": r["test_abstain"]["coverage"],
                            "test_precision_labelled": r["test_abstain"]["precision_labelled"],
                            "us_per_flow": r["us_per_flow_batch"], "us_single": r["us_single_flow_median"],
                            "model_kb": r["model_kb"]})
            rows.append(row)
    s = pd.DataFrame(rows)
    s.to_csv(os.path.join(args.out, "summary.csv"), index=False)
    with open(os.path.join(args.out, "summary.md"), "w") as fh:
        main = s[s["setting"].str.startswith(args.main_window)]
        fh.write(f"# Summary - main window {args.main_window}\n\n" + main.round(3).to_markdown(index=False) + "\n\n")
        tfl = s.pivot_table(index="model", columns="setting", values="test_macro_f1")
        fh.write("# Time to first label (held-out macro-F1, base features)\n\n" + tfl.round(3).to_markdown() + "\n\n")
        for name, lst in imp.items():
            fh.write(f"## Top features - {name} (permutation, drop in macro-F1)\n\n")
            for c, mu, sd in lst:
                fh.write(f"- {c}: {mu:.3f} ± {sd:.3f}\n")
            fh.write("\n")
        for key, res in cross.items():
            fh.write(f"# Cross-dataset {key}\n\n" + pd.DataFrame(
                {n: {"macro_f1": r["macro_f1"], "accuracy": r["accuracy"], "call_precision": r["call_precision"]}
                 for n, r in res.items()}).T.round(3).to_markdown() + "\n\n")
    print(f"\nWrote {args.out}/summary.md, summary.csv, results.json")


if __name__ == "__main__":
    main()
