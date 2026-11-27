"""Device inventory for the dashboard: who is on the home network, and how much each device moves.

Read-only and outside the shaping loop: a separate thread polls every 2 s, every command has a timeout,
and a failed source only removes that source's evidence (it never stops the controller).

Sources, best first (see docs/DASHBOARD_METRICS.md):
  iw dev <lan> station dump   Wi-Fi association + per-station byte counters (the hotspot's own view)
  dnsmasq lease file          hostname and MAC per IPv4 lease (NetworkManager shared mode)
  ip -j neigh show dev <lan>  IPv4 ARP and IPv6 NDP: which addresses belong to which MAC
  detector flows              internet traffic per home address (flowwatch.py), the fallback rate source

Identity rule: addresses are put in one row only when the gateway's own neighbour table (or a DHCP lease)
maps them to the same MAC. An address seen only in traffic stays in its own row, marked unverified.
Nothing here reads packet contents.
"""
import ipaddress, json, os, re, threading, time
from collections import deque

ACTIVE_KBIT = 50.0          # a device moving >= 50 kbit/s in either direction is "active"
RECENT_S = 600.0            # "recently seen" = some evidence within the last 10 minutes
NOW_S = 60.0                # fallback (no association data): evidence within 60 s counts as "observed now"
POLL_S = 2.0
RING_S = 600                # per-device samples kept in memory for the 10-minute graphs
LIVE_NEIGH = {"REACHABLE", "DELAY", "PROBE"}
MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
DEFAULT_LEASES = "/var/lib/NetworkManager/dnsmasq-{dev}.leases"

WIFI_WHERE = ("Wi-Fi station counters (mac80211, iw station dump): download = frames handed to the radio for this "
              "device, after the CAKE download queue; upload = received from the device, before the upload queue. "
              "Includes local traffic to the gateway.")
DETECTOR_WHERE = ("Detector flows captured on the WAN side: download is observed traffic upstream of the download "
                  "queue, upload is after the upload queue. Internet traffic only.")


# ---------------------------------------------------------------- parsers (pure, unit-tested)
def parse_station_dump(text):
    """`iw dev ap0 station dump` -> {mac: {...}}. Unknown lines are ignored, so driver differences are harmless."""
    out, cur = {}, None
    for raw in (text or "").splitlines():
        line = raw.strip()
        m = re.match(r"^Station ([0-9a-fA-F:]{17})", line)
        if m:
            cur = out.setdefault(m[1].lower(), {"mac": m[1].lower()})
            continue
        if cur is None or ":" not in line:
            continue
        key, _, val = line.partition(":")
        key, val = key.strip().lower(), val.strip()
        num = re.match(r"^-?\d+", val)
        if key in ("rx bytes", "tx bytes", "rx packets", "tx packets", "tx retries", "tx failed") and num:
            cur[key.replace(" ", "_")] = int(num[0])
        elif key == "inactive time" and num:
            cur["inactive_ms"] = int(num[0])
        elif key == "connected time" and num:
            cur["connected_s"] = int(num[0])
        elif key == "signal" and num:
            cur["signal_dbm"] = int(num[0])
        elif key == "tx bitrate":
            cur["tx_bitrate"] = val.split(" MBit/s")[0] + " Mbit/s" if "MBit/s" in val else val
        elif key in ("authorized", "associated", "authenticated"):
            cur[key] = val.lower() == "yes"
    return out


def parse_leases(text):
    """dnsmasq lease file -> [{"mac", "ip", "hostname", "expires"}]. IPv6 lines without a MAC are skipped."""
    out = []
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[0] == "duid" or not MAC_RE.match(parts[1].lower()):
            continue
        try:
            ip = str(ipaddress.ip_address(parts[2]))
            expires = int(parts[0])
        except ValueError:
            continue
        out.append({"mac": parts[1].lower(), "ip": ip, "hostname": None if parts[3] == "*" else parts[3],
                    "expires": expires})
    return out


def parse_neigh(text):
    """`ip -j neigh show dev X` -> [{"ip", "mac", "state"}]. Entries without a link-layer address are skipped."""
    try:
        rows = json.loads(text or "[]")
    except ValueError:
        return []
    out = []
    for r in rows if isinstance(rows, list) else []:
        mac = str(r.get("lladdr") or "").lower()
        if not r.get("dst") or not MAC_RE.match(mac):
            continue
        state = r.get("state") or []
        out.append({"ip": r["dst"], "mac": mac, "state": (state[0] if isinstance(state, list) and state else str(state))})
    return out


def addr_scope(ip):
    a = ipaddress.ip_address(ip)
    if a.version == 6 and a.is_link_local:
        return "link-local"
    return "global" if a.version == 6 else "ipv4"


def flow_rates(flows, fresh_s=3.0):
    """Detector flows -> {home ip: {"down_kbit", "up_kbit", "last_age_s"}} (a stale flow adds no rate)."""
    per = {}
    for f in flows or []:
        d = per.setdefault(f["home"], {"down_kbit": 0.0, "up_kbit": 0.0, "last_age_s": None, "flows": 0})
        age = f.get("age_s", 0.0)
        d["last_age_s"] = age if d["last_age_s"] is None else min(d["last_age_s"], age)
        if age <= fresh_s:
            d["down_kbit"] += f.get("down_kbit_s") or 0.0
            d["up_kbit"] += f.get("up_kbit_s") or 0.0
            d["flows"] += 1
    return per


# ---------------------------------------------------------------- collector
class Inventory:
    def __init__(self, lan_dev, lan_nets, state_dir, runner, flows_fn=lambda: [], leases_path=None,
                 history=None, site="", clock=time.time, wifi=None):
        self.dev, self.lan, self.runner, self.flows_fn = lan_dev, list(lan_nets), runner, flows_fn
        self.leases_path = leases_path or DEFAULT_LEASES.format(dev=lan_dev)
        self.history, self.site, self.clock = history, site, clock
        self.wifi = wifi                      # None = try iw; False = never (lab veth)
        self.lock = threading.Lock()
        self.alias_path = os.path.join(state_dir, "aliases.json")
        try:
            with open(self.alias_path) as f:
                self.aliases = json.load(f)
        except (OSError, ValueError):
            self.aliases = {}
        self.prev = {}                        # mac -> (t, rx_bytes, tx_bytes, connected_s)
        self.seen = {}                        # device id -> last seen time (kept across polls)
        self.ring = {}                        # device id -> deque of samples (10 min)
        self.acc = {}                         # device id -> byte deltas waiting for the next history write
        self.last_write = 0.0
        self.state = {"t": None, "devices": [], "counts": {}, "sources": {}, "errors": []}
        self.running = False
        self.polls = 0

    # ---- aliases ----
    def set_alias(self, dev_id, alias):
        alias = str(alias or "").strip()[:40]
        with self.lock:
            if alias:
                self.aliases[dev_id] = alias
            else:
                self.aliases.pop(dev_id, None)
            tmp = self.alias_path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.aliases, f)
            os.replace(tmp, self.alias_path)
        return True

    # ---- sources ----
    def _in_lan(self, ip):
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(a in n for n in self.lan) or (a.version == 6 and a.is_link_local)

    def read_sources(self):
        src, errors = {}, []
        if self.wifi is not False:
            r = self.runner.run(["iw", "dev", self.dev, "station", "dump"], timeout=2.0)
            if r.ok:
                src["stations"] = parse_station_dump(r.out)
            else:
                errors.append(f"association data unavailable: iw dev {self.dev} station dump: {r.msg or 'failed'}")
        r = self.runner.run(["ip", "-j", "neigh", "show", "dev", self.dev], timeout=2.0)
        if r.ok:
            src["neigh"] = parse_neigh(r.out)
        else:
            errors.append(f"neighbour table unavailable: {r.msg or 'failed'}")
        try:
            src["leases"] = parse_leases(self.runner.read(self.leases_path, timeout=2.0))
        except (OSError, ValueError) as e:
            errors.append(f"DHCP leases unavailable ({self.leases_path}): {e.__class__.__name__}")
        try:
            src["flows"] = list(self.flows_fn() or [])
        except Exception as e:                # the detector may be off or restarting
            errors.append(f"detector flows unavailable: {e}")
        return src, errors

    def poll(self, now=None, sources=None):
        now = self.clock() if now is None else now
        if sources is None:
            sources, errors = self.read_sources()
        else:
            errors = list(sources.pop("errors", []))
        devices, counts = self.build(now, sources)
        with self.lock:
            self.state = {"t": now, "devices": devices, "counts": counts, "errors": errors,
                          "sources": {k: (k in sources) for k in ("stations", "neigh", "leases", "flows")},
                          "lan_dev": self.dev, "leases_path": self.leases_path}
            self.polls += 1
        self._record(now, devices)
        return self.state

    def build(self, now, src):
        stations = src.get("stations")
        assoc_ok = stations is not None
        neigh, leases, flows = src.get("neigh") or [], src.get("leases") or [], src.get("flows") or []
        dev = {}                              # id -> record

        def get(mac=None, ip=None):
            key = f"mac:{mac}" if mac else f"ip:{ip}"
            return dev.setdefault(key, {"id": key, "mac": mac, "addrs": {}, "hostname": None, "evidence": []})

        def add_addr(d, ip, source, verified, state=None):
            if not self._in_lan(ip):
                return
            a = d["addrs"].setdefault(ip, {"ip": ip, "family": 6 if ":" in ip else 4, "scope": addr_scope(ip),
                                          "sources": [], "verified": False, "state": None})
            if source not in a["sources"]:
                a["sources"].append(source)
            a["verified"] = a["verified"] or verified
            a["state"] = state or a["state"]

        mac_of = {}
        for s in (stations or {}).values():
            d = get(mac=s["mac"])
            d["wifi"] = s
        for n in neigh:
            d = get(mac=n["mac"])
            add_addr(d, n["ip"], "neighbour", True, n["state"])
            mac_of[n["ip"]] = n["mac"]
            if n["state"] in LIVE_NEIGH:
                d["evidence"].append(("neighbour " + n["state"].lower(), now))
        for l in leases:
            d = get(mac=l["mac"])
            add_addr(d, l["ip"], "dhcp", True)
            mac_of.setdefault(l["ip"], l["mac"])
            d["hostname"] = d["hostname"] or l["hostname"]
            d["lease_expires"] = l["expires"]
        rates = flow_rates(flows)
        for ip, fr in rates.items():
            mac = mac_of.get(ip)
            d = get(mac=mac) if mac else get(ip=ip)
            add_addr(d, ip, "traffic", False)
            d.setdefault("flow", {"down_kbit": 0.0, "up_kbit": 0.0, "flows": 0, "last_age_s": None})
            for k in ("down_kbit", "up_kbit", "flows"):
                d["flow"][k] += fr[k]
            if fr["last_age_s"] is not None:
                d["evidence"].append(("traffic", now - fr["last_age_s"]))

        out = []
        for key, d in dev.items():
            w = d.get("wifi")
            associated = bool(w and w.get("associated", True) and w.get("authorized", True)) if assoc_ok else None
            if w and w.get("inactive_ms") is not None:
                d["evidence"].append(("Wi-Fi activity", now - w["inactive_ms"] / 1000))
            last = max([t for _, t in d["evidence"]], default=None)
            if last is not None:
                self.seen[key] = max(self.seen.get(key, 0), last)
            last = self.seen.get(key)
            src_of_last = max(d["evidence"], key=lambda e: e[1])[0] if d["evidence"] else None
            rate = self._wifi_rate(d["mac"], w, now) if w else None
            if rate is None and d.get("flow"):
                fr = d["flow"]
                rate = {"down_mbit": round(fr["down_kbit"] / 1000, 3), "up_mbit": round(fr["up_kbit"] / 1000, 3),
                        "source": "detector", "kind": "observed", "where": DETECTOR_WHERE}
            elif rate is None and w:
                rate = {"down_mbit": None, "up_mbit": None, "source": "wifi", "kind": "unavailable",
                        "where": "first Wi-Fi sample or counter reset: rate needs two readings"}
            active = bool(rate and max(rate.get("down_mbit") or 0, rate.get("up_mbit") or 0) * 1000 >= ACTIVE_KBIT)
            fresh = last is not None and now - last <= NOW_S
            if associated:
                status = "connected"
            elif assoc_ok:
                status = "recent" if last is not None and now - last <= RECENT_S else "away"
            else:                             # no association data: only what we observed
                status = "observed" if fresh else ("recent" if last is not None and now - last <= RECENT_S else "away")
            if status == "away" and not active:
                continue                      # long gone: a lease alone does not make a device present
            addrs = sorted(d["addrs"].values(), key=lambda a: (a["family"], a["scope"] == "link-local", a["ip"]))
            verified = [a for a in addrs if a["verified"]]
            name, name_src = self._name(key, d)
            out.append({
                "id": key, "mac": d["mac"], "name": name, "name_source": name_src, "alias": self.aliases.get(key),
                "addrs": addrs,
                "identity": ("addresses linked by the gateway's neighbour table / DHCP lease to " + d["mac"]
                             if d["mac"] and len(verified) > 1 else
                             "one address; no other address verified for this device" if d["mac"] else
                             "seen in traffic only; MAC not verified, not merged with other addresses"),
                "associated": associated, "status": status, "active": active,
                "last_seen": round(last, 2) if last else None, "last_seen_source": src_of_last,
                "rate": rate,
                "detector_rate": ({"down_mbit": round(d["flow"]["down_kbit"] / 1000, 3),
                                   "up_mbit": round(d["flow"]["up_kbit"] / 1000, 3), "flows": d["flow"]["flows"]}
                                  if d.get("flow") else None),
                "wifi": ({k: w.get(k) for k in ("signal_dbm", "inactive_ms", "connected_s", "tx_bitrate", "tx_retries",
                                                 "tx_failed")} if w else None),
                "lease_expires": d.get("lease_expires"),
            })
        out.sort(key=lambda r: ({"connected": 0, "observed": 0, "recent": 1}.get(r["status"], 2), not r["active"],
                                r["name"].lower()))
        counts = {
            "association_available": assoc_ok,
            "label": "Connected now (Wi-Fi association)" if assoc_ok else "Observed devices",
            "connected": sum(1 for r in out if r["status"] in ("connected", "observed")),
            "active": sum(1 for r in out if r["active"]),
            "recent": sum(1 for r in out if r["status"] == "recent"),
        }
        return out, counts

    def _wifi_rate(self, mac, w, now):
        cur = (now, w.get("rx_bytes"), w.get("tx_bytes"), w.get("connected_s"))
        prev = self.prev.get(mac)
        self.prev[mac] = cur
        if None in cur[1:3] or not prev or None in prev[1:3]:
            return None
        dt = now - prev[0]
        reset = cur[1] < prev[1] or cur[2] < prev[2] or (cur[3] is not None and prev[3] is not None and cur[3] < prev[3])
        if dt <= 0 or reset:
            return None
        down_b, up_b = cur[2] - prev[2], cur[1] - prev[1]
        return {"down_mbit": round(down_b * 8 / 1e6 / dt, 3), "up_mbit": round(up_b * 8 / 1e6 / dt, 3),
                "down_bytes": down_b, "up_bytes": up_b, "dt": dt,
                "source": "wifi", "kind": "measured", "where": WIFI_WHERE}

    def _name(self, key, d):
        if self.aliases.get(key):
            return self.aliases[key], "alias"
        if d.get("hostname"):
            return d["hostname"], "dhcp"
        if d["mac"]:
            ips = [a for a in d["addrs"] if ":" not in a]
            return (ips[0] if ips else d["mac"]), ("ip" if ips else "mac")
        return key.split(":", 1)[1], "ip"

    # ---- samples for graphs and bytes-in-window ----
    def _record(self, now, devices):
        for r in devices:
            rate = r["rate"] or {}
            ring = self.ring.setdefault(r["id"], deque())
            if rate.get("kind") == "unavailable":
                db = ub = None
            elif "down_bytes" in rate:
                db, ub = rate["down_bytes"], rate["up_bytes"]
            elif rate.get("down_mbit") is not None:          # detector: rate x poll interval
                db, ub = rate["down_mbit"] * 1e6 / 8 * POLL_S, rate["up_mbit"] * 1e6 / 8 * POLL_S
            else:
                db = ub = None
            ring.append({"t": round(now, 2), "down_mbit": rate.get("down_mbit"), "up_mbit": rate.get("up_mbit"),
                         "down_bytes": db, "up_bytes": ub, "source": rate.get("source")})
            while ring and ring[0]["t"] < now - RING_S:
                ring.popleft()
            a = self.acc.setdefault(r["id"], {"down": 0.0, "up": 0.0, "n": 0, "gaps": 0, "source": rate.get("source")})
            if db is None:
                a["gaps"] += 1
            else:
                a["down"] += db; a["up"] += ub; a["n"] += 1
                a["source"] = rate.get("source")
        for k in [k for k, v in self.ring.items() if v and v[-1]["t"] < now - RING_S]:
            del self.ring[k]
        if self.history and now - self.last_write >= 10.0:
            dt = now - self.last_write if self.last_write else 10.0
            rows = [(k, a["down"], a["up"], a["n"], a["gaps"], a["source"]) for k, a in self.acc.items()]
            self.history.device_rows(now, dt, rows, self.site)
            self.acc, self.last_write = {}, now

    def series(self, dev_id, since=0.0):
        with self.lock:
            return [p for p in self.ring.get(dev_id, []) if p["t"] > since]

    def window_bytes(self, dev_id, span_s, now=None):
        """Bytes moved by this device (and by all devices, same source) in the last span_s seconds."""
        now = self.clock() if now is None else now
        if span_s <= RING_S:
            with self.lock:
                rings = {k: [p for p in v if p["t"] > now - span_s] for k, v in self.ring.items()}
            def tot(pts):
                good = [p for p in pts if p["down_bytes"] is not None]
                return {"down": sum(p["down_bytes"] for p in good), "up": sum(p["up_bytes"] for p in good),
                        "samples": len(good), "gaps": len(pts) - len(good),
                        "source": good[-1]["source"] if good else None}
            mine = tot(rings.get(dev_id, []))
            alls = [tot(v) for k, v in rings.items()]
            same = [a for a in alls if a["source"] == mine["source"]]
            return {"device": mine, "all_down": sum(a["down"] for a in same), "all_up": sum(a["up"] for a in same),
                    "span_s": span_s, "store": "memory, 2 s samples"}
        if not self.history:
            return None
        return self.history.device_bytes(dev_id, now - span_s, now)

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.state))

    # ---- thread ----
    def start(self):
        self.running = True
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while self.running:
            t0 = time.time()
            try:
                self.poll()
            except Exception as e:            # never let a parsing surprise kill the collector
                with self.lock:
                    self.state["errors"] = [f"inventory poll failed: {e}"]
            time.sleep(max(0.2, POLL_S - (time.time() - t0)))
