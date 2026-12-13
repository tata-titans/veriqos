"""Ship check on OUR OWN held-out recordings (the lockbox), judged by the gateway's own logic.

Usage (training laptop):
    python ml/eval_own.py --train features/vnat.parquet features/purdue.parquet features/own.parquet \
        --rec ~/veriqos-data/2026-12-02_day4 [more recordings] --lockbox-device phone-c --out results/own_check

What it does (rule fixed in docs/OWN_DATASET.md before any lockbox result exists)
  1. Trains the candidate forest with the shipped recipe on --train, equal total weight per dataset, and
     exports it to the gateway's JSON format.
  2. Takes the lockbox flows (recordings made with --lockbox, and every session of a --lockbox-device; the
     same kept flows prepare_own.py writes to own_lockbox.parquet) and replays each one alone through a fresh
     veriqos/flowwatch.FlowWatch, exactly as replay_gateway.py does: rules, the shipped model file, the candidate.
  3. Reports, per model:
       A  streaming, bulk and web flows ever put in the priority lane   (false alarms; lower is better)
       B  game sessions whose main flow was ever protected                (higher is better)
       C  call sessions whose main flow was protected in >= 50% of steps  (higher is better)
     The main flow of a session = its biggest kept flow (as in score_live.py).
The lockbox must never be used to choose features, settings or thresholds. Run this once per candidate.
"""
from __future__ import annotations

import argparse
import os
import sys

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import prepare_own as P     # noqa: E402
import replay_gateway as RG  # noqa: E402
import train as T           # noqa: E402

SHIPPED = os.path.join(os.path.dirname(HERE), "veriqos", "models", "own_gw2.json.gz")
A_MAX_SHARE = 0.05
C_MIN_SHARE = 0.95


def lockbox_flows(recs, lockbox_devices):
    out = []
    for folder in recs:
        flows, _ = P.label_flows(os.path.expanduser(folder), set(lockbox_devices))
        for meta, flow, kept in flows:
            if kept and meta["split"] == "lockbox":
                out.append((meta, flow))
    return out


def replay(flows, models):
    res = []
    for meta, flow in flows:
        for tag, path in models:
            n, p = RG.replay_flow(flow["ts"], flow["size"], flow["dirn"], flow["proto"], path)
            res.append({"session_id": meta["session_id"], "flow_id": meta["flow_id"], "label": meta["label"],
                        "app": meta["app"], "device": meta["device"], "bytes": int(flow["size"].sum()),
                        "model": tag, "steps": n, "protected_steps": p})
    return pd.DataFrame(res)


def score(res):
    """-> {model: {"A": (k, n), "B": (k, n), "C": (k, n)}}"""
    res = res.assign(ever=res["protected_steps"] > 0,
                     most=res["protected_steps"] >= 0.5 * res["steps"].clip(lower=1))
    out = {}
    for m, g in res.groupby("model"):
        neg = g[g["label"].isin(["streaming", "bulk", "web"])]
        main = g.sort_values("bytes", ascending=False).drop_duplicates("session_id")
        games, calls = main[main["label"] == "interactive"], main[main["label"] == "call"]
        out[m] = {"A": (int(neg["ever"].sum()), len(neg)), "B": (int(games["ever"].sum()), len(games)),
                  "C": (int(calls["most"].sum()), len(calls))}
    return out


def verdicts(s):
    def share(kn):
        return kn[0] / kn[1] if kn[1] else 0.0
    c, r, sh = s["candidate"], s["rules"], s.get("shipped")
    replace = {"A: no more false alarms than the shipped file": sh is None or c["A"][0] <= sh["A"][0],
               "B: no fewer games protected than the shipped file": sh is None or c["B"][0] >= sh["B"][0],
               "C: no fewer calls protected than the shipped file": sh is None or c["C"][0] >= sh["C"][0]}
    default = {f"A: false alarms <= rules and <= {A_MAX_SHARE:.0%}": c["A"][0] <= r["A"][0] and share(c["A"]) <= A_MAX_SHARE,
               "B: games protected >= rules": c["B"][0] >= r["B"][0],
               f"C: calls protected for most of the call >= {C_MIN_SHARE:.0%} and > rules":
                   share(c["C"]) >= C_MIN_SHARE and c["C"][0] > r["C"][0]}
    return replace, default


def report(s, res, out):
    lines = ["# Own-data ship check (lockbox)", "",
             "| model | A: streaming/bulk/web ever protected | B: games protected | C: calls protected most of the call |",
             "|---|---|---|---|"]
    for m, v in s.items():
        lines.append(f"| {m} | {v['A'][0]} of {v['A'][1]} | {v['B'][0]} of {v['B'][1]} | {v['C'][0]} of {v['C'][1]} |")
    if "candidate" in s and "rules" in s:
        rep, dfl = verdicts(s)
        for title, checks in (("Replace the shipped ML file with the candidate", rep),
                              ("Make the candidate ML the default instead of the rules", dfl)):
            ok = all(checks.values())
            lines += ["", f"## {title}: {'PASS' if ok else 'NOT YET'}", ""]
            lines += [f"- {'pass' if v else 'FAIL'}: {k}" for k, v in checks.items()]
    lines += ["", "## Per app (share of the app's flows ever protected)", "", "```",
              res.assign(ever=res["protected_steps"] > 0).pivot_table(index=["label", "app"], columns="model",
                                                                      values="ever", aggfunc="mean").round(2).to_string(),
              "```"]
    text = "\n".join(lines) + "\n"
    with open(os.path.join(out, "own_check.md"), "w") as fh:
        fh.write(text)
    return text


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--train", nargs="+", required=True, help="feature Parquet files to train the candidate on")
    ap.add_argument("--rec", nargs="+", required=True, help="recording folders (only their lockbox part is used)")
    ap.add_argument("--lockbox-device", nargs="*", default=[])
    ap.add_argument("--out", default="results/own_check")
    ap.add_argument("--shipped", default=SHIPPED, help="the current model file, for reference ('none' to skip)")
    a = ap.parse_args()
    os.makedirs(os.path.join(a.out, "models"), exist_ok=True)

    df = T.prepare(pd.concat([pd.read_parquet(p) for p in a.train], ignore_index=True))
    if "own" in set(df["dataset"]) and "split" in df.columns and (df["split"] == "lockbox").any():
        sys.exit("a --train file contains lockbox rows; use the files prepare_own.py writes")
    cols = T.feature_columns(df, strong=False, drop="all")
    cand = RG.write_forest(RG.train_forest(df, cols, df["dataset"].nunique() > 1), cols,
                           os.path.join(a.out, "models", "candidate.json.gz"),
                           "candidate: " + " + ".join(sorted(df["dataset"].unique())))
    models = [("rules", "rules"), ("candidate", cand)]
    if a.shipped != "none":
        models.insert(1, ("shipped", a.shipped))

    flows = lockbox_flows(a.rec, a.lockbox_device)
    lock_sessions = {m["session_id"] for m, _ in flows}
    if lock_sessions & set(df["session_id"]):
        sys.exit("lockbox sessions are also in the training data: stop and fix the split")
    if not flows:
        sys.exit("no lockbox flows: record with --lockbox or pass --lockbox-device")
    print(f"training rows {len(df)} ({', '.join(sorted(df['dataset'].unique()))}); lockbox flows {len(flows)} "
          f"in {len(lock_sessions)} sessions")
    res = replay(flows, models)
    res.to_parquet(os.path.join(a.out, "replay_lockbox.parquet"), index=False)
    print(report(score(res), res, a.out))


if __name__ == "__main__":
    main()
