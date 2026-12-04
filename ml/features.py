"""Header-only per-flow feature extraction for VeriQoS.

A flow is described by per-packet arrays only:
    ts    - packet timestamps (seconds)
    size  - packet sizes (bytes)
    dirn  - +1 = initiator -> responder ("up"), -1 = responder -> initiator ("down")
plus flow-level metadata (protocol, ports) and, optionally, TCP flags and the
first <= 12 bytes of each UDP payload (used only for the boolean "strong header
signal" checks, then thrown away).

No IP addresses, payload bytes, SNI or DNS names ever become features. Ports
are kept in separate meta columns used only by the port baseline and the
known-call-port flag.

Two kinds of windows:
    "n10" / "n20" / "n50"  - first N packets of the flow
    "t1"  / "t3"  / "t5"   - packets in the first T seconds of the flow
A window is emitted only if it has at least MIN_PKTS packets.

Front-ends:
    flows_from_pcap(path)        - dpkt PCAP reader (ISCX, own recordings)
    extract_rows(flow, ...)      - one flow dict -> list of feature rows
"""
from __future__ import annotations

import socket
import struct
from collections import defaultdict

import numpy as np

MIN_PKTS = 5
N_WINDOWS = (10, 20, 50)
T_WINDOWS = (1.0, 3.0, 5.0)
IDLE_GAP = 0.1          # s; a gap longer than this ends a burst ("on" period)
LARGE_PKT = 1200        # bytes; "full-size" packet
SMALL_PKT = 200         # bytes; "small" packet
MAX_PKTS_KEPT = 1000    # per flow; enough for every window above

CALL_UDP_PORTS = {3478} | set(range(19302, 19310)) | set(range(8801, 8811))
STUN_COOKIE = 0x2112A442

# Columns that are NOT model features (metadata / port-baseline only)
META_COLS = ["dataset", "session_id", "file", "flow_id", "window", "label",
             "app", "sport", "dport", "n_flow_pkts", "segment", "vpn",
             # own recordings (prepare_own.py): text columns for splits by day / device, never features
             "day", "device", "condition", "activity", "recording", "split"]
SEG_STEP = 30.0     # s; long flows are also sampled at later starting points ...
MAX_SEGS = 20       # ... at most this many per flow, spread evenly over the flow
# Feature groups so experiments can switch them on/off
STRONG_COLS = ["sig_stun", "sig_rtp", "sig_call_port"]
TCPFLAG_COLS = ["tcp_syn", "tcp_fin", "tcp_rst", "tcp_psh", "tcp_ack_only"]


# --------------------------------------------------------------------------
# Feature maths
# --------------------------------------------------------------------------
def _size_stats(x: np.ndarray, p: str) -> dict:
    if len(x) == 0:
        return {f"{p}_size_{k}": 0.0 for k in
                ("mean", "std", "min", "max", "p25", "p50", "p75", "frac_large", "frac_small")}
    q25, q50, q75 = np.percentile(x, [25, 50, 75])
    return {
        f"{p}_size_mean": x.mean(), f"{p}_size_std": x.std(),
        f"{p}_size_min": x.min(), f"{p}_size_max": x.max(),
        f"{p}_size_p25": q25, f"{p}_size_p50": q50, f"{p}_size_p75": q75,
        f"{p}_size_frac_large": (x >= LARGE_PKT).mean(),
        f"{p}_size_frac_small": (x <= SMALL_PKT).mean(),
    }


def _iat_stats(t: np.ndarray, p: str) -> dict:
    out = {f"{p}_iat_{k}": 0.0 for k in ("mean", "std", "cv", "max", "frac_10_40ms")}
    if len(t) < 2:
        return out
    g = np.diff(t)
    m = g.mean()
    out.update({
        f"{p}_iat_mean": m, f"{p}_iat_std": g.std(),
        f"{p}_iat_cv": g.std() / m if m > 0 else 0.0,
        f"{p}_iat_max": g.max(),
        # share of gaps that look like an audio/video frame clock (10-40 ms)
        f"{p}_iat_frac_10_40ms": ((g >= 0.010) & (g <= 0.040)).mean(),
    })
    return out


def window_features(ts, size, dirn, proto: int, flags=None, sig=None) -> dict:
    """Features for one window. Arrays are already cut to the window."""
    ts = np.asarray(ts, dtype=float)
    size = np.asarray(size, dtype=float)
    dirn = np.asarray(dirn)
    up, dn = dirn > 0, dirn < 0
    dur = float(ts[-1] - ts[0]) if len(ts) > 1 else 0.0
    rate_dur = max(dur, 1e-3)
    b_up, b_dn = size[up].sum(), size[dn].sum()

    f = {"proto_udp": 1.0 if proto == 17 else 0.0, "duration": dur,
         "pkts": float(len(ts)), "pkts_up": float(up.sum()), "pkts_dn": float(dn.sum()),
         "bytes_up": b_up, "bytes_dn": b_dn,
         "pkt_rate": len(ts) / rate_dur, "byte_rate": size.sum() / rate_dur,
         "byte_rate_up": b_up / rate_dur, "byte_rate_dn": b_dn / rate_dur,
         "up_byte_frac": b_up / max(b_up + b_dn, 1.0),
         "up_pkt_frac": up.mean(),
         # how often the direction flips: high for calls/interactive, low for bulk
         "dir_change_frac": (np.diff(dirn) != 0).mean() if len(dirn) > 1 else 0.0}
    f.update(_size_stats(size, "all"))
    f.update(_size_stats(size[up], "up"))
    f.update(_size_stats(size[dn], "dn"))
    f.update(_iat_stats(ts, "all"))
    f.update(_iat_stats(ts[up], "up"))
    f.update(_iat_stats(ts[dn], "dn"))

    # burstiness: on/off periods separated by idle gaps
    gaps = np.diff(ts) if len(ts) > 1 else np.zeros(0)
    idle = gaps[gaps > IDLE_GAP]
    f.update({"n_bursts": float(len(idle) + 1),
              "idle_count": float(len(idle)),
              "idle_mean": idle.mean() if len(idle) else 0.0,
              "idle_max": idle.max() if len(idle) else 0.0,
              "idle_frac": idle.sum() / rate_dur if len(idle) else 0.0})

    # TCP flags (NaN when the source has no flags, e.g. VNAT dataframe)
    if flags is not None and proto == 6:
        fl = np.asarray(flags, dtype=np.int64)
        f.update({"tcp_syn": float(((fl & 0x02) > 0).sum()), "tcp_fin": float(((fl & 0x01) > 0).sum()),
                  "tcp_rst": float(((fl & 0x04) > 0).sum()), "tcp_psh": float(((fl & 0x08) > 0).sum()),
                  "tcp_ack_only": float((fl == 0x10).sum())})
    else:
        f.update({c: (0.0 if flags is not None else np.nan) for c in TCPFLAG_COLS})

    if sig is not None:
        f.update(sig)
    return f


def strong_signals(heads: list[bytes] | None, proto: int, sport: int, dport: int) -> dict:
    """Boolean header signals. `heads` = first <=12 bytes of each UDP payload
    (None if the source has no payload bytes at all -> NaN)."""
    port_flag = float(proto == 17 and (sport in CALL_UDP_PORTS or dport in CALL_UDP_PORTS))
    if heads is None:
        return {"sig_stun": np.nan, "sig_rtp": np.nan, "sig_call_port": port_flag}
    stun = any(len(h) >= 8 and struct.unpack("!I", h[4:8])[0] == STUN_COOKIE for h in heads)
    # RTP: version bits == 2, seq increases by 1 and SSRC stable on consecutive packets
    rtp_hits = 0
    last = {}
    for h in heads:
        if len(h) < 12 or (h[0] >> 6) != 2 or 192 <= h[1] <= 223:   # 192-223 = RTCP
            continue
        seq, ssrc = struct.unpack("!H", h[2:4])[0], struct.unpack("!I", h[8:12])[0]
        if ssrc in last and (seq - last[ssrc]) % 65536 == 1:
            rtp_hits += 1
        last[ssrc] = seq
    return {"sig_stun": float(stun and proto == 17), "sig_rtp": float(rtp_hits >= 3),
            "sig_call_port": port_flag}


def extract_rows(flow: dict, meta: dict, windows=None) -> list[dict]:
    """flow = {ts, size, dirn, proto, sport, dport, [flags], [heads]}.
    Returns one row per window that has >= MIN_PKTS packets."""
    ts = np.asarray(flow["ts"], dtype=float)
    order = np.argsort(ts, kind="stable")
    ts = ts[order] - ts[order][0]
    size = np.asarray(flow["size"])[order]
    dirn = np.asarray(flow["dirn"])[order]
    flags = np.asarray(flow["flags"])[order] if flow.get("flags") is not None else None
    heads = flow.get("heads")
    heads = [heads[i] for i in order] if heads is not None else None
    proto, sp, dp = int(flow["proto"]), int(flow["sport"]), int(flow["dport"])

    rows = []
    wins = windows or ([f"n{n}" for n in N_WINDOWS] + [f"t{t:g}" for t in T_WINDOWS])
    for w in wins:
        if w.startswith("n"):
            k = min(int(w[1:]), len(ts))
            if int(w[1:]) > len(ts):       # flow shorter than N: no row for this window
                continue
        else:
            k = int(np.searchsorted(ts, float(w[1:]), side="right"))
        if k < MIN_PKTS:
            continue
        hk = heads[:k] if heads is not None else None
        sig = strong_signals(hk, proto, sp, dp)
        row = dict(meta)
        row.update({"window": w, "sport": sp, "dport": dp, "n_flow_pkts": len(ts)})
        row.update(window_features(ts[:k], size[:k], dirn[:k], proto,
                                   flags[:k] if flags is not None else None, sig))
        rows.append(row)
    return rows


# --------------------------------------------------------------------------
# PCAP front-end (ISCX PCAPs and our own gateway recordings)
# --------------------------------------------------------------------------
def flows_from_pcap(path: str, max_pkts: int = MAX_PKTS_KEPT):
    """Yield bidirectional flows from a PCAP/PCAPNG, keyed by 5-tuple.
    Reads at most 12 bytes of UDP payload per packet; never stores payload."""
    import dpkt

    flows = {}
    with open(path, "rb") as fh:
        try:
            reader = dpkt.pcap.Reader(fh)
        except ValueError:
            fh.seek(0)
            reader = dpkt.pcapng.Reader(fh)
        link = reader.datalink()
        for ts, buf in reader:
            try:
                if link == dpkt.pcap.DLT_EN10MB:
                    l3 = dpkt.ethernet.Ethernet(buf).data
                elif link in (dpkt.pcap.DLT_LINUX_SLL, 113):
                    l3 = dpkt.sll.SLL(buf).data
                elif link in (dpkt.pcap.DLT_RAW, 101, 12, 14):
                    l3 = dpkt.ip.IP(buf) if (buf[0] >> 4) == 4 else dpkt.ip6.IP6(buf)
                else:
                    continue
            except (dpkt.UnpackError, IndexError, struct.error):
                continue
            if isinstance(l3, dpkt.ip.IP):
                src, dst, plen = socket.inet_ntop(socket.AF_INET, l3.src), socket.inet_ntop(socket.AF_INET, l3.dst), l3.len
            elif isinstance(l3, dpkt.ip6.IP6):
                src, dst, plen = socket.inet_ntop(socket.AF_INET6, l3.src), socket.inet_ntop(socket.AF_INET6, l3.dst), l3.plen + 40
            else:
                continue
            l4 = l3.data
            if isinstance(l4, dpkt.tcp.TCP):
                proto, fl, head = 6, l4.flags, None
            elif isinstance(l4, dpkt.udp.UDP):
                proto, fl = 17, 0
                head = bytes(l4.data[:12]) if isinstance(l4.data, (bytes, bytearray)) else b""
                if l4.sport in (53, 5353, 67, 68, 137, 138, 1900) or l4.dport in (53, 5353, 67, 68, 137, 138, 1900):
                    continue   # DNS/DHCP/NetBIOS/SSDP noise, not application traffic
            else:
                continue
            a, b = (src, l4.sport), (dst, l4.dport)
            key = (min(a, b), max(a, b), proto)
            f = flows.get(key)
            if f is None:
                f = flows[key] = {"init": a, "ts": [], "size": [], "dirn": [], "flags": [], "heads": [],
                                  "proto": proto, "sport": l4.sport, "dport": l4.dport}
            if len(f["ts"]) >= max_pkts:
                continue
            f["ts"].append(ts); f["size"].append(plen)
            f["dirn"].append(1 if a == f["init"] else -1)
            f["flags"].append(fl); f["heads"].append(head)
    for key, f in flows.items():
        if f["proto"] != 6:
            f["flags"] = None
        if f["proto"] != 17:            # TCP: signals are simply "absent" (0), not unknown
            f["heads"] = [b""] * len(f["ts"])
        yield key, f


def segment_rows(flow: dict, meta: dict) -> list[dict]:
    """Windows from the flow start (segment 0) and, for long flows, from up to
    MAX_SEGS-1 later starting points spread evenly over the flow. A gateway often
    meets a flow mid-stream, so later segments are realistic extra examples.
    All segments keep the flow's session_id, so they never cross a split."""
    ts = np.asarray(flow["ts"], dtype=float)
    order = np.argsort(ts, kind="stable")
    ts = ts[order]
    dur = ts[-1] - ts[0]
    n_seg = int(min(MAX_SEGS, dur // SEG_STEP + 1))
    starts = np.linspace(0.0, max(dur - max(T_WINDOWS), 0.0), n_seg) if n_seg > 1 else np.zeros(1)
    max_n = max(N_WINDOWS)
    rows = []
    pick = lambda a, sl: None if a is None else (
        [a[j] for j in order[sl]] if isinstance(a, list) else np.asarray(a)[order][sl])
    for k, s in enumerate(starts):
        i0 = int(np.searchsorted(ts, ts[0] + s))
        i1 = max(i0 + max_n, int(np.searchsorted(ts, ts[0] + s + max(T_WINDOWS), side="right")))
        sl = slice(i0, min(i1, len(ts)))
        if sl.stop - sl.start < MIN_PKTS:
            continue
        sub = {"ts": ts[sl], "size": pick(flow["size"], sl), "dirn": pick(flow["dirn"], sl),
               "flags": pick(flow.get("flags"), sl), "heads": pick(flow.get("heads"), sl),
               "proto": flow["proto"], "sport": flow["sport"], "dport": flow["dport"]}
        for r in extract_rows(sub, dict(meta, segment=k)):
            r["n_flow_pkts"] = len(ts)
            rows.append(r)
    return rows


def pcap_to_rows(path: str, meta: dict) -> tuple[list[dict], int]:
    """All windows for all flows in a PCAP. Returns (rows, n_short_flows_dropped)."""
    rows, dropped = [], 0
    for i, (_, f) in enumerate(flows_from_pcap(path, max_pkts=10**7)):
        if len(f["ts"]) < MIN_PKTS:
            dropped += 1
            continue
        m = dict(meta, flow_id=f"{meta['session_id']}:{i}")
        rows.extend(segment_rows(f, m))
    return rows, dropped
