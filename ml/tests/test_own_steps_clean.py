"""own_steps --clean-labels: which flows of a session carry its label, and the own_gw2 file loads with its gate."""
import gzip
import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import own_steps as OS       # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def f(nbytes, dport):
    return {"size": np.array([nbytes]), "dport": dport}


def test_call_keeps_main_flow_even_on_tcp_443():
    meta = {"label": "call"}
    assert OS.clean_keep(meta, f(500_000, 443), main_bytes=500_000)          # TURN relay over TCP 443 = main flow
    assert not OS.clean_keep(meta, f(100_000, 443), main_bytes=500_000)      # background QUIC on the laptop
    assert OS.clean_keep(meta, f(100_000, 3478), main_bytes=500_000)         # second media flow on a relay port


def test_game_keeps_only_game_server_flows():
    meta = {"label": "interactive"}
    assert OS.clean_keep(meta, f(50_000, 9339), main_bytes=600_000)          # UDP battle flow, small
    assert not OS.clean_keep(meta, f(600_000, 443), main_bytes=600_000)      # ads/update download over HTTPS


def test_negatives_untouched():
    for lab in ("streaming", "bulk", "web"):
        assert OS.clean_keep({"label": lab}, f(1, 443), main_bytes=10**9)


def test_own_gw2_file_matches_own_gw_format():
    load = lambda n: json.load(gzip.open(os.path.join(ROOT, "veriqos", "models", n), "rt"))
    a, b = load("own_gw.json.gz"), load("own_gw2.json.gz")
    assert b["format"] == a["format"] and b["features"] == a["features"] and b["classes"] == a["classes"]
    assert b["meta"]["rt_min_conf"] == 0.90
