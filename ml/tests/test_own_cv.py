"""own_cv.simulate (the fast copy of FlowWatch's decision) must match the real FlowWatch replay, gate included."""
import gzip
import json
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import own_cv as CV          # noqa: E402
import own_steps as OS       # noqa: E402
import replay_gateway as R   # noqa: E402

SHIPPED = os.path.join(R.ROOT, "veriqos", "models", "own_gw2.json.gz")


def flow(kind, dur, seed, gap_at=None):
    rng = np.random.default_rng(seed)
    if kind == "call":       # two-way media, 50 packets/s each way, jitter
        n = int(dur * 50)
        t = np.arange(n) / 50 + rng.uniform(0, 0.004, n)
        ts = np.concatenate([t, t + 0.003])
        size = np.concatenate([rng.integers(900, 1200, n), rng.integers(100, 300, n)])
        dirn = np.concatenate([np.ones(n, int), -np.ones(n, int)])
    else:                    # bursty one-way chunks every ~3 s, as a video player does
        ts, size, dirn = [], [], []
        for c in np.arange(0, dur, 3.0):
            k = int(rng.integers(50, 400))
            ts += list(c + np.sort(rng.uniform(0, 0.6, k))); size += [1400] * k; dirn += [-1] * k
            ts += list(c + np.sort(rng.uniform(0, 0.6, k // 8))); size += [60] * (k // 8); dirn += [1] * (k // 8)
        ts, size, dirn = np.array(ts), np.array(size), np.array(dirn)
    if gap_at is not None:
        ts = np.where(ts > gap_at, ts + 15.0, ts)      # a 15 s silence: FlowWatch forgets the flow
    return ts, size, dirn


def tables(flows):
    S, H = [], []
    for fid, (ts, size, dirn, proto) in flows.items():
        for s, rl, rc, halves in OS.flow_steps(ts, size, dirn, proto):
            S.append({"flow_id": fid, "step": s, "rules_label": rl, "rules_conf": rc})
            H += [dict({"flow_id": fid, "step": s, "half": k}, **f) for k, f in enumerate(halves)]
    # through Parquet, as own_cv reads them (a missing rules answer comes back as NaN)
    return pd.DataFrame(S).astype({"rules_label": object}), pd.DataFrame(H)


def gated_copy(src, dst, gate):
    with gzip.open(src, "rt") as fh:
        m = json.load(fh)
    m["meta"]["rt_min_conf"] = gate
    with gzip.open(dst, "wt") as fh:
        json.dump(m, fh)
    return dst


def test_simulate_matches_flowwatch_replay(tmp_path):
    flows = {"call": (*flow("call", 40, 1), 17), "video": (*flow("video", 60, 2), 17),
             "gap": (*flow("call", 50, 3, gap_at=20), 17), "tcp": (*flow("video", 40, 4), 6)}
    st, h = tables(flows)
    st.to_parquet(tmp_path / "s.parquet")
    st = pd.read_parquet(tmp_path / "s.parquet")
    gated = gated_copy(SHIPPED, str(tmp_path / "gated.json.gz"), 0.9)
    f = CV.MC.Forest(SHIPPED)
    P = np.array([[f.proba(r)[c] for c in f.classes] for r in h[f.features].to_dict("records")])
    ans = CV.ml_answers(st, h, P, list(f.classes))
    for fid, (ts, size, dirn, proto) in flows.items():
        a = ans[ans["flow_id"] == fid].sort_values("step")
        n, p = R.replay_flow(ts, size, dirn, proto, "rules")
        assert (n, p) == (len(a), int(CV.simulate(a, use_ml=False).sum())), fid
        n, p = R.replay_flow(ts, size, dirn, proto, SHIPPED)
        assert (n, p) == (len(a), int(CV.simulate(a).sum())), fid
        n, p = R.replay_flow(ts, size, dirn, proto, gated)
        assert (n, p) == (len(a), int(CV.simulate(a, ml_rt_conf=0.9).sum())), fid


def test_gate_only_ever_removes_protection(tmp_path):
    flows = {"call": (*flow("call", 40, 5), 17), "video": (*flow("video", 60, 6), 17)}
    st, h = tables(flows)
    f = CV.MC.Forest(SHIPPED)
    P = np.array([[f.proba(r)[c] for c in f.classes] for r in h[f.features].to_dict("records")])
    ans = CV.ml_answers(st, h, P, list(f.classes))
    for fid in flows:
        a = ans[ans["flow_id"] == fid].sort_values("step")
        assert CV.simulate(a, ml_rt_conf=0.95).sum() <= CV.simulate(a).sum()


def test_folds_keep_sessions_together():
    fl = pd.DataFrame({"flow_id": [f"f{i}" for i in range(40)], "session_id": [f"s{i // 2}" for i in range(40)],
                       "label": [["call", "streaming", "bulk", "interactive"][(i // 2) % 4] for i in range(40)],
                       "device": "d"})
    seen = []
    for te in CV.folds(fl, 0):
        seen += sorted(te)
    assert sorted(seen) == sorted(fl["session_id"].unique())      # every session tested exactly once
