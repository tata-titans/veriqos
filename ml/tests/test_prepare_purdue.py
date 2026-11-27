"""Tests for prepare_purdue.py on small synthetic Purdue-style session folders.

The Purdue VCA release has no PCAPs: each call is a folder of CSVs
(time, src, dst, src_port, dst_port, protocol, size, rtp_*), so these tests build
such folders (and a zip of them) instead of PCAPs.   Run:  python -m pytest -q ml/tests
"""
import os
import sys
import zipfile

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import features as F  # noqa: E402
import prepare_purdue as P  # noqa: E402
import train as T  # noqa: E402

CLI = "10.10.7.2"
SRV = "192.168.3.1"
HDR = "time,src,dst,src_port,dst_port,protocol,size,rtp_PT,rtp_ssrc,rtp_seq,rtp_ts\n"
T0 = 1746228600.0


def pkt(t, src, dst, sp, dp, proto, size, seq=-1):
    return (t, src, dst, sp, dp, proto, size, -1, -1, seq, -1)


def media(dur, pps=50, up_size=1014, dn_size=214, sport=50000, dport=8801, t0=T0, srv=SRV):
    """Two-way UDP media flow: (uplink rows, downlink rows). Sizes are Ethernet frame lengths."""
    n = max(int(dur * pps), 1)
    ts = t0 + np.arange(n) / pps
    up = [pkt(t, CLI, srv, sport, dport, 17, up_size, i) for i, t in enumerate(ts)]
    dn = [pkt(t + 0.003, srv, CLI, dport, sport, 17, dn_size, i) for i, t in enumerate(ts)]
    return up, dn


def write_session(root, app="Zoom", scen="ConstantBandwidth", trace="zoomConstantBandwidth_5_1024_0",
                  up=(), dn=(), up_text=None, dn_text=None, files=("up", "dn")):
    d = os.path.join(root, "pam2026", app, scen, trace)
    os.makedirs(d, exist_ok=True)
    for key, name, rows, text in (("up", P.UP_FILE, up, up_text), ("dn", P.DN_FILE, dn, dn_text)):
        if key not in files:
            continue
        with open(os.path.join(d, name), "w") as fh:
            if text is not None:
                fh.write(text)
            else:
                fh.write(HDR)
                for r in rows:
                    fh.write(",".join(str(x) for x in r) + "\n")
    with open(os.path.join(d, "qoe.csv"), "w") as fh:
        fh.write("timestamp,qr_code_data\n0.0,1\n")
    return d


def run(root):
    df, per_app = P.convert(root, workers=1)
    total = sum(per_app.values(), P.Counter())
    return df, total


@pytest.fixture
def root(tmp_path):
    return str(tmp_path)


# --------------------------------------------------------------------------
def test_media_flow_is_call_and_tcp_signalling_dropped(root):
    up, dn = media(30)
    up += [pkt(T0 + i, CLI, "192.168.2.5", 51000, 443, 6, 300) for i in range(10)]
    dn += [pkt(T0 + i + .01, "192.168.2.5", CLI, 443, 51000, 6, 1514) for i in range(10)]
    write_session(root, up=up, dn=dn)
    df, st = run(root)
    assert set(df["label"]) == {"call"}
    assert st["flow_kept:call"] == 1 and st["flow_drop:client_tcp(signalling/web)"] == 1
    assert set(df["dataset"]) == {"purdue"} and set(df["app"]) == {"zoom"} and set(df["vpn"]) == {0}
    assert set(df["session_id"]) == {"purdue:Zoom/ConstantBandwidth/zoomConstantBandwidth_5_1024_0"}


def test_zip_and_folder_give_identical_rows(root, tmp_path):
    up, dn = media(10)
    write_session(root, up=up, dn=dn)
    zpath = str(tmp_path / "pam.zip")
    with zipfile.ZipFile(zpath, "w") as z:
        for base, _, files in os.walk(os.path.join(root, "pam2026")):
            for f in files:
                full = os.path.join(base, f)
                z.write(full, os.path.relpath(full, root))
    a, _ = run(root)
    b, _ = P.convert(zpath, workers=1)
    pd.testing.assert_frame_equal(a.reset_index(drop=True), b.reset_index(drop=True))


def test_sizes_are_ip_total_length(root):
    # 1014-byte frame = 1000-byte IP packet; 214 -> 200
    up, dn = media(5)
    write_session(root, up=up, dn=dn)
    df, _ = run(root)
    r = df[(df["window"] == "t1") & (df["segment"] == 0)].iloc[0]
    assert r["up_size_max"] == 1000 and r["up_size_min"] == 1000
    assert r["dn_size_max"] == 200 and r["dn_size_min"] == 200


def test_padded_60_byte_frames():
    size = np.array([60, 60, 66, 1514, 60, 74])
    proto = np.array([6, 17, 6, 6, 17, 6])
    v6 = np.array([False, False, False, False, True, True])
    ip, npad = P.ip_length(size, proto, v6)
    assert ip.tolist() == [40, 46, 52, 1500, 46, 60]   # IPv6 frames are never padded: plain -14
    assert npad == 2


def test_direction_signs(root):
    up, dn = media(5, up_size=1014, dn_size=214)
    write_session(root, up=up, dn=dn)
    df, _ = run(root)
    r = df[(df["window"] == "t1") & (df["segment"] == 0)].iloc[0]
    # client-sent packets (+1) are the 1000-byte ones, received (-1) the 200-byte ones
    assert r["up_size_mean"] == 1000 and r["dn_size_mean"] == 200
    assert r["pkts_up"] > 0 and r["pkts_dn"] > 0 and abs(r["pkts_up"] - r["pkts_dn"]) <= 1   # t1 includes t=1.000 s


def test_ipv6_session(root, monkeypatch):
    import ipaddress
    monkeypatch.setattr(P, "CLIENT_NETS", P.CLIENT_NETS + [ipaddress.ip_network("fd00:7::/64")])
    c6, s6 = "fd00:7::2", "2001:db8::1"
    n = 100
    up = [pkt(T0 + i / 50, c6, s6, 50000, 3478, 17, 1074) for i in range(n)]
    dn = [pkt(T0 + i / 50 + .002, s6, c6, 3478, 50000, 17, 274) for i in range(n)]
    write_session(root, app="GoogleMeet", scen="ConstantBandwidth", trace="meetConstantBandwidth_5_1024_0", up=up, dn=dn)
    df, st = run(root)
    assert st["flow_kept:call"] == 1
    r = df[(df["window"] == "t1") & (df["segment"] == 0)].iloc[0]
    assert r["up_size_max"] == 1060 and r["dn_size_max"] == 260


def test_corrupt_and_truncated_files_are_skipped_and_counted(root):
    write_session(root, trace="zoomConstantBandwidth_5_1024_0", up_text="\x00\xff\x13garbage", dn_text="\x00\x01")
    write_session(root, trace="zoomConstantBandwidth_5_1024_1", up_text="a,b,c\n1,2,3\n", dn_text="a,b\n1,2\n")
    up, dn = media(5)
    good = HDR + "".join(",".join(map(str, r)) + "\n" for r in up)
    write_session(root, trace="zoomConstantBandwidth_5_1024_2", up_text=good[: len(good) // 2 + 7],
                  dn_text=HDR + "".join(",".join(map(str, r)) + "\n" for r in dn))
    df, st = run(root)                                  # must not raise
    assert st["session_corrupt_file"] == 2
    assert st["pkts_bad_row"] >= 1 or st["session_ok"] == 1


def test_missing_file(root):
    up, dn = media(5)
    write_session(root, up=up, dn=dn, files=("dn",))
    df, st = run(root)
    assert df.empty and st["session_missing_file"] == 1


def test_empty_capture(root):
    write_session(root, up=[], dn=[])
    df, st = run(root)
    assert df.empty and st["session_empty"] == 1


def test_out_of_order_packets_give_same_rows(root, tmp_path):
    up, dn = media(10)
    write_session(root, up=up, dn=dn)
    a, _ = run(root)
    rng = np.random.default_rng(0)
    other = str(tmp_path / "shuffled")
    write_session(other, up=[up[i] for i in rng.permutation(len(up))], dn=[dn[i] for i in rng.permutation(len(dn))])
    b, _ = run(other)
    pd.testing.assert_frame_equal(a.reset_index(drop=True), b.reset_index(drop=True))


def test_duplicate_packets_are_removed_and_counted(root, tmp_path):
    up, dn = media(10)
    write_session(root, up=up, dn=dn)
    a, _ = run(root)
    other = str(tmp_path / "dups")
    write_session(other, up=up + up[:20], dn=dn + dn[5:8])
    b, st = run(other)
    assert st["pkts_duplicate"] == 23
    pd.testing.assert_frame_equal(a.reset_index(drop=True), b.reset_index(drop=True))


def test_same_time_packets_with_different_rtp_seq_are_not_duplicates(root):
    up, dn = media(5)
    burst = [pkt(T0 + 1.0, SRV, CLI, 8801, 50000, 17, 214, 9000 + k) for k in range(5)]
    write_session(root, up=up, dn=dn + burst)
    _, st = run(root)
    assert st["pkts_duplicate"] == 0


def test_one_way_flow_dropped(root):
    up, dn = media(10)
    up += [pkt(T0 + i / 50, CLI, "192.168.4.4", 52000, 8801, 17, 500) for i in range(400)]
    write_session(root, up=up, dn=dn)
    df, st = run(root)
    assert st["flow_drop:client_udp_oneway_or_probe"] == 1 and st["flow_kept:call"] == 1


def test_keepalive_flow_dropped(root):
    up, dn = media(60)
    ka_u = [pkt(T0 + i, CLI, "192.168.4.4", 52000, 3478, 17, 100) for i in range(60)]
    ka_d = [pkt(T0 + i + .01, "192.168.4.4", CLI, 3478, 52000, 17, 100) for i in range(60)]
    write_session(root, up=up + ka_u, dn=dn + ka_d)
    _, st = run(root)
    assert st["flow_drop:client_udp_keepalive(<20pps)"] == 1 and st["flow_kept:call"] == 1


def test_flows_under_5_packets_dropped_and_counted(root, monkeypatch):
    monkeypatch.setattr(P, "BULK_MIN_BYTES", 0)      # let a tiny background TCP flow reach the packet check
    up, dn = media(10)
    up += [pkt(T0 + i, "10.10.5.2", "192.168.0.3", 40000, 80, 6, 66) for i in range(2)]
    dn += [pkt(T0 + .5, "192.168.0.3", "10.10.5.2", 80, 40000, 6, 1514)]
    write_session(root, scen="TCPBackground", trace="zoomTCPBackground_5_1024_cubic_1MB_0", up=up, dn=dn)
    df, st = run(root)
    assert st["flow_drop:short(<5 pkts)"] == 1
    assert set(df["label"]) == {"call"}


def test_background_download_is_bulk_and_udp_filler_dropped(root):
    up, dn = media(30)
    host, srv = "10.10.6.2", "192.168.0.3"
    n = 800
    dn += [pkt(T0 + i * .01, srv, host, 5201, 40000, 6, 1514) for i in range(n)]         # 1.2 MB down
    up += [pkt(T0 + i * .02 + .001, host, srv, 40000, 5201, 6, 66) for i in range(n // 2)]  # ACKs up
    dn += [pkt(T0 + i * .002, srv, "10.10.5.2", 6000, 6001, 17, 1200) for i in range(2000)]
    write_session(root, scen="TCPBackground", trace="zoomTCPBackground_5_1024_cubic_1MB_0", up=up, dn=dn)
    df, st = run(root)
    assert st["flow_kept:bulk"] == 1 and st["flow_kept:call"] == 1
    assert st["flow_drop:bg_udp(constant-rate filler)"] == 1
    b = df[(df["label"] == "bulk") & (df["window"] == "t1") & (df["segment"] == 0)].iloc[0]
    assert b["dn_size_max"] == 1500 and b["up_size_max"] == 52        # host's own ACKs are +1 (up)
    assert b["up_byte_frac"] < 0.1


def test_call_shorter_than_1s(root):
    up, dn = media(0.8)
    write_session(root, up=up, dn=dn)
    df, st = run(root)
    assert st["flow_kept:call"] == 1 and st["session_call_under_1s"] == 1
    t1 = df[df["window"] == "t1"]
    assert len(t1) == 1 and t1.iloc[0]["duration"] < 1.0


def test_very_long_call_is_capped_at_max_segs(root):
    up, dn = media(1500, pps=20)
    write_session(root, up=up, dn=dn)
    df, _ = run(root)
    assert df["segment"].nunique() == F.MAX_SEGS
    assert df["segment"].max() == F.MAX_SEGS - 1


@pytest.mark.parametrize("app,scen,trace", [
    ("Skype", "ConstantBandwidth", "skypeConstantBandwidth_5_16_0"),     # unknown app
    ("Zoom", "WeirdScenario", "zoomWeird_5_16_0"),                       # unknown scenario
    ("Zoom", "ConstantBandwidth", "notes and stuff!"),                   # odd trace name
])
def test_odd_names_skipped_and_counted(root, app, scen, trace):
    up, dn = media(5)
    write_session(root, app=app, scen=scen, trace=trace, up=up, dn=dn)
    df, st = run(root)
    assert df.empty and st["session_bad_name"] == 1


def test_zoom_bandwidthchange_name_accepted(root):
    up, dn = media(5)
    write_session(root, scen="ChangeBandwidth", trace="zoomBandwidthChange_0.5-2.5_1024_0", up=up, dn=dn)
    df, st = run(root)
    assert st["session_ok"] == 1 and set(df["scenario"]) == {"ChangeBandwidth"}


def test_client_ip_not_identified(root, tmp_path):
    up, dn = media(5)
    other = [(r[0], "10.10.9.9", *r[2:]) for r in up]                  # no sender in the client subnet
    write_session(root, up=other, dn=[])
    df, st = run(root)
    assert df.empty and st["session_client_ip_unknown"] == 1
    two = str(tmp_path / "two")
    second = [(r[0] + .001, "10.10.7.3", *r[2:]) for r in up]           # two different clients
    write_session(two, up=up + second, dn=dn)
    df, st = run(two)
    assert df.empty and st["session_client_ip_unknown"] == 1


def test_uplink_copy_of_downlink_is_reported(root):
    _, dn = media(5)
    write_session(root, up=dn, dn=dn)
    df, st = run(root)
    assert df.empty and st["session_uplink_missing"] == 1


def test_bad_timestamp_removed(root):
    up, dn = media(10)
    dn.append(pkt(3.757e9, SRV, CLI, 8801, 50000, 17, 214))
    write_session(root, up=up, dn=dn)
    df, st = run(root)
    assert st["pkts_bad_timestamp"] == 1
    assert df["duration"].max() < 10


def test_no_port_or_ip_columns_among_features(root):
    up, dn = media(10)
    write_session(root, up=up, dn=dn)
    df, _ = run(root)
    assert not {"src", "dst", "src_port", "dst_port"} & set(df.columns)
    cols = T.feature_columns(T.prepare(df), strong=False)
    assert not {"sport", "dport", "session_id", "label", "app", "scenario", "file", "flow_id"} & set(cols)
    assert not any("port" in c or c in ("src", "dst") for c in cols)
    # the same feature set the gateway computes (scenario is a string, so never a feature)
    vn = pd.DataFrame(F.segment_rows({"ts": np.arange(20) * .02, "size": np.full(20, 200), "dirn": np.ones(20),
                                      "proto": 17, "sport": 1, "dport": 2, "flags": None, "heads": None},
                                     {"dataset": "x", "session_id": "s", "file": "f", "flow_id": "x", "label": "call",
                                      "app": "a", "vpn": 0}))
    assert set(cols) <= set(T.feature_columns(T.prepare(vn), strong=False)) | set(F.TCPFLAG_COLS)
