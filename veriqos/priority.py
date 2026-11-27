"""Priority ledger: "who got priority and why", one entry per manual request or automatic protection.

Each entry follows requested -> rule installed -> matching traffic observed -> kept / expired / cancelled /
switched off / rolled back / released. A stage is added only when its source confirms it:
  requested         the controller accepted the API call or the detector candidate
  applied           the marker back-end accepted the rule set (controller side)
  installed         the rule was READ BACK from the kernel (nft comment "<group> r<id>")
  traffic           that rule's kernel packet counter increased
  kept/rolled back  the self-checker's receipt
Automatic protections that did NOT happen are kept as "skipped" entries with the rule that was not met.
Bounded: at most MAX entries and MAX_SKIPS skip records.
"""
import itertools, threading, time
from collections import deque

MAX = 200
MAX_SKIPS = 50
FINAL = {"kept_ended", "expired", "cancelled", "switched_off", "rolled_back", "released", "failed"}


class Ledger:
    def __init__(self, clock=time.time):
        self.lock = threading.Lock()
        self.clock = clock
        self.ids = itertools.count(1)
        self.entries = deque(maxlen=MAX)
        self.skips = deque(maxlen=MAX_SKIPS)
        self._skip_last = {}

    def new(self, source, who, rules, reason, lane, expires=None, device=None):
        """rules: [{"host", "proto", "port"}] -> entry id (also put on each rule as 'rid')."""
        rid = str(next(self.ids))
        e = {"id": rid, "source": source, "who": who, "device": device, "reason": reason,
             "rules": [dict(r, rid=rid) for r in rules], "lane": lane, "expires": expires,
             "state": "requested", "stages": [], "receipt": None}
        e["scope"] = "; ".join(scope(r) for r in rules)
        self._stage(e, "requested", "controller API" if source == "manual" else "detector")
        with self.lock:
            self.entries.append(e)
        return rid

    def get(self, rid):
        with self.lock:
            return next((e for e in self.entries if e["id"] == rid), None)

    def _stage(self, e, stage, source, **kw):
        if any(s["stage"] == stage for s in e["stages"]) and stage in ("installed", "traffic"):
            return
        e["stages"].append(dict({"stage": stage, "t": round(self.clock(), 2), "source": source}, **kw))

    def stage(self, rid, stage, source, state=None, receipt=None, **kw):
        e = self.get(rid)
        if not e:
            return
        with self.lock:
            if e["state"] in FINAL and stage not in ("installed", "traffic"):
                return
            self._stage(e, stage, source, **kw)
            if state:
                e["state"] = state
            if receipt:
                e["receipt"] = receipt

    def active_ids(self):
        with self.lock:
            return [e["id"] for e in self.entries if e["state"] not in FINAL]

    def end_all(self, state, source, receipt=None, only=None):
        for rid in self.active_ids():
            e = self.get(rid)
            if only and e["source"] != only:
                continue
            self.stage(rid, state, source, state=state, receipt=receipt)

    def confirm_from_kernel(self, rules, marker_kind):
        """rules: parsed nft rules (qtelemetry.parse_nft_rules). Adds installed / traffic stages."""
        if marker_kind != "nft" or rules is None:
            return
        by = {}
        for r in rules:
            if r.get("rid"):
                by.setdefault(r["rid"], []).append(r)
        for rid in self.active_ids():
            got = by.get(rid)
            if not got:
                continue
            self.stage(rid, "installed", "nft -j list table inet veriqos (kernel)",
                       handles=[r["handle"] for r in got])
            pk = sum(r["packets"] or 0 for r in got)
            if pk > 0:
                self.stage(rid, "traffic", "nft rule packet counter (kernel)", packets=pk)

    def skip(self, key, reason, detail):
        """Record why an automatic protection did not happen (deduplicated while the reason is unchanged)."""
        now = self.clock()
        if self._skip_last.get(key) == reason:
            with self.lock:
                for s in self.skips:
                    if s["key"] == key:
                        s["last"] = round(now, 2)
            return
        self._skip_last[key] = reason
        with self.lock:
            self.skips.append({"key": key, "reason": reason, "detail": detail, "t": round(now, 2), "last": round(now, 2)})

    def snapshot(self):
        with self.lock:
            return {"entries": [dict(e, stages=list(e["stages"])) for e in reversed(self.entries)],
                    "skips": list(reversed(self.skips))}


def scope(r):
    p = {17: "UDP", 6: "TCP"}.get(r.get("proto"), "")
    if r.get("port"):
        return f"{p or 'any protocol'} port {r['port']} of {r['host']} (one flow)"
    return f"all {p} of {r['host']}" if p else f"all traffic of {r['host']}"


def rule_matches(rule, flow):
    """Does an active rule (host/proto/port) cover this detector flow? Same logic as the marker's match."""
    if rule["host"] != flow["home"]:
        return False
    if rule.get("proto") and {17: "udp", 6: "tcp"}.get(rule["proto"]) != flow["proto"]:
        return False
    return not rule.get("port") or int(rule["port"]) == int(flow["home_port"])
