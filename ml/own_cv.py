"""Choose the own-data model by cross-validation grouped by session, judged by the gateway's decisions.

Usage (training laptop, after ml/own_steps.py):
    python ml/own_cv.py --steps features/own_steps --out results/own_cv            # development: CV only
    python ml/own_cv.py --steps features/own_steps --out results/own_cv --final     # ONCE: score the lockbox

What it does
  * Every candidate is trained on the training sessions of each fold and decides on the held-out sessions'
    flows step by step with a copy of FlowWatch's decision logic (simulate() below, checked against
    replay_gateway.replay_flow by tests/test_own_cv.py): 2 steps in a row of call/game with confidence >= 0.60
    put a flow in the priority lane until 5 confident bulk steps in a row; a step without an ML answer uses the
    rules; a gap > 10 s forgets the flow.
  * Folds: stratified by label, grouped by session (all flows of one activity stay together), repeated with
    several seeds; plus leave-one-device-out as a robustness check.
  * Scores per candidate, the same three numbers as eval_own.py:
        A  streaming, bulk and web flows ever put in the priority lane   (lower is better)
        B  game sessions whose main flow was ever protected
        C  call sessions whose main flow was protected in >= 50% of its steps
    plus the median seconds until a call is protected.
  * --final trains the chosen candidate on ALL training sessions, exports it to the gateway's JSON format,
    and scores the lockbox once (rules and any --reference model files alongside). Nothing is chosen after this.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys

import numpy as np
import pandas as pd
from sklearn.ensemble import ExtraTreesClassifier, RandomForestClassifier
from sklearn.model_selection import StratifiedGroupKFold

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "veriqos"))     # flowwatch imports `classifier` top-level
import flowwatch as FW          # noqa: E402  (constants only)
import ml_classifier as MC      # noqa: E402

CLASSES = ["call", "streaming", "bulk", "interactive"]     # = train.CLASSES, the gateway file's class order
TO_CTRL = MC.TO_CONTROLLER
RT = ("interactive", "video_call")
NEG = ("streaming", "bulk", "web")
FEATS = None          # set from the halves table: every gateway feature column


# --------------------------------------------------------------------------------------------- decision logic
def ml_answers(steps, halves, P, classes, unknown_below=MC.UNKNOWN_BELOW):
    """Per step: the gateway's ML answer (label, conf) from per-half probabilities P (rows of `halves`),
    averaged over the step's halves, merged to controller labels. Steps without halves get NaN."""
    h = halves[["flow_id", "step"]].copy()
    for k, c in enumerate(classes):
        h[c] = P[:, k]
    avg = h.groupby(["flow_id", "step"], sort=False)[classes].mean()
    merged = pd.DataFrame({c: sum((avg[m] for m in classes if TO_CTRL[m] == c), pd.Series(0.0, index=avg.index))
                           for c in MC.CTRL_CLASSES})
    lab = merged.idxmax(axis=1)
    conf = merged.max(axis=1)
    lab = lab.where(conf >= unknown_below, "unknown")
    res = pd.DataFrame({"ml_label": lab, "ml_conf": conf, "p_stream": avg.get("streaming", 0.0)}).reset_index()
    return steps.merge(res, on=["flow_id", "step"], how="left")


def simulate(st, use_ml=True, rt_conf=FW.RT_MIN_CONF, streak=FW.STREAK_NEEDED, ml_rt_conf=None,
             unstick=FW.UNSTICK_BULK_WINDOWS):
    """st: one flow's steps in order (step, rules_label, rules_conf, ml_label, ml_conf).
    Returns a bool array: protected after each step (FlowWatch.protect_candidates is non-empty).
    ml_rt_conf: a stricter confidence needed for an ML call/game vote (the confidence gate); None = rt_conf."""
    prot = np.zeros(len(st), bool)
    state, last_end, last_upd = None, None, None
    rows = zip(st["step"].to_numpy(), st["rules_label"].to_numpy(), st["rules_conf"].to_numpy(),
               st["ml_label"].to_numpy() if use_ml else [None] * len(st),
               st["ml_conf"].to_numpy() if use_ml else [None] * len(st))
    for i, (s, rl, rc, ml, mc) in enumerate(rows):
        t0 = s * 2.0
        t_end = t0 + 2.0
        if state is not None and last_end is not None and t0 - last_end > FW.FORGET_S and t0 - last_upd > FW.FORGET_S:
            state = None
        if isinstance(rl, str):                             # the flow has a 2 s window (>= 10 packets)
            by_ml = use_ml and isinstance(ml, str)
            label, conf = (ml, float(mc)) if by_ml else (rl, float(rc))
            need = (ml_rt_conf if (by_ml and ml_rt_conf is not None) else rt_conf)
            rt = label in RT and conf >= need
            old = state
            rt_hits = ((old["rt"] + 1) if old else 1) if rt else 0
            bulk_run = ((old["bulk"] + 1) if old else 1) if (label == "bulk" and conf >= 0.75) else 0
            sticky = old["sticky"] if old else None
            if sticky is None and rt_hits >= streak:
                sticky = label
            elif sticky and bulk_run >= unstick:
                sticky = None
            state = {"rt": rt_hits, "bulk": bulk_run, "sticky": sticky}
            last_upd = t_end
        if state is not None and t_end - last_upd > FW.FORGET_S:
            state = None
        last_end = t_end
        prot[i] = bool(state and state["sticky"])
    return prot


def decide(steps_ans, flows, **kw):
    """-> per flow: steps, protected_steps, first protected second."""
    out = []
    for fid, st in steps_ans.groupby("flow_id", sort=False):
        st = st.sort_values("step")
        p = simulate(st, **kw)
        first = float(st["step"].to_numpy()[p.argmax()] * 2 + 2) if p.any() else np.nan
        out.append({"flow_id": fid, "steps": len(p), "protected_steps": int(p.sum()), "first_s": first})
    return flows.merge(pd.DataFrame(out), on="flow_id", how="left")


def score(res):
    res = res.assign(ever=res["protected_steps"] > 0, most=res["protected_steps"] >= 0.5 * res["steps"].clip(lower=1))
    neg = res[res["label"].isin(NEG)]
    main = res.sort_values("bytes", ascending=False).drop_duplicates("session_id")
    games, calls = main[main["label"] == "interactive"], main[main["label"] == "call"]
    return {"A": int(neg["ever"].sum()), "A_n": len(neg),
            "A_sessions": int(neg.groupby("session_id")["ever"].any().sum()), "A_sessions_n": neg["session_id"].nunique(),
            "B": int(games["ever"].sum()), "B_n": len(games), "C": int(calls["most"].sum()), "C_n": len(calls),
            "call_s_to_protect": float(calls["first_s"].median()),
            "neg_protected_share": float(neg["protected_steps"].sum() / max(neg["steps"].sum(), 1))}


# --------------------------------------------------------------------------------------------- models
def session_weights(fl_of_row, flows):
    """Each session weighs the same in total, whatever its length; each class weighs the same in total."""
    s = flows.set_index("flow_id")["session_id"]
    lab = flows.set_index("flow_id")["label"]
    sid = fl_of_row.map(s)
    w = 1.0 / sid.map(sid.value_counts()).to_numpy(float)
    y = fl_of_row.map(lab)
    tot = pd.Series(w).groupby(y.to_numpy()).sum()
    return w / y.map(tot).to_numpy(float)


def make(kind, seed=42):
    if kind == "rf":            # the shipped recipe (export_model.PARAMS)
        return RandomForestClassifier(n_estimators=100, max_depth=12, min_samples_leaf=2,
                                      class_weight="balanced_subsample", random_state=seed, n_jobs=-1)
    if kind == "rf_smooth":     # bigger leaves: fewer over-confident votes on rare seconds
        return RandomForestClassifier(n_estimators=100, max_depth=10, min_samples_leaf=20, max_features=0.3,
                                      random_state=seed, n_jobs=-1)
    if kind == "et_smooth":
        return ExtraTreesClassifier(n_estimators=100, max_depth=12, min_samples_leaf=20, max_features=0.5,
                                    random_state=seed, n_jobs=-1)
    raise ValueError(kind)


def fit(kind, halves, flows, feats, seed=42, weighting="session"):
    lab = halves["flow_id"].map(flows.set_index("flow_id")["label"])
    keep = lab.isin(CLASSES).to_numpy()
    h, y = halves[keep], lab[keep].map({c: i for i, c in enumerate(CLASSES)}).to_numpy()
    w = session_weights(h["flow_id"], flows) if weighting == "session" else None
    m = make(kind, seed)
    m.fit(h[feats].fillna(-1.0).to_numpy(np.float32), y, sample_weight=w)
    return m


def proba(m, halves, feats):
    P = np.zeros((len(halves), len(CLASSES)))
    if len(halves):
        P[:, np.asarray(m.classes_, int)] = m.predict_proba(halves[feats].fillna(-1.0).to_numpy(np.float32))
    return P


def write_forest(m, feats, path, what):
    import export_model as X
    model = {"format": "veriqos-forest-1", "features": list(feats), "classes": list(CLASSES),
             "meta": {"what": what}, "trees": [X.tree_json(e) for e in m.estimators_]}
    with gzip.open(path, "wt", compresslevel=6) as fh:
        json.dump(model, fh, separators=(",", ":"))
    return path


# --------------------------------------------------------------------------------------------- CV
def load(prefix, tag=""):
    return tuple(pd.read_parquet(f"{prefix}{tag}_{k}.parquet") for k in ("flows", "steps", "halves"))


def folds(flows, seed, k=4):
    s = flows.drop_duplicates("session_id")
    g = StratifiedGroupKFold(n_splits=k, shuffle=True, random_state=seed)
    for _, te in g.split(s, s["label"], s["session_id"]):
        yield set(s.iloc[te]["session_id"])


def device_folds(flows):
    for d in sorted(flows["device"].unique()):
        yield set(flows.loc[flows["device"] == d, "session_id"])


def cv_answers(kind, flows, steps, halves, feats, test_sets, seed=42, weighting="session"):
    """Out-of-fold ML answers for every step of every flow (each flow scored by a model that never saw its session)."""
    parts = []
    sess = halves["flow_id"].map(flows.set_index("flow_id")["session_id"])
    ssess = steps["flow_id"].map(flows.set_index("flow_id")["session_id"])
    for te in test_sets:
        tr_h = halves[~sess.isin(te).to_numpy()]
        m = fit(kind, tr_h, flows, feats, seed, weighting)
        te_h = halves[sess.isin(te).to_numpy()]
        parts.append(ml_answers(steps[ssess.isin(te).to_numpy()], te_h, proba(m, te_h, feats), CLASSES))
    return pd.concat(parts, ignore_index=True)


CANDIDATES = [  # (name, model kind, ML confidence gate); the first one is the chosen candidate
    ("et_smooth + gate 0.90", "et_smooth", 0.90),
    ("et_smooth, no gate", "et_smooth", None),
    ("rf (shipped settings) + gate 0.90", "rf", 0.90),
    ("rf (shipped settings), no gate", "rf", None),
]
COLS = {"A": "A: streaming/bulk/web flows ever protected", "B": "B: games protected",
        "C": "C: calls protected most of the call", "call_s_to_protect": "median s until a call is protected"}


def md(df):
    """Markdown table without the optional 'tabulate' package."""
    head = "| model | " + " | ".join(map(str, df.columns)) + " |"
    rows = ["| " + str(i) + " | " + " | ".join(str(v) for v in r) + " |" for i, r in zip(df.index, df.to_numpy())]
    return "\n".join([head, "|" + "---|" * (len(df.columns) + 1)] + rows)


def fmt(d, n):
    return {COLS[k]: (f"{d[k]:.2f} of {n[k + '_n']}" if k in "ABC" else f"{d[k]:.0f}") for k in COLS}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--steps", required=True, help="prefix written by own_steps.py")
    ap.add_argument("--out", default="results/own_cv")
    ap.add_argument("--seeds", type=int, default=8)
    ap.add_argument("--final", action="store_true", help="train the chosen candidate on all training sessions "
                                                         "and score the lockbox ONCE (needs --rec)")
    ap.add_argument("--rec", nargs="*", default=[], help="--final: recording folders (only their lockbox part is used)")
    ap.add_argument("--lockbox-device", nargs="*", default=[])
    ap.add_argument("--lockbox-list", help="--final: CSV with a 'recording' column; those recordings are the lockbox")
    ap.add_argument("--reference", nargs="*", default=[], help="--final: tag=model file to replay alongside, e.g. shipped=veriqos/models/own_gw2.json.gz")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    flows, steps, halves = load(a.steps)
    feats = [c for c in halves.columns if c not in ("flow_id", "step", "half")]
    print(f"training sessions {flows['session_id'].nunique()}, flows {len(flows)}, 1 s halves {len(halves)}")
    if a.final:
        return final(a, flows, halves, feats)
    sets = [list(folds(flows, s)) for s in range(a.seeds)]
    rules = score(decide(steps.assign(ml_label=None, ml_conf=None), flows, use_ml=False))
    table = {"rules (deterministic baseline)": fmt(rules, rules)}
    cache = {}
    for name, kind, gate in CANDIDATES:
        res = []
        for s, ts in enumerate(sets):
            if (kind, s) not in cache:
                cache[(kind, s)] = cv_answers(kind, flows, steps, halves, feats, ts, seed=s)
            res.append(score(decide(cache[(kind, s)], flows, ml_rt_conf=gate)))
        d = pd.DataFrame(res)
        table[name] = fmt(d.mean(numeric_only=True), res[0])
        table[name]["A in the worst seed"] = int(d["A"].max())
        print(name, table[name], flush=True)
    text = (f"# Own data: cross-validation grouped by session ({a.seeds} x 4 folds, means)\n\n"
            f"{flows['session_id'].nunique()} training sessions; the lockbox is not read.\n\n"
            + md(pd.DataFrame(table).T) + "\n")
    with open(os.path.join(a.out, "cv.md"), "w") as fh:
        fh.write(text)
    print(text)


def final(a, flows, halves, feats):
    import eval_own as EO
    name, kind, gate = CANDIDATES[0]
    m = fit(kind, halves, flows, feats)
    os.makedirs(os.path.join(a.out, "models"), exist_ok=True)
    path = write_forest(m, feats, os.path.join(a.out, "models", "candidate.json.gz"),
                        f"own data only, every gateway 1 s half, {kind}, session-weighted; gate {gate}")
    with gzip.open(path, "rt") as fh:
        doc = json.load(fh)
    doc["meta"].update(rt_min_conf=gate, trained_on=f"own recordings: {flows['session_id'].nunique()} training "
                                                     f"sessions (lockbox held out)", candidate=name)
    with gzip.open(path, "wt", compresslevel=6) as fh:
        json.dump(doc, fh, separators=(",", ":"))
    if a.lockbox_list:                       # lockbox chosen by a list (lockbox_selection.csv) instead of --lockbox
        import prepare_own as P
        held = set(pd.read_csv(os.path.expanduser(a.lockbox_list))["recording"])
        lock = [(m_, f_) for r in a.rec for m_, f_, kept in P.label_flows(os.path.expanduser(r), set(a.lockbox_device))[0]
                if kept and (m_["recording"] in held or m_["split"] == "lockbox")]
    else:
        lock = EO.lockbox_flows(a.rec, a.lockbox_device)
    if {m_["session_id"] for m_, _ in lock} & set(flows["session_id"]):
        sys.exit("lockbox sessions are also in the training data: stop and fix the split")
    models = [("rules", "rules"), ("candidate", path)] + [tuple(r.split("=", 1)) for r in a.reference]
    print(f"lockbox: {len(lock)} flows in {len({m_['session_id'] for m_, _ in lock})} sessions; replaying "
          f"through FlowWatch: {', '.join(t for t, _ in models)}")
    res = EO.replay(lock, models)
    res.to_parquet(os.path.join(a.out, "replay_lockbox.parquet"), index=False)
    print(EO.report(EO.score(res), res, a.out))


if __name__ == "__main__":
    main()
