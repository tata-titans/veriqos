"""Synthetic checks for replay_gateway.replay_flow (the FlowWatch replay used by the ship check)."""
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import replay_gateway as R  # noqa: E402

SHIPPED = os.path.join(R.ROOT, "veriqos", "models", "own_gw2.json.gz")


def media(dur, t0=0.0, pps=50):
    n = int(dur * pps)
    t = t0 + np.arange(n) / pps
    ts = np.concatenate([t, t + 0.003])
    size = np.concatenate([np.full(n, 1000), np.full(n, 200)])
    dirn = np.concatenate([np.ones(n, int), -np.ones(n, int)])
    return ts, size, dirn


def test_steps_and_bounds_rules_and_ml():
    ts, size, dirn = media(20)
    for model in ("rules", SHIPPED):
        n, p = R.replay_flow(ts, size, dirn, 17, model)
        assert n == 10 and 0 <= p <= n


def test_gap_longer_than_forget_restarts_protection():
    a = media(20)
    b = media(20, t0=40.0)                     # 20 s silence > FORGET_S
    ts, size, dirn = (np.concatenate([x, y]) for x, y in zip(a, b))
    n, p = R.replay_flow(ts, size, dirn, 17, "rules")
    n1, p1 = R.replay_flow(*a, 17, "rules")
    assert n == 2 * n1
    assert p == 2 * p1                         # the second half earns protection again from scratch


def test_flow_state_does_not_leak_between_flows():
    ts, size, dirn = media(20)
    first = R.replay_flow(ts, size, dirn, 17, "rules")
    second = R.replay_flow(ts, size, dirn, 17, "rules")
    assert first == second
