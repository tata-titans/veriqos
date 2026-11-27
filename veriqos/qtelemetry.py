"""Queue telemetry for the dashboard: what CAKE and the priority rules report, sample by sample.

No extra kernel reads in the shaping loop: the controller's once-a-second metrics tick already runs
`tc -s -j qdisc show` per direction; it hands the parsed JSON to ingest(). Rule counters come from
`nft -j list table inet veriqos`, read by the inventory thread (outside the loop) every few seconds.

Everything is labelled with its scope. CAKE counters are per class (tin) and SHARED by every device in
that class. CAKE exports no per-host counters, so per-device queue depth is reported as unavailable.
Field names were checked against real kernel output (tests/data/kernel/*.json, iproute2 5.15).
"""
import threading
from collections import deque

TIN_NAMES = {"diffserv4": ["Bulk", "Best Effort", "Video", "Voice"],
             "diffserv3": ["Bulk", "Best Effort", "Voice"],
             "besteffort": ["Best Effort"],
             "diffserv8": [f"Tin {i}" for i in range(8)],
             "precedence": [f"Precedence {i}" for i in range(8)]}
RING = 600                   # 10 minutes of 1 s samples per direction
DELAY_METHOD = ("CAKE kernel statistics per class: avg_delay_us / peak_delay_us / base_delay_us are CAKE's "
                "EWMA of packet sojourn time in that class")
DRAIN_METHOD = ("estimate = backlog bytes x 8 / rate; lower bound at the whole limit (class alone), upper bound "
                "at the class threshold rate (class contended)")


def tin_names(diffserv, n):
    names = TIN_NAMES.get(diffserv or "", [])
    return [names[i] if i < len(names) else f"Tin {i}" for i in range(n)]


def lane_index(priority):
    """'1:3' -> 2 (CAKE's tin index for that skb->priority minor number)."""
    try:
        return int(str(priority).split(":")[1]) - 1
    except (IndexError, ValueError):
        return None


def summarise_qdisc(qdisc_list):
    """`tc -s -j qdisc show dev X` (parsed) -> static description of the root qdisc."""
    root = next((q for q in qdisc_list or [] if q.get("root")), None) or (qdisc_list or [None])[0]
    if not root:
        return {"kind": None}
    o = root.get("options") or {}
    out = {"kind": root.get("kind"), "handle": root.get("handle"),
           "qlen_packets": root.get("qlen"), "backlog_bytes": root.get("backlog"),
           "drops_total": root.get("drops"), "overlimits": root.get("overlimits")}
    if root.get("kind") == "cake":
        bw = o.get("bandwidth")
        out.update({"diffserv": o.get("diffserv"), "flowmode": o.get("flowmode"), "nat": o.get("nat"),
                    "wash": o.get("wash"), "ack_filter": o.get("ack-filter"), "rtt_us": o.get("rtt"),
                    "overhead": o.get("overhead"), "raw": o.get("raw"),
                    "kernel_limit_mbit": round(bw * 8 / 1e6, 3) if bw else None,
                    "unlimited": not bw,
                    "memory_used": root.get("memory_used"), "memory_limit": root.get("memory_limit")})
    return out


class QueueTelemetry:
    def __init__(self, devs):
        self.devs = dict(devs)                  # direction -> interface
        self.lock = threading.Lock()
        self.prev = {}                          # direction -> (t, qdisc root dict)
        self.ring = {k: deque(maxlen=RING) for k in self.devs}
        self.latest = {k: None for k in self.devs}
        self.rules = {"t": None, "rules": None, "error": "not read yet"}

    # ---------------- CAKE ----------------
    def ingest(self, direction, qdisc_list, now, controller_limit_mbit=None):
        """One sample per direction. qdisc_list None = tc unavailable this second."""
        if qdisc_list is None:
            s = {"t": round(now, 2), "available": False, "reason": "tc qdisc show failed or timed out"}
            with self.lock:
                self.latest[direction] = s
                self.ring[direction].append({"t": s["t"], "gap": True})
            return s
        desc = summarise_qdisc(qdisc_list)
        root = next((q for q in qdisc_list if q.get("root")), qdisc_list[0] if qdisc_list else {})
        s = {"t": round(now, 2), "available": True, "dev": self.devs.get(direction), "qdisc": desc,
             "controller_limit_mbit": controller_limit_mbit, "classes": [], "reset": False}
        if desc.get("kernel_limit_mbit") is not None and controller_limit_mbit is not None:
            s["limit_match"] = abs(desc["kernel_limit_mbit"] - controller_limit_mbit) <= max(0.02, 0.01 * controller_limit_mbit)
        tins = root.get("tins") if desc.get("kind") == "cake" else None
        prev = self.prev.get(direction)
        ptins = prev[1].get("tins") if prev and prev[1].get("kind") == "cake" else None
        dt = now - prev[0] if prev else None
        if tins:
            names = tin_names(desc.get("diffserv"), len(tins))
            lim_bps = (desc.get("kernel_limit_mbit") or 0) * 1e6
            if ptins is not None and len(ptins) != len(tins):
                ptins = None
            if ptins and any(t.get("sent_bytes", 0) < p.get("sent_bytes", 0) for t, p in zip(tins, ptins)):
                s["reset"] = True               # qdisc replaced: counters restarted; no interval values this time
                ptins = None
            for i, t in enumerate(tins):
                p = ptins[i] if ptins else None
                thr_bps = (t.get("threshold_rate") or 0) * 8
                bk = t.get("backlog_bytes")
                c = {"index": i, "name": names[i], "lane": f"1:{i + 1}",
                     "threshold_mbit": round(thr_bps / 1e6, 3) if thr_bps else None,
                     "backlog_bytes": bk, "backlog_packets": None,
                     "avg_delay_ms": _ms(t.get("avg_delay_us")), "peak_delay_ms": _ms(t.get("peak_delay_us")),
                     "base_delay_ms": _ms(t.get("base_delay_us")),
                     "target_ms": _ms(t.get("target_us")), "interval_ms": _ms(t.get("interval_us")),
                     "sparse_flows": t.get("sparse_flows"), "bulk_flows": t.get("bulk_flows"),
                     "unresponsive_flows": t.get("unresponsive_flows"),
                     "drops_total": t.get("drops"), "ecn_total": t.get("ecn_mark"), "sent_packets_total": t.get("sent_packets"),
                     "drain_ms": None, "mbit": None, "drops": None, "ecn": None, "packets": None}
                if bk is not None and lim_bps:
                    lo = bk * 8 / lim_bps * 1000
                    hi = bk * 8 / thr_bps * 1000 if thr_bps else None
                    c["drain_ms"] = [round(lo, 1), round(hi, 1) if hi is not None else None]
                if p and dt and dt > 0:
                    c["mbit"] = round((t.get("sent_bytes", 0) - p.get("sent_bytes", 0)) * 8 / 1e6 / dt, 3)
                    c["drops"] = t.get("drops", 0) - p.get("drops", 0)
                    c["ecn"] = t.get("ecn_mark", 0) - p.get("ecn_mark", 0)
                    c["packets"] = t.get("sent_packets", 0) - p.get("sent_packets", 0)
                s["classes"].append(c)
            if all(c["mbit"] is not None for c in s["classes"]):
                s["mbit"] = round(sum(c["mbit"] for c in s["classes"]), 3)
            s["interval_s"] = round(dt, 2) if (dt and ptins) else None
        self.prev[direction] = (now, root)
        point = {"t": s["t"], "reset": s["reset"],
                 "backlog": [c["backlog_bytes"] for c in s["classes"]],
                 "delay": [c["avg_delay_ms"] for c in s["classes"]],
                 "peak": [c["peak_delay_ms"] for c in s["classes"]],
                 "drops": [c["drops"] for c in s["classes"]], "ecn": [c["ecn"] for c in s["classes"]],
                 "mbit": [c["mbit"] for c in s["classes"]], "kind": desc.get("kind"),
                 "limit": desc.get("kernel_limit_mbit")}
        with self.lock:
            self.latest[direction] = s
            self.ring[direction].append(point)
        return s

    def history_cols(self, direction):
        """Per-direction totals for the 1 h / 1 day history (per-class detail is kept for 10 minutes)."""
        s = self.latest.get(direction)
        if not s or not s.get("available") or not s.get("classes"):
            return {}
        cl = s["classes"]
        busy = [c["avg_delay_ms"] for c in cl if c["avg_delay_ms"] is not None and (c["backlog_bytes"] or c["mbit"])]
        return {"backlog": sum(c["backlog_bytes"] or 0 for c in cl),
                "delay": max(busy) if busy else 0.0,
                "drops": sum(c["drops"] for c in cl) if all(c["drops"] is not None for c in cl) else None,
                "ecn": sum(c["ecn"] for c in cl) if all(c["ecn"] is not None for c in cl) else None}

    def snapshot(self, since=0.0):
        with self.lock:
            return {"latest": dict(self.latest),
                    "series": {k: [p for p in v if p["t"] > since] for k, v in self.ring.items()},
                    "rules": self.rules,
                    "methods": {"delay": DELAY_METHOD, "drain": DRAIN_METHOD,
                                "throughput": "delta of tins[i].sent_bytes per sample interval (bytes dequeued by CAKE)",
                                "scope": "per CAKE class (tin); SHARED by every device in that class"}}

    # ---------------- nftables rules ----------------
    def ingest_rules(self, nft_json, now, error=None):
        with self.lock:
            prev = {r["handle"]: r for r in (self.rules.get("rules") or [])}
        if nft_json is None:
            with self.lock:
                self.rules = {"t": round(now, 2), "rules": None, "error": error or "nft table not readable"}
            return self.rules
        rules = parse_nft_rules(nft_json)
        for r in rules:
            p = prev.get(r["handle"])
            r["packets_delta"] = (r["packets"] - p["packets"]) if p and r["packets"] is not None and p["packets"] is not None and r["packets"] >= p["packets"] else None
            r["first_traffic_t"] = (p or {}).get("first_traffic_t")
            if r["packets"] and not r["first_traffic_t"]:
                r["first_traffic_t"] = round(now, 2)
            r["installed_seen_t"] = (p or {}).get("installed_seen_t") or round(now, 2)
        with self.lock:
            self.rules = {"t": round(now, 2), "rules": rules, "error": None}
        return self.rules


def parse_nft_rules(doc):
    """`nft -j list table inet veriqos` -> [{"handle", "comment", "group", "rid", "family", "match", "direction",
    "host", "proto", "port", "packets", "bytes", "priority", "tin"}]."""
    out = []
    for item in (doc or {}).get("nftables", []):
        r = item.get("rule")
        if not r:
            continue
        m = {"handle": r.get("handle"), "comment": r.get("comment"), "group": None, "rid": None,
             "host": None, "direction": None, "proto": None, "port": None, "packets": None, "bytes": None,
             "priority": None, "tin": None, "match": []}
        if m["comment"]:
            parts = m["comment"].split()
            m["group"] = parts[0]
            m["rid"] = next((p[1:] for p in parts[1:] if p.startswith("r") and p[1:].isdigit()), None)
        for e in r.get("expr", []):
            if "match" in e:
                left, right = e["match"].get("left", {}), e["match"].get("right")
                pl, meta = left.get("payload"), left.get("meta")
                if pl and pl.get("field") in ("daddr", "saddr") and pl.get("protocol") in ("ip", "ip6"):
                    m["host"] = right
                    m["direction"] = "download" if pl["field"] == "daddr" else "upload"
                    m["match"].append(f"{pl['protocol']} {pl['field']} {right}")
                elif pl and pl.get("field") in ("dport", "sport"):
                    m["port"] = right
                    m["proto"] = m["proto"] or (pl.get("protocol") if pl.get("protocol") in ("udp", "tcp") else None)
                    m["match"].append(f"{pl.get('protocol')} {pl['field']} {right}")
                elif meta and meta.get("key") == "l4proto":
                    m["proto"] = right
                    m["match"].append(f"l4proto {right}")
            elif "counter" in e:
                m["packets"], m["bytes"] = e["counter"].get("packets"), e["counter"].get("bytes")
            elif "mangle" in e and (e["mangle"].get("key", {}).get("meta", {}).get("key") == "priority"):
                m["priority"] = e["mangle"].get("value")
                m["tin"] = lane_index(m["priority"])
        m["scope"] = scope_text(m["host"], m["proto"], m["port"])
        out.append(m)
    return out


def scope_text(host, proto, port):
    p = (proto or "").upper()
    if port:
        return f"{p or 'any protocol'} port {port} of {host} (one flow)"
    if p:
        return f"all {p} of {host}"
    return f"all traffic of {host}"


def _ms(us):
    return None if us is None else round(us / 1000, 3)
