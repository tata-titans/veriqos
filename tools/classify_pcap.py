#!/usr/bin/env python3
"""Run VeriQoS's traffic detectors (rules and the shipped ML model) on a packet capture. No router, no root,
no extra libraries: Python 3 standard library only.

    python3 tools/classify_pcap.py capture.pcap                    # home = private addresses (10/8, 172.16/12, 192.168/16, fd00::/8)
    python3 tools/classify_pcap.py capture.pcapng --home 192.168.1.0/24 --min-pkts 50
    python3 tools/classify_pcap.py capture.pcap --model veriqos/models/own_gw.json.gz --json out.json

Capture on the machine itself, or on a router's LAN side, for example during a video call and a download:
    sudo tcpdump -i <interface> -s 96 -w capture.pcap        # -s 96: headers only, payload is not saved

Each flow is replayed second by second through the gateway's own detector code (veriqos/flowwatch.py), exactly as
the live gateway would see it, once with the rules and once with the ML model. For each flow it prints what each
detector called it most of the time and whether, and how soon, it would have put the flow in the priority lane
(a call or game seen with enough confidence in 2 detector steps in a row; the ML model's own gate is 0.90).

Only header fields are read: time, IP length, protocol, addresses and ports. Ports and addresses only keep flows
apart; they are never used to decide a label. Classic pcap and pcapng; Ethernet, Linux cooked (SLL/SLL2) and raw IP.
"""
import argparse, collections, ipaddress, json, os, struct, sys, tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "veriqos"))
import classifier as C        # noqa: E402
import flowwatch as FW        # noqa: E402
import ml_classifier as ML    # noqa: E402

PRIVATE = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fd00::/8"]
NOISE_PORTS = {53, 67, 68, 123, 137, 138, 1900, 5353, 5355}
REALTIME = ("interactive", "video_call")


# ---------------------------------------------------------------- reading the capture (headers only)
def _l3(link, buf):
    """-> bytes of the IP packet, or None."""
    if link == 1:                                      # Ethernet (with up to two VLAN tags)
        off, et = 12, None
        for _ in range(3):
            if len(buf) < off + 2:
                return None
            et = struct.unpack_from("!H", buf, off)[0]
            if et in (0x8100, 0x88A8):
                off += 4
                continue
            break
        return buf[off + 2:] if et in (0x0800, 0x86DD) else None
    if link == 113:                                    # Linux cooked v1
        return buf[16:] if len(buf) > 16 and struct.unpack_from("!H", buf, 14)[0] in (0x0800, 0x86DD) else None
    if link == 276:                                    # Linux cooked v2
        return buf[20:] if len(buf) > 20 and struct.unpack_from("!H", buf, 0)[0] in (0x0800, 0x86DD) else None
    if link in (101, 12, 14, 228, 229):                # raw IP
        return buf
    return None


def _ip(pkt):
    """-> (proto, src, sport, dst, dport, ip_length) or None."""
    if len(pkt) < 20:
        return None
    v = pkt[0] >> 4
    if v == 4:
        ihl = (pkt[0] & 15) * 4
        length, proto = struct.unpack_from("!H", pkt, 2)[0], pkt[9]
        src, dst, l4 = str(ipaddress.IPv4Address(pkt[12:16])), str(ipaddress.IPv4Address(pkt[16:20])), pkt[ihl:]
        if struct.unpack_from("!H", pkt, 6)[0] & 0x1FFF:      # a later fragment has no ports
            return None
    elif v == 6 and len(pkt) >= 40:
        length, proto = struct.unpack_from("!H", pkt, 4)[0] + 40, pkt[6]
        src, dst, l4 = str(ipaddress.IPv6Address(pkt[8:24])), str(ipaddress.IPv6Address(pkt[24:40])), pkt[40:]
    else:
        return None
    if proto not in (6, 17) or len(l4) < 4:
        return None
    sport, dport = struct.unpack_from("!HH", l4, 0)
    return ("tcp" if proto == 6 else "udp"), src, sport, dst, dport, length


def read_packets(path):
    """Yield (time, ip_packet_bytes) from a classic pcap or pcapng file."""
    with open(path, "rb") as fh:
        data = fh.read()
    magic = data[:4]
    if magic in (b"\xd4\xc3\xb2\xa1", b"\xa1\xb2\xc3\xd4", b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d"):
        e = "<" if magic in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1") else ">"
        nano = magic in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d")
        link = struct.unpack_from(e + "I", data, 20)[0] & 0x0FFFFFFF
        off = 24
        while off + 16 <= len(data):
            sec, frac, incl, _ = struct.unpack_from(e + "IIII", data, off)
            buf = data[off + 16: off + 16 + incl]
            off += 16 + incl
            p = _l3(link, buf)
            if p:
                yield sec + frac / (1e9 if nano else 1e6), p
        return
    if magic != b"\x0a\x0d\x0d\x0a":
        raise ValueError("not a pcap or pcapng file")
    off, e, links = 0, "<", []
    while off + 12 <= len(data):
        btype = struct.unpack_from("<I", data, off)[0]
        if btype == 0x0A0D0D0A:                                    # section header: byte order
            e = "<" if data[off + 8: off + 12] == b"\x4d\x3c\x2b\x1a" else ">"
            links = []
        btype, blen = struct.unpack_from(e + "II", data, off)
        if blen < 12:
            break
        body = data[off + 8: off + blen - 4]
        if btype == 1:                                             # interface description
            links.append((struct.unpack_from(e + "H", body, 0)[0], _tsres(body[8:], e)))
        elif btype == 6 and links:                                 # enhanced packet
            iface, hi, lo, incl = struct.unpack_from(e + "IIII", body, 0)
            link, res = links[iface] if iface < len(links) else links[0]
            p = _l3(link, body[20: 20 + incl])
            if p:
                yield ((hi << 32) | lo) * res, p
        off += blen


def _tsres(opts, e):
    """Timestamp unit of a pcapng interface (option if_tsresol), default microseconds."""
    i = 0
    while i + 4 <= len(opts):
        code, ln = struct.unpack_from(e + "HH", opts, i)
        if code == 0:
            break
        if code == 9 and ln >= 1:
            v = opts[i + 4]
            return 2.0 ** -(v & 0x7F) if v & 0x80 else 10.0 ** -v
        i += 4 + ln + (-ln % 4)
    return 1e-6


# ---------------------------------------------------------------- replay through the gateway's detector
def flows_from(path, home_nets):
    """-> {key: [(t, dir, length)]} with key = (proto, home, home_port, remote, remote_port)."""
    flows = collections.defaultdict(list)
    for t, pkt in read_packets(path):
        h = _ip(pkt)
        if not h:
            continue
        proto, src, sport, dst, dport, length = h
        if sport in NOISE_PORTS or dport in NOISE_PORTS:
            continue
        s_home, d_home = C.is_home(src, home_nets), C.is_home(dst, home_nets)
        if s_home == d_home:
            continue                                   # both local or both remote: not home <-> internet
        if s_home:
            key, d = (proto, src, sport, dst, dport), "up"
        else:
            key, d = (proto, dst, dport, src, sport), "down"
        flows[key].append((t, d, length))
    return flows


def replay(watch, key, pkts, home_nets):
    """-> dict: steps, label counts, first step protected (None = never)."""
    proto, home, hport, rem, rport = key
    pkts.sort()
    t_first = pkts[0][0]
    watch.flows = {}
    steps, labels, first_prot, last_end = 0, collections.Counter(), None, None
    by_step = collections.defaultdict(list)
    for t, d, ln in pkts:
        by_step[int((t - t_first) // C.WINDOW_S)].append((t - t_first, d, ln))
    for s in sorted(by_step):
        t0 = s * C.WINDOW_S
        if last_end is not None and t0 - last_end > FW.FORGET_S:
            watch.update([], t0)
        rows = [{"t": t, "dir": d, "proto": proto,
                 "src": home if d == "up" else rem, "sport": hport if d == "up" else rport,
                 "dst": rem if d == "up" else home, "dport": rport if d == "up" else hport, "length": ln}
                for t, d, ln in by_step[s]]
        wins = C.flow_windows_rows(rows, t0=t0, lan=home_nets)
        watch.update(wins, t0 + C.WINDOW_S, pkts=ML.flow_packets(rows, home_nets, C.is_home), t0=t0)
        last_end = t0 + C.WINDOW_S
        v = watch.flows.get(key)
        if not v:
            continue
        steps += 1
        labels[v["label"]] += 1
        if first_prot is None and watch.protect_candidates(FW.RT_MIN_CONF, 10 ** 6):
            first_prot = t0 + C.WINDOW_S
    return {"steps": steps, "labels": dict(labels), "protected_after_s": first_prot}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("capture", help=".pcap or .pcapng file")
    ap.add_argument("--home", nargs="*", default=PRIVATE, help="home address ranges (default: private ranges)")
    ap.add_argument("--model", default=ML.DEFAULT_MODEL, help="ML model file (default: the shipped own_gw2)")
    ap.add_argument("--min-pkts", type=int, default=30, help="skip flows with fewer packets (default 30)")
    ap.add_argument("--json", help="also write every result to this JSON file")
    a = ap.parse_args()

    home_nets = [ipaddress.ip_network(n) for n in a.home]
    flows = {k: v for k, v in flows_from(a.capture, home_nets).items() if len(v) >= a.min_pkts}
    if not flows:
        print("No home <-> internet TCP/UDP flows with enough packets. Check --home (the home side's address range).")
        return 1
    rules = FW.FlowWatch("pcap", home_nets, tempfile.mkdtemp(prefix="vq-rules-"), side="lan", classifier="rules")
    ml = FW.FlowWatch("pcap", home_nets, tempfile.mkdtemp(prefix="vq-ml-"), side="lan", classifier="ml",
                      ml_model=a.model)
    if ml.mode != "ml":
        print(f"ML model not loaded: {ml.ml_error}")
        return 1
    gate = ML.rt_min_conf(ml.ml, FW.RT_MIN_CONF)
    print(f"{a.capture}: {len(flows)} flows | rules vs ML ({os.path.basename(a.model)}, "
          f"{len(ml.ml.trees)} trees, call/game gate {gate:.2f})")
    print("Label = what the detector said in most 2 s steps. Priority = put in the priority lane after N s, or no.\n")
    hdr = f"{'flow (home -> remote port)':44} {'pkts':>6} {'secs':>5}  {'rules':12} {'prio':>5}  {'ML':12} {'prio':>5}"
    print(hdr)
    print("-" * len(hdr))
    out = []
    order = sorted(flows.items(), key=lambda kv: -sum(p[2] for p in kv[1]))
    for key, pk in order:
        dur = pk[-1][0] - pk[0][0] if len(pk) > 1 else 0.0
        r = replay(rules, key, list(pk), home_nets)
        m = replay(ml, key, list(pk), home_nets)
        top = lambda x: max(x["labels"], key=x["labels"].get) if x["labels"] else "-"
        pr = lambda x: "no" if x["protected_after_s"] is None else f"{x['protected_after_s']:.0f}s"
        name = f"{key[0]} {key[1]}:{key[2]} -> {key[4]}"
        print(f"{name[:44]:44} {len(pk):6d} {dur:5.0f}  {top(r):12} {pr(r):>5}  {top(m):12} {pr(m):>5}")
        out.append({"proto": key[0], "home": key[1], "home_port": key[2], "remote_port": key[4], "packets": len(pk),
                    "seconds": round(dur, 1), "rules": r, "ml": m})
    if a.json:
        with open(a.json, "w") as fh:
            json.dump({"capture": a.capture, "model": a.model, "flows": out}, fh, indent=1)
        print(f"\nwritten: {a.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
