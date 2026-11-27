#!/usr/bin/env python3
"""Check a recorded dashboard session (snapshots.jsonl from tools/dashboard_lab_check.sh or tools/dashboard_record.py).

Prints PASS / FAIL / SKIP per check with the evidence. It never invents a value: a check whose evidence is
missing from the recording is SKIP, not PASS.

  python3 tools/dashboard_check_report.py RUNDIR [--call IP] [--download IP] [--idle IP]
"""
import argparse, csv, json, os, re, sys


def load(rundir):
    return [json.loads(l) for l in open(os.path.join(rundir, "snapshots.jsonl"))]


def body(s, k):
    v = s.get(k)
    return v[1] if v and v[0] == 200 and isinstance(v[1], dict) else None


def dev_of(devs, ip):
    return next((d for d in devs if any(a["ip"] == ip for a in d["addrs"])), None)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("rundir")
    p.add_argument("--call", default="10.0.1.31"); p.add_argument("--call6", default="fd00:1::31")
    p.add_argument("--download", default="10.0.1.32"); p.add_argument("--idle", default="10.0.1.33")
    a = p.parse_args()
    snaps = load(a.rundir)
    res = []

    def check(name, ok, evidence):
        res.append(("SKIP" if ok is None else "PASS" if ok else "FAIL", name, evidence))

    # 1. idle client stays counted; 2. directions independent; 3. v4 + v6 one row
    late = [s for s in snaps if body(s, "/devices")][len(snaps) // 3:]
    idle_counted = [dev_of(body(s, "/devices")["devices"], a.idle) is not None and
                    dev_of(body(s, "/devices")["devices"], a.idle)["status"] in ("connected", "observed", "recent")
                    for s in late]
    c = body(late[-1], "/devices")["counts"] if late else {}
    check("idle client stays in the device list / count", (all(idle_counted) if idle_counted else None),
          f"{sum(idle_counted)}/{len(idle_counted)} snapshots after load start list {a.idle}; last counts {c}")
    dl = [dev_of(body(s, "/devices")["devices"], a.download) for s in late]
    rates = [(d["rate"]["down_mbit"], d["rate"]["up_mbit"]) for d in dl if d and d.get("rate") and d["rate"].get("down_mbit") is not None]
    indep = [r for r in rates if r[0] > 1.0]
    check("download and upload move independently (download client)", (bool(indep) and all(dn > 5 * max(up, 0.01) for dn, up in indep)) if rates else None,
          f"{len(indep)} samples with download > 1 Mbit/s; e.g. {indep[:3]} (down, up Mbit/s); source "
          f"{dl[-1]['rate']['source'] if dl and dl[-1] and dl[-1].get('rate') else '?'}")
    cd = dev_of(body(late[-1], "/devices")["devices"], a.call) if late else None
    check("IPv4 and IPv6 of the call client in one row", (a.call6 in [x["ip"] for x in cd["addrs"]]) if cd else None,
          f"{cd['name'] if cd else '?'}: {[x['ip'] for x in cd['addrs']] if cd else '-'}; identity: {cd['identity'] if cd else '-'}")

    # 4. manual priority lifecycle
    pr = body(snaps[-1], "/priority") or {}
    man = [e for e in pr.get("entries", []) if e["source"] == "manual"]
    if man:
        e = man[-1]
        st = [x["stage"] for x in e["stages"]]
        want = ["requested", "applied", "installed", "traffic", "kept", "expired"]
        check("manual priority: requested -> installed -> traffic -> kept -> expired", all(w in st for w in want),
              f"r{e['id']} scope '{e['scope']}' stages {st} state {e['state']}")
    else:
        check("manual priority lifecycle", None, "no manual entry recorded")
    # flow-level priority: protected call flow, unprotected other flows of the same device
    seen_prot = None
    for s in snaps:
        for k, v in s.items():
            if k.startswith("/device?id=") and v[0] == 200 and isinstance(v[1], dict):
                fl = v[1]["priority"]["flows"]
                if any(f["protected"] for f in fl):
                    seen_prot = [(f["flow"], f["protected"]) for f in fl]
    check("flow-level priority shown in device detail", (seen_prot is not None) or None, f"{seen_prot}")

    # 5. rollback receipt
    rec = (body(snaps[-1], "/receipts") or {}).get("receipts", [])
    rb = [r["receipt"] for r in rec if "ROLLED BACK" in r["receipt"]]
    kept = [r["receipt"] for r in rec if "KEPT" in r["receipt"]]
    check("controlled rollback recorded with before/after", bool(rb) or None, rb[-1] if rb else "no ROLLED BACK receipt")
    check("kept change recorded with before/after", bool(kept) or None, kept[-1] if kept else "no KEPT receipt")

    # 6. queue panel vs tc -s -j qdisc show
    decided = []                     # (t, direction, new limit) from the controller's decision log, if copied
    dpath = os.path.join(a.rundir, "decisions.jsonl")
    for line in (open(dpath) if os.path.exists(dpath) else []):
        ev = json.loads(line)
        m = re.match(r"(down|up): .*?(?:to|->) ([0-9.]+) Mbit/s", ev.get("detail", ""))
        if ev.get("event") == "autorate" and m:
            decided.append((ev["t"], m.group(1), float(m.group(2))))
    mism, compared, moved = [], 0, 0
    for i, s in enumerate(snaps):
        q = body(s, "/queue-view?since=0")
        if not q:
            continue
        for d, dev in (("down", "lan0"), ("up", "wan0")):
            raw = s.get("tc:" + dev) or s.get("tc:" + q["devs"][d])
            lat = q["latest"].get(d)
            if not raw or not lat or not lat.get("available"):
                continue
            tq = next((x for x in json.loads(raw) if x.get("root")), None)
            if not tq or tq.get("kind") != "cake":
                continue
            compared += 1
            qd = lat["qdisc"]
            if qd["kind"] != tq["kind"] or qd["diffserv"] != tq["options"]["diffserv"] or qd["flowmode"] != tq["options"]["flowmode"]:
                mism.append(f"{d}: static fields differ")
            raw_lim = tq["options"]["bandwidth"] * 8 / 1e6
            if abs(qd["kernel_limit_mbit"] - raw_lim) > 0.01:
                # The raw tc read happens after the recorder has fetched every endpoint (about 1-2 s after the
                # dashboard's last queue sample), and the controller adjusts the limit several times a minute under
                # load. Count it as a mismatch only when no limit the dashboard reported between its sample and the
                # next snapshot equals the raw kernel value.
                nxt = snaps[i + 1] if i + 1 < len(snaps) else None
                nq = body(nxt, "/queue-view?since=0") if nxt else None
                cand = [x.get("limit") for x in ((nq or {}).get("series", {}).get(d) or []) if x["t"] >= lat["t"] - 0.01]
                if d == "down":
                    cand += [(x.get("limit_mbit") or {}).get("down") for x in ((body(nxt, "/metrics?since=0") or {}).get("points") or [])
                             if x["t"] >= lat["t"] - 0.01] if nxt else []
                # The controller decides every 0.2 s but the dashboard samples about once a second, so the raw read
                # can also catch a value that only the decision log shows (rounded there to 0.1 Mbit/s).
                t_hi = nxt["t"] if nxt else s["t"] + 2
                logged = [v for t, dd, v in decided if dd == d and lat["t"] - 0.01 <= t <= t_hi]
                if any(c is not None and abs(c - raw_lim) <= 0.02 for c in cand) or \
                        any(abs(v - raw_lim) <= 0.06 for v in logged):
                    moved += 1
                else:
                    mism.append(f"{d}: limit {qd['kernel_limit_mbit']} vs {raw_lim}")
            for c, t in zip(lat["classes"], tq["tins"]):
                if c["drops_total"] > t["drops"] or c["ecn_total"] > t["ecn_mark"] or c["sent_packets_total"] > t["sent_packets"]:
                    mism.append(f"{d} {c['name']}: dashboard counter ahead of the later tc read")
    check("queue panel matches tc -s -j qdisc show (kind, mode, isolation, limit, counters)", (not mism) if compared else None,
          f"{compared} direction samples compared; {len(mism)} mismatches {mism[:3]}; "
          f"{moved} limit changed between the two reads (a later dashboard sample or the decision log shows the tc value)")

    # 7. device Queue view says counters are shared and per-device depth unavailable
    q = body(snaps[-1], "/queue-view?since=0") or {}
    pd = q.get("per_device", {})
    check("per-device queue depth reported unavailable with reason", (pd.get("available") is False and bool(pd.get("reason"))) if pd else None,
          pd.get("reason", "")[:120])

    # 8. line steps and adaptation
    run = body(snaps[-1], "/run") or {}
    ad = run.get("adaptation", [])
    check("known line steps marked and adaptation computed", (bool(ad) and any(x["adapt_s"] is not None for x in ad)) if ad else None,
          "; ".join(f"step to {x['line_mbit']} Mbit/s at {x['t']:.0f}: {x['status']} {x['adapt_s']} s (limit before {x['limit_before_mbit']})" for x in ad))
    lc = run.get("limit_changes", {})
    check("limit changes per minute reported", bool(lc) or None, json.dumps(lc)[:200])

    # 9. client probe
    cp = None
    for s in reversed(snaps):
        d = dev_of((body(s, "/devices") or {}).get("devices", []), a.call)
        if d:
            v = s.get("/device?id=" + d["id"])
            if v and v[0] == 200:
                cp = v[1]["client_probe"]
                break
    check("client probe: client->gateway and client->internet available", (cp["gateway"]["available"] and cp["internet"]["available"]) if cp else None,
          json.dumps({k: {x: v.get(x) for x in ("median_ms", "p95_ms", "jitter_ms", "loss_pct", "received", "sent", "reason")}
                      for k, v in (cp or {}).items()}))

    # 10. health
    h = body(snaps[-1], "/health") or {}
    if h:
        check("heartbeat fresh and watchdog log found", (h["heartbeat"]["age_s"] is not None and h["heartbeat"]["age_s"] < 1.5
                                                       and h["watchdog"]["log_found"]),
              f"heartbeat {h['heartbeat']['age_s']} s, watchdog {h['watchdog'].get('last') or h['watchdog'].get('recent', [])[-1:]}, "
              f"CPU {h['process']['cpu_pct_one_core']}% RSS {h['process']['rss_mb']} MB, kernel limits {h['kernel_limits']}")
    else:
        check("health endpoint", None, "not recorded")

    # 11. export
    ex = os.path.join(a.rundir, "export.csv")
    if os.path.exists(ex):
        txt = open(ex).read()
        rows = [r for r in csv.reader(l for l in txt.splitlines() if not l.startswith("#"))]
        check("CSV export has units, sources, data kind and rows", "# column rtt_ms: unit=ms" in txt and "data_kind" in txt and len(rows) > 10,
              f"{len(rows) - 1} rows; {sum(1 for l in txt.splitlines() if l.startswith('# event'))} events; "
              f"{next((l for l in txt.splitlines() if l.startswith('# gaps')), '')}")
    else:
        check("CSV export", None, "export.csv missing")

    errs = [k for s in snaps for k, v in s.items() if isinstance(v, list) and v and v[0] not in (200, 404) and k.startswith("/")]
    check("no endpoint errors during the run", not errs, f"{len(errs)} failed calls {sorted(set(errs))[:5]}")
    w = max(len(n) for _, n, _ in res)
    for r, n, e in res:
        print(f"{r:4s}  {n:{w}s}  {e}")
    print(f"\n{sum(r == 'PASS' for r, _, _ in res)} pass, {sum(r == 'FAIL' for r, _, _ in res)} fail, "
          f"{sum(r == 'SKIP' for r, _, _ in res)} skip · {len(snaps)} snapshots")
    return 1 if any(r == "FAIL" for r, _, _ in res) else 0


if __name__ == "__main__":
    sys.exit(main())
