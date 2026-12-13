"""Ship check for a candidate forest, judged by the gateway's own decision logic (docs/ML_SHIP_RULE.md).

Usage:
    python ml/replay_gateway.py --vnat features/vnat.parquet --purdue features/purdue.parquet \
        --h5 VNAT_Dataframe_release_1.h5 --zip pam2026.zip --out results/ship_check [--features all|no_proto_strict]

What it does
  1. Trains forests (the shipped recipe) per session fold / per held-out app, exports each to the gateway's
     JSON format and loads it with veriqos/ml_classifier.Forest, exactly as the gateway would.
       current   = VNAT only;  candidate = VNAT + Purdue, equal total weight per dataset.
  2. Replays every kept flow alone through a fresh veriqos/flowwatch.FlowWatch in "ml" mode, in 2-second
     steps from its first packet (classifier.flow_windows_rows -> FlowWatch.update; when the ML has no answer
     the rules answer, as live; a gap > 10 s forgets the flow, as live). A flow is "protected" after a step
     if it is in FlowWatch.protect_candidates(). The rules (FlowWatch in "rules" mode) are replayed as a reference.
  3. Reports A-D of the ship rule (E needs the final exported model: see ml/export_model.py and make test).
Neither model ever sees the sessions it is tested on.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "veriqos"))     # flowwatch imports `classifier` / `ml_classifier` top-level
import classifier as C          # noqa: E402
import eval_purdue as E         # noqa: E402
import export_model as X        # noqa: E402
import features as F            # noqa: E402
import flowwatch as FW          # noqa: E402
import ml_classifier as ML      # noqa: E402
import train as T               # noqa: E402

HOME, REMOTE = "10.0.1.2", "198.51.100.7"
LAN = [__import__("ipaddress").ip_network("10.0.1.0/24")]


# --------------------------------------------------------------------------
# Models
# --------------------------------------------------------------------------
def train_forest(d, cols, equal_weight):
    rf = RandomForestClassifier(**X.PARAMS)
    w = E.dataset_weights(d) if equal_weight else None
    return rf.fit(d[cols].fillna(-1.0), d["y"].to_numpy(), sample_weight=w)


def write_forest(rf, cols, path, what):
    model = {"format": "veriqos-forest-1", "features": list(cols), "classes": list(T.CLASSES),
             "meta": {"what": what}, "trees": [X.tree_json(e) for e in rf.estimators_]}
    with gzip.open(path, "wt", compresslevel=6) as fh:
        json.dump(model, fh, separators=(",", ":"))
    return path


# --------------------------------------------------------------------------
# Replay (runs in worker processes)
# --------------------------------------------------------------------------
_WATCH = {}


def _watch(model_path):
    """One FlowWatch per model per worker; its flow table is cleared before each flow."""
    if model_path not in _WATCH:
        d = tempfile.mkdtemp(prefix="vq-replay-")
        mode = "rules" if model_path == "rules" else "ml"
        w = FW.FlowWatch("replay0", LAN, d, side="lan", classifier=mode,
                         ml_model=None if model_path == "rules" else model_path)
        if mode == "ml" and w.mode != "ml":
            raise RuntimeError(f"model did not load: {w.ml_error}")
        _WATCH[model_path] = w
    return _WATCH[model_path]


def replay_flow(ts, size, dirn, proto, model_path):
    """-> (non-empty steps, steps protected, ever protected)."""
    w = _watch(model_path)
    w.flows = {}
    ts = np.asarray(ts, dtype=float)
    o = np.argsort(ts, kind="stable")
    ts, size, dirn = ts[o] - ts[o][0], np.asarray(size)[o], np.asarray(dirn)[o]
    pname = "udp" if int(proto) == 17 else "tcp"
    step = (ts // C.WINDOW_S).astype(np.int64)
    bounds = np.flatnonzero(np.diff(step)) + 1
    starts = np.concatenate([[0], bounds])
    ends = np.concatenate([bounds, [len(ts)]])
    n, prot, last_end = 0, 0, None
    for a, b in zip(starts, ends):
        t0 = float(step[a]) * C.WINDOW_S
        if last_end is not None and t0 - last_end > FW.FORGET_S:
            w.update([], t0)                                   # the gap forgets the flow, as live
        rows = [{"t": float(t), "dir": "up" if dd > 0 else "down", "proto": pname,
                 "src": HOME if dd > 0 else REMOTE, "sport": 40000 if dd > 0 else 443,
                 "dst": REMOTE if dd > 0 else HOME, "dport": 443 if dd > 0 else 40000, "length": int(z)}
                for t, dd, z in zip(ts[a:b], dirn[a:b], size[a:b])]
        wins = C.flow_windows_rows(rows, t0=t0, lan=LAN)
        pk = ML.flow_packets(rows, LAN, C.is_home)
        w.update(wins, t0 + C.WINDOW_S, pkts=pk, t0=t0)
        last_end = t0 + C.WINDOW_S
        n += 1
        prot += bool(w.protect_candidates(FW.RT_MIN_CONF, 10 ** 6))
    return n, prot


def _replay_job(job):
    meta, flow, models = job
    out = []
    for tag, path in models:
        n, p = replay_flow(flow["ts"], flow["size"], flow["dirn"], flow["proto"], path)
        out.append(dict(meta, model=tag, steps=n, protected_steps=p))
    return out


def run_jobs(jobs, workers):
    res = []
    with ProcessPoolExecutor(workers) as ex:
        for i, r in enumerate(ex.map(_replay_job, jobs, chunksize=8)):
            res.extend(r)
            if i % 500 == 0:
                print(f"    {i}/{len(jobs)} flows", flush=True)
    return res


# --------------------------------------------------------------------------
# Flow sources (same flows the converters keep)
# --------------------------------------------------------------------------
def vnat_flows(h5):
    import prepare_vnat as P
    df = pd.read_hdf(h5)
    for i, r in enumerate(df.itertuples(index=False)):
        m = P.FNAME.match(r.file_names)
        if not m:
            continue
        vpn, app = m.group(1) is None, m.group(2)
        src, sp, dst, dp, proto = r.connection
        if app not in P.APP2CLASS or not P.keep(app, vpn, int(proto), int(sp), int(dp)):
            continue
        if len(r.sizes) < F.MIN_PKTS:
            continue
        d = np.asarray(r.directions)
        yield ({"dataset": "vnat", "session_id": f"vnat:{r.file_names}", "flow_id": f"vnat:{i}",
                "label": P.APP2CLASS[app], "app": app, "vpn": int(vpn)},
               {"ts": np.asarray(r.timestamps, float), "size": np.asarray(r.sizes), "dirn": np.where(d == d[0], 1, -1),
                "proto": int(proto)})


_PURDUE_MODELS = {}


def _init_purdue(models, limit):
    _PURDUE_MODELS.update(models)
    _PURDUE_MODELS["_limit"] = limit


def _purdue_hook(meta, flow):
    """Runs inside the converter's worker: replay the kept call flow right away (keeps memory small)."""
    if meta["label"] != "call":
        return []
    m = {k: meta[k] for k in ("dataset", "session_id", "flow_id", "label", "app", "vpn")}
    return _replay_job((m, flow, _PURDUE_MODELS[meta["app"]]))


def purdue_replay(zpath, models_by_app, workers, limit=None):
    import prepare_purdue as P
    src = P.Source(zpath)
    sessions, _ = P.find_sessions(src.names())
    if limit:                                    # smoke test: first `limit` sessions of each app
        seen, keep = Counter(), []
        for s in sessions:
            if seen[s[0]] < limit:
                keep.append(s)
                seen[s[0]] += 1
        sessions = keep
    out = []
    with ProcessPoolExecutor(workers, initializer=_init_purdue, initargs=(models_by_app, limit)) as ex:
        for i, res in enumerate(ex.map(P.process_session, [(zpath, s, False, _purdue_hook) for s in sessions],
                                       chunksize=2)):
            for r in res[4]:
                out.extend(r)
            if i % 250 == 0:
                print(f"    {i}/{len(sessions)} sessions", flush=True)
    return out


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--vnat", required=True)
    ap.add_argument("--purdue", required=True)
    ap.add_argument("--h5", required=True)
    ap.add_argument("--zip", required=True)
    ap.add_argument("--out", default="results/ship_check")
    ap.add_argument("--features", default="all", choices=["all", "no_proto_strict"])
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit-purdue", type=int, help="smoke test: only the first N Purdue sessions of each app")
    a = ap.parse_args()
    out = os.path.join(a.out, a.features)
    mdir = os.path.join(out, "models")
    os.makedirs(mdir, exist_ok=True)
    t_start = time.time()

    df = E.load(a.vnat, a.purdue)
    cols = T.feature_columns(df, strong=False, drop=a.features)
    print(f"features: {a.features} ({len(cols)})")
    folds = E.folds_for(df, 0)
    sess_fold = {s: k for k, (_, va) in enumerate(folds) for s in df.iloc[va]["session_id"].unique()}

    # ---- D: repeated grouped CV, VNAT rows (same method as eval_purdue.py)
    print("[D] repeated CV ...", flush=True)
    is_v = (df["dataset"] == "vnat").to_numpy()
    y = df["y"].to_numpy()
    dres = {"current": [], "candidate": []}
    for rep in range(3):
        P = {k: np.zeros(len(df), int) for k in dres}
        for tr, va in E.folds_for(df, rep):
            dtr = df.iloc[tr]
            vtr = dtr[dtr["dataset"] == "vnat"]
            P["current"][va] = train_forest(vtr, cols, False).predict(df.iloc[va][cols].fillna(-1.0))
            P["candidate"][va] = train_forest(dtr, cols, True).predict(df.iloc[va][cols].fillna(-1.0))
        for k in dres:
            dres[k].append(T.metrics(y[is_v], P[k][is_v])["macro_f1"])

    # ---- models for A/B (per fold) and C (per held-out app)
    print("[models] training and exporting ...", flush=True)
    paths = {}
    for k, (tr, _) in enumerate(folds):
        dtr = df.iloc[tr]
        paths[("cur", k)] = write_forest(train_forest(dtr[dtr["dataset"] == "vnat"], cols, False), cols,
                                         os.path.join(mdir, f"current_fold{k}.json.gz"), "VNAT only")
        paths[("cand", k)] = write_forest(train_forest(dtr, cols, True), cols,
                                          os.path.join(mdir, f"candidate_fold{k}.json.gz"), "VNAT+Purdue equal weight")
    apps = sorted(df.loc[df["dataset"] == "purdue", "app"].unique())
    for app in apps:
        tr = df[~((df["dataset"] == "purdue") & (df["app"] == app))]
        paths[("cand_loao", app)] = write_forest(train_forest(tr, cols, True), cols,
                                                 os.path.join(mdir, f"candidate_without_{app}.json.gz"),
                                                 f"VNAT+Purdue without {app}")
    paths[("cur", "all")] = write_forest(train_forest(df[df["dataset"] == "vnat"], cols, False), cols,
                                         os.path.join(mdir, "current_all_vnat.json.gz"), "VNAT only, all")

    # ---- replay VNAT flows (A, B)
    print("[A/B] replaying VNAT flows ...", flush=True)
    jobs = []
    shipped = os.path.join(ROOT, "veriqos", "models", "rf_t1.json.gz")
    for meta, flow in vnat_flows(a.h5):
        k = sess_fold.get(meta["session_id"])
        if k is None:
            continue                                   # flow's session has no t1 window: not in any fold
        models = [("current", paths[("cur", k)]), ("candidate", paths[("cand", k)]), ("rules", "rules")]
        if a.features == "all" and os.path.exists(shipped):     # the VNAT+Purdue file is no longer in the repo
            models.append(("shipped_file(seen all VNAT)", shipped))
        flow = {"ts": flow["ts"], "size": flow["size"].astype(np.int32), "dirn": flow["dirn"].astype(np.int8),
                "proto": flow["proto"]}
        jobs.append((dict(meta, fold=k), flow, models))
    vres = pd.DataFrame(run_jobs(jobs, a.workers))
    vres.to_parquet(os.path.join(out, "replay_vnat.parquet"), index=False)

    # ---- replay Purdue call flows (C), leave one app out
    print("[C] replaying Purdue call flows ...", flush=True)
    by_app = {app: [("candidate(app held out)", paths[("cand_loao", app)]),
                    ("current", paths[("cur", "all")]), ("rules", "rules")] for app in apps}
    pres = pd.DataFrame(purdue_replay(a.zip, by_app, a.workers, a.limit_purdue))
    pres.to_parquet(os.path.join(out, "replay_purdue.parquet"), index=False)

    report(vres, pres, dres, a.features, out, time.time() - t_start)


def report(vres, pres, dres, fs, out, secs):
    lines = [f"# Ship check, feature set `{fs}`\n"]
    vres = vres.assign(ever=vres["protected_steps"] > 0)
    rows = []
    for m, g in vres.groupby("model", sort=False):
        sb = g[g["label"].isin(["streaming", "bulk"])]
        ci = g[g["label"].isin(["call", "interactive"])]
        rows.append({"model": m, "VNAT streaming+bulk flows": len(sb), "A: protected": int(sb["ever"].sum()),
                     "A: share": sb["ever"].mean(), "VNAT call+interactive flows": len(ci),
                     "B: protected": int(ci["ever"].sum()), "B: share": ci["ever"].mean(),
                     "call flows protected": int(g[g["label"] == "call"]["ever"].sum()),
                     "streaming protected": int(g[g["label"] == "streaming"]["ever"].sum()),
                     "bulk protected": int(g[g["label"] == "bulk"]["ever"].sum()),
                     "interactive protected": int(g[g["label"] == "interactive"]["ever"].sum())})
    ab = pd.DataFrame(rows)
    lines += ["## A and B: VNAT flows replayed through FlowWatch (session folds)", E.md(ab), ""]
    pres = pres.assign(frac=pres["protected_steps"] / pres["steps"].clip(lower=1))
    pres["most"] = pres["frac"] >= 0.5
    crow = []
    for m, g in pres.groupby("model", sort=False):
        r = {"model": m, "Purdue call flows": len(g), "C: protected most of the call": g["most"].mean(),
             "ever protected": (g["protected_steps"] > 0).mean()}
        for app, ga in g.groupby("app"):
            r[f"{app}"] = ga["most"].mean()
        crow.append(r)
    cdf = pd.DataFrame(crow)
    lines += ["## C: Purdue call flows, leave one app out (candidate never saw the app)", E.md(cdf), ""]
    d = pd.DataFrame([{"model": k, "VNAT macro-F1 (3x5 CV)": float(np.mean(v)), "std": float(np.std(v))}
                      for k, v in dres.items()])
    lines += ["## D: VNAT macro-F1 per t1 window", E.md(d), ""]
    cur, cand = ab.set_index("model").loc["current"], ab.set_index("model").loc["candidate"]
    c_cand = cdf.set_index("model").loc["candidate(app held out)", "C: protected most of the call"]
    dcur, dcand = float(np.mean(dres["current"])), float(np.mean(dres["candidate"]))
    verdict = {
        "A": (cand["A: protected"] <= cur["A: protected"], f"{cand['A: protected']} vs {cur['A: protected']}"),
        "B": (cand["B: protected"] >= cur["B: protected"] - 1, f"{cand['B: protected']} vs {cur['B: protected']}"),
        "C": (c_cand >= 0.95, f"{c_cand:.3f}"),
        "D": (dcand >= dcur - 0.02, f"{dcand:.3f} vs {dcur:.3f} (drop {dcur - dcand:+.3f})"),
    }
    lines += ["## Verdict (E is checked on the exported model)"]
    lines += [f"- **{k}: {'PASS' if ok else 'FAIL'}** ({txt})" for k, (ok, txt) in verdict.items()]
    lines += ["", f"_run time {secs / 60:.1f} min_"]
    text = "\n".join(lines)
    with open(os.path.join(out, "report.md"), "w") as fh:
        fh.write(text)
    print(text)


if __name__ == "__main__":
    main()
