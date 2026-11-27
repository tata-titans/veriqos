"""Edge-case tests for features.py.  Run:  python -m pytest -q tests"""
import os
import struct
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import features as F  # noqa: E402


def _rtp(seq, ssrc=0x1234):
    return bytes([0x80, 111]) + struct.pack("!HII", seq, 0, ssrc)


def call_flow(n=60):
    ts = np.arange(n) * 0.02
    return {"ts": ts, "size": np.full(n, 160), "dirn": np.where(np.arange(n) % 2, -1, 1),
            "proto": 17, "sport": 50000, "dport": 3478, "flags": None,
            "heads": [_rtp(i // 2 + 1, 0x10 + (i % 2)) for i in range(n)]}


def test_call_like_flow_signals():
    rows = F.extract_rows(call_flow(), {"label": "call"})
    r = {x["window"]: x for x in rows}
    assert set(r) == {"n10", "n20", "n50", "t1", "t3", "t5"}
    assert r["n20"]["sig_rtp"] == 1.0 and r["n20"]["sig_call_port"] == 1.0
    assert r["n20"]["sig_stun"] == 0.0
    assert r["n50"]["all_iat_frac_10_40ms"] == 1.0
    assert abs(r["n50"]["up_pkt_frac"] - 0.5) < 1e-9


def test_short_flow_gives_no_rows():
    f = call_flow(4)
    assert F.extract_rows(f, {}) == []


def test_n_window_longer_than_flow_is_skipped():
    rows = F.extract_rows(call_flow(15), {})
    ws = {x["window"] for x in rows}
    assert "n10" in ws and "n20" not in ws and "n50" not in ws


def test_one_way_zero_duration_no_crash():
    f = {"ts": np.zeros(8), "size": np.full(8, 1500), "dirn": np.ones(8), "proto": 6,
         "sport": 1, "dport": 2, "flags": np.full(8, 0x10), "heads": None}
    r = F.extract_rows(f, {})[0]
    assert r["duration"] == 0.0 and r["dn_size_mean"] == 0.0 and r["up_byte_frac"] == 1.0
    assert np.isnan(r["sig_rtp"])            # no payload bytes available -> unknown
    assert r["tcp_ack_only"] == 8.0
    assert all(np.isfinite(v) for k, v in r.items() if isinstance(v, float) and not k.startswith("sig_"))


def test_unsorted_timestamps_are_sorted():
    f = call_flow(30)
    idx = np.random.default_rng(0).permutation(30)
    g = dict(f, ts=f["ts"][idx], size=f["size"][idx], dirn=f["dirn"][idx], heads=[f["heads"][i] for i in idx])
    a = F.extract_rows(f, {})[0]
    b = F.extract_rows(g, {})[0]
    assert a["all_iat_mean"] == b["all_iat_mean"]


def test_pcap_roundtrip_stun_and_no_payload_stored():
    import dpkt
    path = os.path.join(tempfile.gettempdir(), "veriqos_t.pcap")
    with open(path, "wb") as fh:
        w = dpkt.pcap.Writer(fh)
        for i in range(10):
            body = b"\x00\x01\x00\x00" + struct.pack("!I", F.STUN_COOKIE) + b"SECRETPAYLOAD" * 5
            src, dst, sp, dp = (b"\x0a\0\0\1", b"\x0a\0\0\2", 40000, 19302) if i % 2 == 0 \
                else (b"\x0a\0\0\2", b"\x0a\0\0\1", 19302, 40000)
            u = dpkt.udp.UDP(sport=sp, dport=dp, data=body); u.ulen = len(u)
            ip = dpkt.ip.IP(src=src, dst=dst, p=17, data=u); ip.len = len(ip)
            w.writepkt(bytes(dpkt.ethernet.Ethernet(type=0x0800, data=ip)), ts=1.0 + i * 0.02)
    flows = list(F.flows_from_pcap(path))
    os.remove(path)
    assert len(flows) == 1                                    # both directions -> one flow
    f = flows[0][1]
    assert sorted(set(f["dirn"])) == [-1, 1]
    assert all(len(h) <= 12 for h in f["heads"])              # never more than 12 payload bytes
    r = F.extract_rows(f, {})[0]
    assert r["sig_stun"] == 1.0 and r["sig_call_port"] == 1.0
