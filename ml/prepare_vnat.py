"""Convert VNAT_Dataframe_release_1.h5 into VeriQoS feature rows.

Usage:  python prepare_vnat.py --h5 <path>/VNAT_Dataframe_release_1.h5 --out features/vnat.parquet

Label mapping (from the capture file name, as the VNAT page says to):
    youtube, netflix, vimeo     -> streaming
    voip (Zoiper)               -> call
    skype-chat, ssh, rdp        -> interactive
    scp, sftp, rsync            -> bulk

Label cleaning: each capture also holds background traffic (DNS, DHCP, ICMP,
Windows domain/SMB/LDAP/Kerberos chatter in the chat captures). Labelling those
by file name would be wrong, so only the app's own connections are kept:
    streaming apps : TCP via the lab proxy port 3128
    ssh/scp/sftp/rsync : TCP port 22
    rdp            : port 3389 (TCP or UDP)
    voip           : UDP, excluding DNS/DHCP/NTP/mDNS/NetBIOS/SSDP/LLMNR
    skype-chat     : port 443 or 5061 (SIP-TLS) or UDP 3478-3481
    VPN captures   : TCP/UDP flows on non-service-noise ports (the tunnel)
These ports are used ONLY to clean labels; they are never model features.
Flows with < MIN_PKTS packets are dropped and counted.
"""
from __future__ import annotations

import argparse
import os
import re
from collections import Counter

import numpy as np
import pandas as pd
from tqdm import tqdm

import features as F

APP2CLASS = {"youtube": "streaming", "netflix": "streaming", "vimeo": "streaming",
             "voip": "call", "skype-chat": "interactive", "ssh": "interactive", "rdp": "interactive",
             "scp": "bulk", "sftp": "bulk", "rsync": "bulk"}
NOISE_PORTS = {53, 67, 68, 123, 137, 138, 139, 1900, 5353, 5355}
FNAME = re.compile(r"^(non)?vpn_([a-z\-]+?)_(?:long_|new)?capture_?\d+\.pcap$")


def keep(app: str, vpn: bool, proto: int, sp: int, dp: int) -> bool:
    ports = {sp, dp}
    if proto not in (6, 17) or ports & NOISE_PORTS:
        return False
    if vpn:
        return True
    if app in ("youtube", "netflix", "vimeo"):
        return proto == 6 and 3128 in ports
    if app in ("ssh", "scp", "sftp", "rsync"):
        return proto == 6 and 22 in ports
    if app == "rdp":
        return 3389 in ports
    if app == "voip":
        return proto == 17
    if app == "skype-chat":
        return bool(ports & {443, 5061}) or (proto == 17 and bool(ports & set(range(3478, 3482))))
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--h5", required=True)
    ap.add_argument("--out", default="features/vnat.parquet")
    ap.add_argument("--gateway-out", help="also write <prefix>_steps.parquet and <prefix>_halves.parquet: the "
                                          "2-second gateway steps of every kept flow (see gateway_windows.py)")
    args = ap.parse_args()
    gw_steps, gw_halves = [], []
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)

    df = pd.read_hdf(args.h5)
    stats = Counter()
    rows = []
    for i, r in enumerate(tqdm(df.itertuples(index=False), total=len(df), desc="VNAT flows")):
        m = FNAME.match(r.file_names)
        if not m:
            stats["bad_filename"] += 1
            continue
        vpn, app = m.group(1) is None, m.group(2)
        src, sp, dst, dp, proto = r.connection
        if app not in APP2CLASS:
            stats[f"unmapped_app:{app}"] += 1
            continue
        if not keep(app, vpn, int(proto), int(sp), int(dp)):
            stats["dropped_background"] += 1
            continue
        if len(r.sizes) < F.MIN_PKTS:
            stats["dropped_short(<5 pkts)"] += 1
            continue
        d = np.asarray(r.directions)
        flow = {"ts": np.asarray(r.timestamps, dtype=float), "size": np.asarray(r.sizes),
                "dirn": np.where(d == d[0], 1, -1),           # +1 = same direction as first packet
                "proto": int(proto), "sport": int(sp), "dport": int(dp),
                "flags": None, "heads": None}                   # VNAT dataframe has no flags/payload
        meta = {"dataset": "vnat", "session_id": f"vnat:{r.file_names}", "file": r.file_names,
                "flow_id": f"vnat:{i}", "label": APP2CLASS[app], "app": app, "vpn": int(vpn)}
        out = F.segment_rows(flow, meta)
        if args.gateway_out:
            import gateway_windows as G
            st_, h_ = G.flatten(G.steps_for_flow(flow["ts"], flow["size"], flow["dirn"], int(proto)),
                                {"dataset": "vnat", "session_id": meta["session_id"], "flow_id": meta["flow_id"],
                                 "label": meta["label"], "app": app, "vpn": int(vpn)})
            gw_steps.extend(st_)
            gw_halves.extend(h_)
        stats["kept_flows"] += 1
        stats[f"kept_flows:{'vpn' if vpn else 'nonvpn'}:{APP2CLASS[app]}"] += 1
        rows.extend(out)

    res = pd.DataFrame(rows)
    res.to_parquet(args.out, index=False)
    if args.gateway_out:
        pd.DataFrame(gw_steps).to_parquet(args.gateway_out + "_steps.parquet", index=False)
        pd.DataFrame(gw_halves).to_parquet(args.gateway_out + "_halves.parquet", index=False)
        print(f"gateway steps: {len(gw_steps)}, halves: {len(gw_halves)} -> {args.gateway_out}_*.parquet")
    print("\nFlow accounting:")
    for k, v in sorted(stats.items()):
        print(f"  {k:<40} {v}")
    print(f"\nrows written: {len(res)} -> {args.out}")
    print(res.groupby(["vpn", "label"]).agg(sessions=("session_id", "nunique"),
                                            flows=("flow_id", "nunique"), rows=("window", "size")))


if __name__ == "__main__":
    main()
