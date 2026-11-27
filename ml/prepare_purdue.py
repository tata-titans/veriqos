"""Convert the Purdue VCA dataset (PAM 2026) into VeriQoS feature rows.

Usage:
    python ml/prepare_purdue.py --src ~/Downloads/pam2026.zip --out features/purdue.parquet
    python ml/prepare_purdue.py --src <unzipped>/pam2026      --out features/purdue.parquet

--src may be the zip itself (read in place, nothing is extracted) or the
unzipped folder. Nothing inside the dataset is ever executed; only the CSVs are
parsed.

Dataset layout (from the dataset page):
    <App>/<Scenario>/<Trace>/{inbound,outbound}_traffic_buffer_{in,out}.csv, *.log, qoe.csv
One <Trace> folder = one call = one session. There are no PCAPs: each CSV row is
one packet with time, 5-tuple, `size` and RTP header fields.

What we use, and why
  * Capture points: the uplink as the client sent it (outbound_traffic_buffer_in)
    and the downlink before the emulated bottleneck queue (inbound_traffic_buffer_in).
    That is what a home gateway sees before its own shaping. The after-queue
    downlink file (inbound_..._out) has app-specific timestamp batching (many
    exactly-zero gaps for Teams and Webex only), which a model could use to
    recognise the app, and it is missing in some sessions, so it is never read.
  * Packet size: `size` is the Ethernet frame length (TCP pure ACKs appear as 60/66
    bytes, the largest packet is 1514). Features need the IP total length, so
    ip_len = size - 14. Frames of 60 bytes are padded to the Ethernet minimum:
    an IPv4 TCP one becomes 40 (a pure ACK), an IPv4 UDP one 46 (upper bound;
    counted). IPv6 frames are never padded (IPv6 header alone is 40 bytes).
  * Direction: +1 = sent by the device the flow belongs to (the VCA client for
    call flows; the downloading host for background downloads), -1 = received.
  * Client: the one address inside CLIENT_NETS that sends on the uplink. If there
    is none, or more than one, the session is skipped and reported.

Labels (ports and addresses are used ONLY here, to clean labels; never as features)
  * call  : the client's media flows = UDP, >= MIN_EACH_WAY packets in each direction,
            lasting >= MEDIA_DUR_FRAC of the call, averaging >= MEDIA_MIN_PPS packets/s.
            Keepalive / connectivity-check flows run at <= ~5 pkt/s and STUN probes are
            short or one-way, so they fail the rule and are dropped. The client's TCP
            flows (HTTPS signalling, web) and ICMP are dropped.
  * bulk  : background TCP downloads to the background hosts (BG_NETS) carrying
            >= BULK_MIN_BYTES downstream (the TCPBackground file downloads).
  * dropped: background UDP (constant-rate filler: fits none of our classes),
            small background TCP, anything else.
Flows with < MIN_PKTS packets are dropped and counted.

Rows: features.segment_rows() with session_id = "purdue:<App>/<Scenario>/<Trace>",
dataset="purdue", app=<zoom|meet|teams|webex>, vpn=0, plus a string column
`scenario` (non-numeric, so it can never become a feature).
"""
from __future__ import annotations

import argparse
import io
import ipaddress
import os
import re
import sys
import zipfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import features as F  # noqa: E402

APPS = {"Zoom": "zoom", "GoogleMeet": "meet", "MicrosoftTeams": "teams", "CiscoWebex": "webex"}
SCENARIOS = {"ConstantBandwidth", "ChangeBandwidth", "TCPBackground", "UDPBackground"}
UP_FILE = "outbound_traffic_buffer_in.csv"
DN_FILE = "inbound_traffic_buffer_in.csv"
COLS = ["time", "src", "dst", "src_port", "dst_port", "protocol", "size"]
CLIENT_NETS = [ipaddress.ip_network("10.10.7.0/24")]
BG_NETS = [ipaddress.ip_network("10.10.5.0/24"), ipaddress.ip_network("10.10.6.0/24")]

ETH_HDR = 14
ETH_MIN_FRAME = 60
MIN_EACH_WAY = 5
MEDIA_DUR_FRAC = 0.5
MEDIA_MIN_PPS = 20.0
BULK_MIN_BYTES = 500_000
TS_MAX_DEV = 3600.0     # s; a packet this far from the session's median time is a bad timestamp
# e.g. zoomTCPBackground_5_1024_cubic_1MB_3; Zoom's bandwidth-change traces are named zoomBandwidthChange_...
TRACE_RE = re.compile(r"^[A-Za-z]+_[0-9A-Za-z.\-]+(_[0-9A-Za-z.\-]+)*$")


# --------------------------------------------------------------------------
# Source access (zip or folder)
# --------------------------------------------------------------------------
class Source:
    def __init__(self, path: str):
        self.path = path
        self.zip = zipfile.ZipFile(path) if zipfile.is_zipfile(path) else None

    def names(self) -> list[str]:
        if self.zip is not None:
            return [n for n in self.zip.namelist() if not n.endswith("/")]
        out = []
        for root, _, files in os.walk(self.path):
            for f in files:
                out.append(os.path.relpath(os.path.join(root, f), self.path).replace(os.sep, "/"))
        return out

    def open(self, name: str):
        if self.zip is not None:
            return io.BytesIO(self.zip.read(name))
        full = os.path.join(self.path, name)
        if not os.path.isfile(full):
            raise KeyError(name)
        return open(full, "rb")


def find_sessions(names: list[str]) -> tuple[list[tuple], Counter]:
    """Group files into session folders. Returns ([(App, Scenario, Trace, folder)], skipped)."""
    folders = sorted({n.rsplit("/", 1)[0] for n in names if n.endswith(".csv") and "/" in n})
    sessions, skipped = [], Counter()
    for folder in folders:
        parts = folder.split("/")
        if len(parts) < 3:
            continue                                   # top-level files (ip_company_map.csv)
        app, scen, trace = parts[-3], parts[-2], parts[-1]
        if app not in APPS or scen not in SCENARIOS or not TRACE_RE.match(trace):
            skipped["session_bad_name"] += 1
            continue
        sessions.append((app, scen, trace, folder))
    return sessions, skipped


# --------------------------------------------------------------------------
# Packet cleaning
# --------------------------------------------------------------------------
def in_nets(ip: str, nets) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(a in n for n in nets)


def ip_length(size: np.ndarray, proto: np.ndarray, v6: np.ndarray) -> tuple[np.ndarray, int]:
    """Ethernet frame length -> IP total length. Returns (ip_len, n_padded_frames)."""
    size = size.astype(np.int64)
    ip = size - ETH_HDR
    pad = (size <= ETH_MIN_FRAME) & ~v6
    ip = np.where(pad & (proto == 6), 40, ip)
    ip = np.where(pad & (proto != 6), ETH_MIN_FRAME - ETH_HDR, ip)
    return ip, int(pad.sum())


def read_csv(src: Source, name: str) -> pd.DataFrame:
    with src.open(name) as fh:
        df = pd.read_csv(fh)
    missing = [c for c in COLS if c not in df.columns]
    if missing:
        raise ValueError(f"missing columns {missing}")
    return df


def clean(df: pd.DataFrame, stats: Counter) -> pd.DataFrame:
    n0 = len(df)
    df = df.dropna(subset=COLS)
    for c in ("time", "src_port", "dst_port", "protocol", "size"):
        df = df[pd.to_numeric(df[c], errors="coerce").notna()]
    df = df.astype({"time": float, "src_port": int, "dst_port": int, "protocol": int, "size": int})
    df = df.assign(src=df["src"].astype(str), dst=df["dst"].astype(str))
    stats["pkts_bad_row"] += n0 - len(df)
    n1 = len(df)
    df = df.drop_duplicates()                          # exact duplicates, all columns incl. RTP fields
    stats["pkts_duplicate"] += n1 - len(df)
    if len(df):
        med = df["time"].median()
        ok = (df["time"] - med).abs() <= TS_MAX_DEV
        stats["pkts_bad_timestamp"] += int((~ok).sum())
        df = df[ok]
    return df


# --------------------------------------------------------------------------
# One session
# --------------------------------------------------------------------------
def _flows(pk: pd.DataFrame):
    """Group packets by (local ip, local port, remote ip, remote port, proto)."""
    for key, g in pk.groupby(["local", "lport", "remote", "rport", "protocol"], sort=False):
        g = g.sort_values("time", kind="stable")
        yield key, g


def label_client_flow(proto, n_up, n_dn, dur, call_dur, pkts) -> str:
    if proto == 6:
        return "drop:client_tcp(signalling/web)"
    if proto != 17:
        return "drop:client_other_proto"
    if n_up < MIN_EACH_WAY or n_dn < MIN_EACH_WAY:
        return "drop:client_udp_oneway_or_probe"
    if call_dur <= 0 or dur < MEDIA_DUR_FRAC * call_dur:
        return "drop:client_udp_short"
    if pkts / max(dur, 1e-3) < MEDIA_MIN_PPS:
        return "drop:client_udp_keepalive(<20pps)"
    return "call"


def label_bg_flow(proto, bytes_dn) -> str:
    if proto == 17:
        return "drop:bg_udp(constant-rate filler)"
    if proto != 6:
        return "drop:bg_other_proto"
    if bytes_dn < BULK_MIN_BYTES:
        return "drop:bg_tcp_small"
    return "bulk"


def process_session(args) -> tuple[list[dict], Counter, str, tuple]:
    src_path, (app, scen, trace, folder) = args[:2]
    gateway = len(args) > 2 and args[2]
    hook = args[3] if len(args) > 3 else None      # optional fn(meta, flow) run on every kept flow
    hooked = []
    src = Source(src_path)
    stats = Counter()
    gw_steps, gw_halves = [], []
    sid = f"purdue:{app}/{scen}/{trace}"
    try:
        up = read_csv(src, f"{folder}/{UP_FILE}")
        dn = read_csv(src, f"{folder}/{DN_FILE}")
    except KeyError:
        stats["session_missing_file"] += 1
        return [], stats, app, ([], []), []
    except Exception:  # noqa: BLE001  corrupt / truncated / unreadable CSV
        stats["session_corrupt_file"] += 1
        return [], stats, app, ([], []), []
    up, dn = clean(up, stats), clean(dn, stats)
    if len(up) + len(dn) == 0:
        stats["session_empty"] += 1
        return [], stats, app, ([], []), []

    clients = sorted({ip for ip in up["src"].unique() if in_nets(ip, CLIENT_NETS)})
    if not clients and any(in_nets(ip, CLIENT_NETS) for ip in dn["dst"].unique()):
        # seen in some sessions: the uplink file is a byte-for-byte copy of the downlink file
        stats["session_uplink_missing"] += 1
        return [], stats, app, ([], []), []
    if len(clients) != 1:
        stats["session_client_ip_unknown"] += 1
        return [], stats, app, ([], []), []
    cli = clients[0]

    pk = pd.concat([up, dn], ignore_index=True)
    v6 = pk["src"].str.contains(":", regex=False).to_numpy()
    pk["iplen"], npad = ip_length(pk["size"].to_numpy(), pk["protocol"].to_numpy(), v6)
    stats["pkts_padded_60B_frame"] += npad

    # assign each packet to the local device it belongs to
    is_cli_up, is_cli_dn = (pk["src"] == cli).to_numpy(), (pk["dst"] == cli).to_numpy()
    is_bg = {ip: in_nets(ip, BG_NETS) for ip in set(pk["src"]) | set(pk["dst"])}
    bg_src, bg_dst = pk["src"].map(is_bg).to_numpy(bool), pk["dst"].map(is_bg).to_numpy(bool)
    dirn = np.zeros(len(pk), int)
    dirn[is_cli_up | (bg_src & ~is_cli_dn)] = 1
    dirn[is_cli_dn | (bg_dst & ~is_cli_up)] = -1
    stats["pkts_unassigned"] += int((dirn == 0).sum())
    pk["dirn"] = dirn
    pk = pk[dirn != 0]
    upm = pk["dirn"].to_numpy() > 0
    pk = pk.assign(local=np.where(upm, pk["src"], pk["dst"]), remote=np.where(upm, pk["dst"], pk["src"]),
                   lport=np.where(upm, pk["src_port"], pk["dst_port"]),
                   rport=np.where(upm, pk["dst_port"], pk["src_port"]))

    cp = pk[pk["local"] == cli]
    call_dur = float(cp["time"].max() - cp["time"].min()) if len(cp) > 1 else 0.0

    rows = []
    for i, ((local, lport, remote, rport, proto), g) in enumerate(_flows(pk)):
        d = g["dirn"].to_numpy()
        ts = g["time"].to_numpy()
        n_up, n_dn = int((d > 0).sum()), int((d < 0).sum())
        dur = float(ts[-1] - ts[0]) if len(ts) > 1 else 0.0
        if local == cli:
            lab = label_client_flow(int(proto), n_up, n_dn, dur, call_dur, len(ts))
        else:
            lab = label_bg_flow(int(proto), int(g["iplen"].to_numpy()[d < 0].sum()))
        if lab.startswith("drop:"):
            stats[f"flow_{lab}"] += 1
            continue
        if len(ts) < F.MIN_PKTS:
            stats["flow_drop:short(<5 pkts)"] += 1
            continue
        flow = {"ts": ts, "size": g["iplen"].to_numpy(), "dirn": d, "proto": int(proto),
                "sport": int(lport), "dport": int(rport), "flags": None, "heads": None}
        meta = {"dataset": "purdue", "session_id": sid, "file": f"{app}/{scen}/{trace}",
                "flow_id": f"{sid}:{i}", "label": lab, "app": APPS[app], "vpn": 0, "scenario": scen}
        out = F.segment_rows(flow, meta)
        stats[f"flow_kept:{lab}"] += 1
        rows.extend(out)
        if hook is not None:
            hooked.append(hook(meta, flow))
        if gateway:
            import gateway_windows as G
            st_, h_ = G.flatten(G.steps_for_flow(ts, flow["size"], d, int(proto)),
                                {k: meta[k] for k in ("dataset", "session_id", "flow_id", "label", "app", "scenario")})
            gw_steps.extend(st_)
            gw_halves.extend(h_)
    stats["session_ok"] += 1
    if call_dur < 1.0:
        stats["session_call_under_1s"] += 1
    if not any(r["label"] == "call" for r in rows):
        stats["session_no_call_flow"] += 1
    return rows, stats, app, (gw_steps, gw_halves), hooked


def convert(src_path: str, workers: int = 8, limit: int | None = None, gateway: bool = False):
    """-> (rows, per_app accounting) or, with gateway=True, (rows, per_app, gw_steps, gw_halves)
    where gw_* are the 2-second gateway steps of every kept flow (see gateway_windows.py)."""
    src = Source(src_path)
    sessions, skipped = find_sessions(src.names())
    if limit:
        sessions = sessions[:limit]
    per_app = {a: Counter() for a in list(APPS.values()) + ["(bad name)"]}
    per_app["(bad name)"].update(skipped)
    rows, gs, gh = [], [], []
    jobs = [(src_path, s, gateway) for s in sessions]

    def take(res):
        r, st, app, (a, b) = res[:4]
        rows.extend(r)
        per_app[APPS[app]].update(st)
        gs.extend(a)
        gh.extend(b)

    if workers > 1 and len(jobs) > 1:
        with ProcessPoolExecutor(workers) as ex:
            for res in ex.map(process_session, jobs, chunksize=4):
                take(res)
    else:
        for j in jobs:
            take(process_session(j))
    if gateway:
        return pd.DataFrame(rows), per_app, pd.DataFrame(gs), pd.DataFrame(gh)
    return pd.DataFrame(rows), per_app


def accounting_table(per_app: dict) -> pd.DataFrame:
    t = pd.DataFrame(per_app).fillna(0).astype(int)
    t = t.loc[:, (t != 0).any(axis=0)]
    t["total"] = t.sum(axis=1)
    return t.sort_index()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True, help="pam2026.zip or the unzipped pam2026 folder")
    ap.add_argument("--out", default="features/purdue.parquet")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, help="first N sessions only (smoke test)")
    ap.add_argument("--gateway-out", help="also write <prefix>_steps.parquet and <prefix>_halves.parquet: the "
                                          "2-second gateway steps of every kept flow, to compare with the rules")
    args = ap.parse_args()
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)

    out = convert(os.path.expanduser(args.src), args.workers, args.limit, gateway=bool(args.gateway_out))
    res, per_app = out[:2]
    if args.gateway_out:
        out[2].to_parquet(args.gateway_out + "_steps.parquet", index=False)
        out[3].to_parquet(args.gateway_out + "_halves.parquet", index=False)
        print(f"gateway steps: {len(out[2])} -> {args.gateway_out}_steps.parquet; "
              f"halves: {len(out[3])} -> {args.gateway_out}_halves.parquet")
    pd.set_option("display.width", 250)
    pd.set_option("display.max_rows", 200)
    print("\nAccounting (sessions, flows and packets) per app:")
    print(accounting_table(per_app).to_string())
    if res.empty:
        print("\nno rows produced")
        return
    res.to_parquet(args.out, index=False)
    print(f"\nrows written: {len(res)} -> {args.out}")
    print(res.groupby(["app", "label"]).agg(sessions=("session_id", "nunique"), flows=("flow_id", "nunique"),
                                            rows=("window", "size")).to_string())
    print(res[res["window"] == "t1"].groupby(["app", "label"]).size().rename("t1_windows").to_string())


if __name__ == "__main__":
    main()
