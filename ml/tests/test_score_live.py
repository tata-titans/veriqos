"""Checks for ml/score_live.py (live-test scoring from flows.jsonl)."""
import datetime as dt
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import score_live as S  # noqa: E402


def test_protection_rule_matches_flowwatch():
    v, b, u = ("video_call", 0.7), ("bulk", 0.9), ("unknown", 0.3)
    assert S.protection([v, v, v]) == [False, True, True]
    assert S.protection([v, u, v]) == [False, False, False]            # not 2 in a row
    assert S.protection([("video_call", 0.5)] * 3) == [False] * 3      # below 0.60
    assert S.protection([v, v] + [b] * 5 + [u]) == [False, True, True, True, True, True, False, False]


def test_end_to_end(tmp_path):
    t0 = dt.datetime(2026, 12, 1, 14, 0, 0).timestamp()
    fl = tmp_path / "flows.jsonl"
    with open(fl, "w") as fh:
        for k in range(10):
            fh.write(json.dumps({"t": t0 + 2 * k, "flows": [
                {"flow": "10.42.0.23 udp:5000 <-> 1.2.3.4:3478", "home": "10.42.0.23", "kbit_s": 1500, "age_s": 0.1,
                 "detected": "video_call", "confidence": 0.8, "rules": {"label": "video_call", "conf": 0.8},
                 "ml": {"label": "unknown", "conf": 0.4}},
                {"flow": "10.42.0.30 udp:6000 <-> 5.6.7.8:443", "home": "10.42.0.30", "kbit_s": 4000, "age_s": 0.1,
                 "detected": "bulk", "confidence": 0.9, "rules": {"label": "bulk", "conf": 0.9},
                 "ml": {"label": "video_call", "conf": 0.9}}]}) + "\n")
    acts = tmp_path / "acts.csv"
    acts.write_text("start,end,device,activity,label\n14:00:00,14:01:00,10.42.0.23,meet,call\n"
                    "14:00:00,14:01:00,10.42.0.30,youtube,streaming\n")
    out = subprocess.run([sys.executable, os.path.join(os.path.dirname(S.__file__), "score_live.py"),
                          "--flows", str(fl), "--activities", str(acts), "--out", str(tmp_path / "o")],
                         capture_output=True, text=True, check=True).stdout
    assert "| A: streaming+bulk+web flows ever protected | 0 of 1 | 1 of 1 |" in out
    assert "| C: call flows protected >= 50% of steps | 1 of 1 | 0 of 1 |" in out
