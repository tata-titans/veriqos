"""Score a live-test session from the controller's flows.jsonl (see docs/ML_LIVE_TEST.md).

Usage:
    python ml/score_live.py --flows <logdir>/flows.jsonl --activities activities.csv [--out results/live]

activities.csv (written by hand during the session, local clock of the gateway, 24 h):
    start,end,device,activity,label
    14:02:00,14:07:30,10.42.0.23,meet call camera on,call
    14:10:00,14:16:00,10.42.0.23,youtube chrome,streaming
    ...
label is one of call, streaming, bulk, interactive (game), web (browsing), or skip.
ml/record_session.py writes this file for you (extra columns are ignored here).

Each flows.jsonl line is one 2-second detector step with every flow's rules answer and ML answer, whichever
classifier was switched on. For each flow and each classifier this script replays the gateway's protection rule
(veriqos/flowwatch.py: interactive or video_call at confidence >= 0.60 in 2 steps in a row, then sticky; 5
confident bulk steps in a row release it) and reports, per activity label:
    A  streaming / bulk / web flows ever protected  (lower is better)
    B  call / interactive flows ever protected      (higher is better)
    C  call flows protected in >= 50% of their steps
A flow gets the label of the activity whose time window and device contain most of its steps.
Only the biggest flow of a call is its media flow; small flows of a call device (signalling, DNS) are
reported separately as "call device, minor flow" and are not counted in B or C.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "veriqos"))
import flowwatch as FW  # noqa: E402

RT = ("interactive", "video_call")


def load_activities(path, day):
    acts = []
    with open(path) as fh:
        for r in csv.DictReader(fh):
            s = dt.datetime.combine(day, dt.time.fromisoformat(r["start"])).timestamp()
            e = dt.datetime.combine(day, dt.time.fromisoformat(r["end"])).timestamp()
            acts.append({"start": s, "end": e, "device": r["device"].strip(), "activity": r["activity"].strip(),
                         "label": r["label"].strip()})
    return acts


def protection(answers):
    """answers = [(label, conf)] per consecutive step of one flow -> [protected?] per step (FlowWatch rule)."""
    out, rt, bulk, sticky = [], 0, 0, False
    for lab, conf in answers:
        rt = rt + 1 if (lab in RT and conf >= FW.RT_MIN_CONF) else 0
        bulk = bulk + 1 if (lab == "bulk" and conf >= 0.75) else 0
        if not sticky and rt >= FW.STREAK_NEEDED:
            sticky = True
        elif sticky and bulk >= FW.UNSTICK_BULK_WINDOWS:
            sticky = False
        out.append(sticky)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--flows", required=True)
    ap.add_argument("--activities", required=True)
    ap.add_argument("--out", default="results/live")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)

    steps = defaultdict(list)            # flow -> [(t, home, kbit_s, rules(label,conf), ml(label,conf) or None)]
    first_t = None
    with open(a.flows) as fh:
        for line in fh:
            rec = json.loads(line)
            first_t = first_t or rec["t"]
            for f in rec["flows"]:
                if f.get("age_s", 0) > 2.5:              # not refreshed this step
                    continue
                r = f.get("rules") or {"label": f["detected"], "conf": f["confidence"]}
                m = f.get("ml")
                steps[f["flow"]].append((rec["t"], f["home"], f.get("kbit_s", 0), (r["label"], r["conf"]),
                                         (m["label"], m["conf"]) if m else None))
    acts = load_activities(a.activities, dt.date.fromtimestamp(first_t))

    rows = []
    for flow, st in steps.items():
        votes = defaultdict(int)
        for t, home, *_ in st:
            for i, ac in enumerate(acts):
                if ac["device"] == home and ac["start"] <= t <= ac["end"]:
                    votes[i] += 1
        if not votes:
            continue
        ac = acts[max(votes, key=votes.get)]
        if ac["label"] == "skip":
            continue
        rules = protection([s[3] for s in st])
        ml = protection([s[4] if s[4] else s[3] for s in st])   # live: rules answer when ML has none
        rows.append({"flow": flow, "activity": ac["activity"], "label": ac["label"], "steps": len(st),
                     "kbit_s_mean": sum(s[2] for s in st) / len(st),
                     "rules_ever": any(rules), "rules_frac": sum(rules) / len(st),
                     "ml_ever": any(ml), "ml_frac": sum(ml) / len(st)})
    # the media flow of a call = the biggest flow of that activity on that device
    by_act = defaultdict(list)
    for r in rows:
        by_act[(r["activity"], r["label"])].append(r)
    for (act, lab), rs in by_act.items():
        if lab == "call":
            big = max(rs, key=lambda r: r["kbit_s_mean"] * r["steps"])
            for r in rs:
                if r is not big:
                    r["label"] = "call device, minor flow"

    def count(sel, key):
        return sum(r[key] for r in rows if sel(r)), sum(1 for r in rows if sel(r))

    lines = ["| check | rules | ML |", "|---|---|---|"]
    for name, sel, key in (("A: streaming+bulk+web flows ever protected",
                            lambda r: r["label"] in ("streaming", "bulk", "web"), "ever"),
                           ("B: call+interactive flows ever protected", lambda r: r["label"] in ("call", "interactive"), "ever")):
        (rp, n), (mp, _) = count(sel, f"rules_{key}"), count(sel, f"ml_{key}")
        lines.append(f"| {name} | {rp} of {n} | {mp} of {n} |")
    calls = [r for r in rows if r["label"] == "call"]
    if calls:
        lines.append(f"| C: call flows protected >= 50% of steps | {sum(r['rules_frac'] >= .5 for r in calls)} of {len(calls)}"
                     f" | {sum(r['ml_frac'] >= .5 for r in calls)} of {len(calls)} |")
    lines += ["", "| activity | label | flow | steps | rules: protected share | ML: protected share |", "|---|---|---|---|---|---|"]
    for r in sorted(rows, key=lambda r: (r["activity"], -r["steps"])):
        lines.append(f"| {r['activity']} | {r['label']} | {r['flow']} | {r['steps']} | {r['rules_frac']:.2f} | {r['ml_frac']:.2f} |")
    text = "\n".join(lines)
    with open(os.path.join(a.out, "live_score.md"), "w") as fh:
        fh.write(text)
    print(text)


if __name__ == "__main__":
    main()
