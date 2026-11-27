"""Leak-guard tests for train.py.  Run:  python -m pytest -q tests"""
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import train as T  # noqa: E402


def _toy():
    rng = np.random.default_rng(0)
    n = 400
    return T.prepare(pd.DataFrame({
        "dataset": "t", "session_id": [f"s{i % 40}" for i in range(n)], "file": "f",
        "flow_id": [f"f{i}" for i in range(n)], "window": "n20",
        "label": [T.CLASSES[(i % 40) % 4] for i in range(n)], "app": "a",
        "sport": rng.integers(1, 65535, n), "dport": 443, "n_flow_pkts": 50, "segment": 0, "vpn": 0,
        "proto_udp": 0.0, "sig_call_port": 0.0, "all_size_mean": rng.normal(size=n)}))


def test_label_and_ports_never_features():
    cols = T.feature_columns(_toy(), strong=True)
    assert "y" not in cols and "label" not in cols and "sport" not in cols and "dport" not in cols
    assert "all_size_mean" in cols


def test_holdout_has_no_session_overlap():
    d = _toy()
    dev, te = T.holdout_split(d)
    assert te.any() and dev.any()
    assert not set(d.session_id[dev]) & set(d.session_id[te])


def test_random_features_score_near_chance():
    """If a pipeline scores well on pure noise, something is leaking."""
    d = _toy()
    res, _ = T.run_window(d, "n20", False, {"tree_d4": T.make_models()["tree_d4"]}, do_extras=False)
    assert res["tree_d4"]["cv_macro_f1"] < 0.5
