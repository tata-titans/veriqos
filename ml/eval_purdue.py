"""Step 5 evaluation: does adding Purdue VCA video calls help the t1 classifier?

Usage:
    python ml/eval_purdue.py --vnat features/vnat.parquet --purdue features/purdue.parquet \
        --vnat-gw features/vnat_gw --purdue-gw features/purdue_gw --out results/purdue_eval

Reports (all splits by session, never by row; SEED = 42; t1 windows, current feature set):
  1. Repeated session-grouped CV on VNAT + Purdue: port baseline, hand-rule baseline, depth-6 tree,
     random_forest_small, LightGBM. Macro-F1 mean +- std, per-class F1, call precision/recall,
     also split by dataset. Plus the VNAT-only model on the same VNAT validation rows (for the
     "VNAT macro-F1 must not drop" check).
  2. Old setting (trained on VNAT only) tested on all Purdue windows.
  3. Leave one Purdue app out.
  4. False alarms: non-call windows predicted call.
  5. Shortcut check: predict the dataset (VNAT vs Purdue) from the features.
  6. Calibration: ECE, reliability table, coverage/precision at 0.60.
  7. The gateway's own rules (classifier.rules_classify on 2-second steps) vs the ML switch
     (two 1-second halves, averaged, 0.60 unknown) on the same steps of the same flows; ML models
     are trained on other sessions only (same session folds).
  8. Class balance: windows, flows, sessions per class and dataset.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import StratifiedGroupKFold

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gateway_windows as G  # noqa: E402
import train as T  # noqa: E402

MODELS = ["port_baseline", "rule_baseline", "tree_d6", "random_forest_small", "lightgbm",
          "random_forest_small[equal-weight]"]
EQW = "random_forest_small[equal-weight]"
CALL = T.CLASSES.index("call")
TO_CTRL = {"call": "video_call", "streaming": "bulk", "bulk": "bulk", "interactive": "interactive"}
CTRL = ["interactive", "video_call", "bulk"]
WINDOW = "t1"
THRESH = 0.60


def meta_of(d):
    return d[["sport", "dport"]].assign(proto_udp=d["proto_udp"], sig_call_port=d["sig_call_port"])


def load(vnat, purdue):
    v = pd.read_parquet(vnat)
    p = pd.read_parquet(purdue)
    v["dataset"], p["dataset"] = "vnat", "purdue"
    df = pd.concat([v, p], ignore_index=True)
    df = T.prepare(df[df["window"] == WINDOW])
    return df


def fmt(x, d=3):
    return "-" if x is None or (isinstance(x, float) and np.isnan(x)) else f"{x:.{d}f}"


def md(df: pd.DataFrame) -> str:
    cols = list(df.columns)
    out = ["| " + " | ".join(map(str, cols)) + " |", "|" + "---|" * len(cols)]
    for _, r in df.iterrows():
        out.append("| " + " | ".join(fmt(v) if isinstance(v, float) else str(v) for v in r) + " |")
    return "\n".join(out)


# --------------------------------------------------------------------------
def folds_for(d, rep, k=5):
    return list(StratifiedGroupKFold(n_splits=k, shuffle=True, random_state=rep)
                .split(d, d["y"].to_numpy(), d["session_id"].to_numpy()))


def dataset_weights(d):
    """Equal total weight per dataset: each row weighs N / (n_datasets * rows_in_its_dataset).
    Purdue has ~5x more t1 windows than VNAT, so unweighted training is dominated by one lab."""
    n = d["dataset"].map(d["dataset"].value_counts()).to_numpy(float)
    return len(d) / (d["dataset"].nunique() * n)


def fit(name, d, cols):
    if name == EQW:
        m = T.make_models()["random_forest_small"]
        return m.fit(d[cols].fillna(-1.0), d["y"].to_numpy(), sample_weight=dataset_weights(d))
    return T.fit_model(name, T.make_models()[name], d[cols].fillna(-1.0), d["y"].to_numpy(), meta_of(d))


def proba(name, m, d, cols):
    return T.proba_full(m, d[cols].fillna(-1.0), meta_of(d), "" if name == EQW else name)


def summarise(y, pred):
    r = T.metrics(y, pred)
    return {"macro_f1": r["macro_f1"], **{f"{c}_f1": r[f"{c}_f1"] for c in T.CLASSES},
            "call_precision": r["call_precision"], "call_recall": r["call_recall"]}


def repeated_cv(df, cols, repeats, out):
    """OOF predictions for every model and repeat; also the VNAT-only forest on the same folds."""
    y, g = df["y"].to_numpy(), df["session_id"].to_numpy()
    is_v = (df["dataset"] == "vnat").to_numpy()
    oof = {}
    for rep in range(repeats):
        P = {n: np.zeros((len(df), len(T.CLASSES))) for n in MODELS + ["random_forest_small[vnat-only]"]}
        for tr, va in folds_for(df, rep):
            assert not set(g[tr]) & set(g[va])
            dtr, dva = df.iloc[tr], df.iloc[va]
            for n in MODELS:
                P[n][va] = proba(n, fit(n, dtr, cols), dva, cols)
            vtr = dtr[dtr["dataset"] == "vnat"]
            P["random_forest_small[vnat-only]"][va] = proba("random_forest_small", fit("random_forest_small", vtr, cols), dva, cols)
            print(f"  repeat {rep} fold done", flush=True)
        oof[rep] = P
    rows = []
    for n in MODELS + ["random_forest_small[vnat-only]"]:
        for part, mask in (("all", np.ones(len(df), bool)), ("vnat", is_v), ("purdue", ~is_v)):
            s = [summarise(y[mask], oof[r][n][mask].argmax(1)) for r in oof]
            row = {"model": n, "rows": part}
            for k in s[0]:
                vals = np.array([x[k] for x in s])
                row[k] = vals.mean()
                if k == "macro_f1":
                    row["macro_f1_std"] = vals.std()
            rows.append(row)
    res = pd.DataFrame(rows)
    res.to_csv(os.path.join(out, "1_repeated_cv.csv"), index=False)
    return res, oof


def false_alarms(df, oof):
    y = df["y"].to_numpy()
    rows = []
    for n in oof[0]:
        P = oof[0][n].argmax(1)
        for c in ("streaming", "bulk", "interactive"):
            for part in ("vnat", "purdue"):
                m = (y == T.CLASSES.index(c)) & (df["dataset"] == part).to_numpy()
                if m.sum() == 0:
                    continue
                k = int((P[m] == CALL).sum())
                rows.append({"model": n, "true_class": c, "dataset": part, "windows": int(m.sum()),
                             "called_call": k, "rate": k / m.sum(),
                             "sessions_with_any": int(df[m][P[m] == CALL]["session_id"].nunique())})
    return pd.DataFrame(rows)


def calibration(df, oof, out):
    y = df["y"].to_numpy()
    rows, tables = [], {}
    for n in ("tree_d6", "random_forest_small", EQW, "lightgbm", "random_forest_small[vnat-only]"):
        P = oof[0][n]
        conf, pred = P.max(1), P.argmax(1)
        rel, ece = T.reliability(conf, pred == y)
        tables[n] = rel
        lab = conf >= THRESH
        # gateway view: merge to controller classes first, then threshold
        Pc = np.stack([P[:, [i for i, c in enumerate(T.CLASSES) if TO_CTRL[c] == k]].sum(1) for k in CTRL], 1)
        yc = np.array([CTRL.index(TO_CTRL[T.CLASSES[i]]) for i in y])
        lc = Pc.max(1) >= THRESH
        rows.append({"model": n, "ece": ece, "coverage@0.60": lab.mean(),
                     "precision@0.60": (pred[lab] == y[lab]).mean() if lab.any() else np.nan,
                     "call_precision@0.60": (y[lab & (pred == CALL)] == CALL).mean() if (lab & (pred == CALL)).any() else np.nan,
                     "call_coverage@0.60": (lab & (pred == CALL))[y == CALL].mean(),
                     "gateway_coverage@0.60": lc.mean(),
                     "gateway_precision@0.60": (Pc.argmax(1)[lc] == yc[lc]).mean() if lc.any() else np.nan})
    with open(os.path.join(out, "6_reliability.json"), "w") as fh:
        json.dump(tables, fh, indent=1)
    return pd.DataFrame(rows), tables


def old_model_on_purdue(df, cols):
    v, p = df[df["dataset"] == "vnat"], df[df["dataset"] == "purdue"]
    rows = []
    for n in ("rule_baseline", "tree_d6", "random_forest_small", "lightgbm"):
        pred = proba(n, fit(n, v, cols), p, cols).argmax(1)
        y = p["y"].to_numpy()
        call = y == CALL
        sess = p[call].assign(hit=(pred[call] == CALL)).groupby("session_id")["hit"].mean()
        bulk = y == T.CLASSES.index("bulk")
        rows.append({"model": f"{n} (trained on VNAT only)", "purdue_call_windows": int(call.sum()),
                     "call_recall": (pred[call] == CALL).mean(),
                     "call_sessions_majority_detected": (sess >= 0.5).mean(),
                     "bulk_recall": (pred[bulk] == T.CLASSES.index("bulk")).mean() if bulk.any() else np.nan,
                     "purdue_predicted_as": {k: int(v) for k, v in pd.Series(pred[call]).map(dict(enumerate(T.CLASSES))).value_counts().items()}})
    return pd.DataFrame(rows)


def leave_one_app_out(df, cols):
    rows = []
    for app in sorted(df.loc[df["dataset"] == "purdue", "app"].unique()):
        te = (df["dataset"] == "purdue") & (df["app"] == app)
        tr, tt = df[~te], df[te]
        y = tt["y"].to_numpy()
        for n in ("rule_baseline", "tree_d6", "random_forest_small", EQW, "lightgbm"):
            pred = proba(n, fit(n, tr, cols), tt, cols).argmax(1)
            call, bulk = y == CALL, y == T.CLASSES.index("bulk")
            sess = tt[call].assign(hit=(pred[call] == CALL)).groupby("session_id")["hit"].mean()
            pc = pred == CALL
            rows.append({"held_out_app": app, "model": n, "call_windows": int(call.sum()),
                         "call_recall": (pred[call] == CALL).mean(),
                         "call_precision": (y[pc] == CALL).mean() if pc.any() else np.nan,
                         "call_sessions_majority_detected": (sess >= 0.5).mean(),
                         "bulk_windows": int(bulk.sum()),
                         "bulk_called_call": int((pred[bulk] == CALL).sum())})
    return pd.DataFrame(rows)


def shortcut_check(df, cols):
    """Can a forest tell VNAT from Purdue? Session-grouped CV, overall and within one class."""
    rows, imps = [], {}
    for scope, d in (("all windows", df), ("call windows only", df[df["label"] == "call"]),
                     ("bulk windows only", df[df["label"] == "bulk"])):
        d = d.reset_index(drop=True)
        yd = (d["dataset"] == "purdue").astype(int).to_numpy()
        if len(np.unique(yd)) < 2:
            continue
        gs = d["session_id"].to_numpy()
        pr = np.zeros(len(d))
        for tr, va in StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=T.SEED).split(d, yd, gs):
            m = RandomForestClassifier(n_estimators=100, max_depth=12, min_samples_leaf=2, n_jobs=-1,
                                       class_weight="balanced_subsample", random_state=T.SEED)
            m.fit(d.iloc[tr][cols].fillna(-1.0), yd[tr])
            pr[va] = m.predict_proba(d.iloc[va][cols].fillna(-1.0))[:, 1]
        bacc = 0.5 * (((pr >= .5) & (yd == 1)).sum() / max((yd == 1).sum(), 1) + ((pr < .5) & (yd == 0)).sum() / max((yd == 0).sum(), 1))
        m = RandomForestClassifier(n_estimators=100, max_depth=12, min_samples_leaf=2, n_jobs=-1,
                                   class_weight="balanced_subsample", random_state=T.SEED).fit(d[cols].fillna(-1.0), yd)
        imp = pd.Series(m.feature_importances_, index=cols).sort_values(ascending=False).head(8)
        imps[scope] = imp.round(3).to_dict()
        rows.append({"scope": scope, "vnat_windows": int((yd == 0).sum()), "purdue_windows": int((yd == 1).sum()),
                     "auc": roc_auc_score(yd, pr), "balanced_accuracy": bacc,
                     "top_features": ", ".join(f"{k} ({v:.2f})" for k, v in imp.head(5).items())})
    return pd.DataFrame(rows), imps


def class_balance(df_all_windows):
    d = df_all_windows
    t = d.groupby(["dataset", "label"]).agg(t1_windows=("flow_id", "size"), flows=("flow_id", "nunique"),
                                            sessions=("session_id", "nunique")).reset_index()
    t["warning"] = np.where(t["sessions"] < 10, "FEWER THAN 10 SESSIONS", "")
    return t


def gateway_eval(df, cols, gw, oof_folds):
    """Rules vs ML on the same 2-second steps. ML trained per fold on other sessions (repeat 0 folds)."""
    steps, halves = gw
    steps = steps[steps["session_id"].isin(set(df["session_id"]))].copy()
    sess_fold = {}
    for k, (tr, va) in enumerate(oof_folds):
        for s in df.iloc[va]["session_id"].unique():
            sess_fold[s] = k
    steps["fold"] = steps["session_id"].map(sess_fold)
    halves = halves.merge(steps[["flow_id", "step", "fold"]], on=["flow_id", "step"], how="inner")
    scored = []
    for k, (tr, va) in enumerate(oof_folds):
        st_k, h_k = steps[steps["fold"] == k], halves[halves["fold"] == k]
        res = {}
        for n, fitname, sub in (("random_forest_small", "random_forest_small", df.iloc[tr]),
                                (EQW, EQW, df.iloc[tr]),
                                ("random_forest_small[vnat-only]", "random_forest_small",
                                 df.iloc[tr][df.iloc[tr]["dataset"] == "vnat"])):
            m = fit(fitname, sub, cols)
            res[n] = G.score_steps(st_k, h_k, G.sklearn_proba(m, T.CLASSES, cols))
        out = res["random_forest_small"].rename(columns={"ml_label": "ml_combined", "ml_conf": "ml_combined_conf"})
        out["ml_vnat_only"] = res["random_forest_small[vnat-only]"]["ml_label"].to_numpy()
        out["ml_equal_weight"] = res[EQW]["ml_label"].to_numpy()
        scored.append(out)
    s = pd.concat(scored, ignore_index=True)
    s["truth"] = s["label"].map(TO_CTRL)
    rows = []
    for who, col in (("gateway rules (rules_classify)", "rules_label"),
                     ("ML trained on VNAT only (current setting)", "ml_vnat_only"),
                     ("ML trained on VNAT + Purdue", "ml_combined"),
                     ("ML trained on VNAT + Purdue, equal weight per dataset", "ml_equal_weight")):
        for part in ("vnat", "purdue", "all"):
            d = s if part == "all" else s[s["dataset"] == part]
            pred, tru = d[col].to_numpy(), d["truth"].to_numpy()
            answered = np.isin(pred, CTRL)
            r = {"classifier": who, "steps_of": part, "steps": len(d), "answered": answered.mean()}
            f1s = []
            for c in CTRL:
                tp = ((pred == c) & (tru == c)).sum()
                p_ = tp / max((pred == c).sum(), 1)
                r_ = tp / max((tru == c).sum(), 1)
                f = 0 if tp == 0 else 2 * p_ * r_ / (p_ + r_)
                if (tru == c).sum():
                    f1s.append(f)
                r[f"{c}_recall"] = r_ if (tru == c).sum() else np.nan
                r[f"{c}_precision"] = p_ if (pred == c).sum() else np.nan
            r["macro_f1(unknown=wrong)"] = float(np.mean(f1s))
            r["non_call_steps_called_video_call"] = int(((pred == "video_call") & (tru != "video_call")).sum())
            rows.append(r)
    return pd.DataFrame(rows), s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--vnat", required=True)
    ap.add_argument("--purdue", required=True)
    ap.add_argument("--vnat-gw", help="prefix of prepare_vnat.py --gateway-out files")
    ap.add_argument("--purdue-gw", help="prefix of prepare_purdue.py --gateway-out files")
    ap.add_argument("--out", default="results/purdue_eval")
    ap.add_argument("--repeats", type=int, default=3)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    t0 = time.time()
    df = load(a.vnat, a.purdue)
    cols = T.feature_columns(df, strong=False)
    print(f"t1 windows: {len(df)}, features: {len(cols)}")
    report = [f"# Purdue VCA evaluation (t1 windows, {len(cols)} features, SEED {T.SEED})\n"]

    bal = class_balance(df)
    report += ["## 8. Class balance", md(bal), ""]
    print(md(bal), flush=True)

    print("\n[1] repeated CV ...", flush=True)
    cv, oof = repeated_cv(df, cols, a.repeats, a.out)
    report += [f"## 1. Repeated session-grouped CV ({a.repeats} repeats x 5 folds)", md(cv), ""]
    print(md(cv), flush=True)

    fa = false_alarms(df, oof)
    report += ["## 4. False alarms (repeat 0 OOF): non-call windows predicted call", md(fa), ""]
    print(md(fa), flush=True)

    cal, rel = calibration(df, oof, a.out)
    report += ["## 6. Calibration (repeat 0 OOF, raw probabilities)", md(cal), ""]
    for n, tab in rel.items():
        report += [f"Reliability, {n}:", md(pd.DataFrame(tab)), ""]
    print(md(cal), flush=True)

    print("\n[2] old setting on Purdue ...", flush=True)
    old = old_model_on_purdue(df, cols)
    report += ["## 2. Trained on VNAT only, tested on all Purdue windows", md(old), ""]
    print(md(old), flush=True)

    print("\n[3] leave one app out ...", flush=True)
    lo = leave_one_app_out(df, cols)
    report += ["## 3. Leave one Purdue app out (train on VNAT + the other apps)", md(lo), ""]
    print(md(lo), flush=True)

    print("\n[5] shortcut check ...", flush=True)
    sc, imps = shortcut_check(df, cols)
    report += ["## 5. Shortcut check: predict the dataset from the features", md(sc), ""]
    print(md(sc), flush=True)

    if a.vnat_gw and a.purdue_gw:
        print("\n[7] gateway rules vs ML ...", flush=True)
        gw = tuple(pd.concat([pd.read_parquet(f"{p}_{k}.parquet") for p in (a.vnat_gw, a.purdue_gw)], ignore_index=True)
                   for k in ("steps", "halves"))
        ge, scored = gateway_eval(df, cols, gw, folds_for(df, 0))
        scored.to_parquet(os.path.join(a.out, "7_gateway_steps_scored.parquet"), index=False)
        report += ["## 7. Gateway view: rules_classify vs the ML switch on the same 2-second steps", md(ge), ""]
        print(md(ge), flush=True)

    with open(os.path.join(a.out, "report.md"), "w") as fh:
        fh.write("\n".join(report))
    print(f"\nreport -> {a.out}/report.md ({(time.time() - t0) / 60:.1f} min)")


if __name__ == "__main__":
    main()
