#!/usr/bin/env python3
"""Fair A/B test on a REAL VeriQoS router, run from the "call" laptop (the Mac).

    python3 tools/real_ab.py --router 10.42.0.1:8080 --fixed-down 12 --fixed-up 4 [--phase-s 180 --cycles 3]

Needs: VeriQoS running on the router (router/veriqos-router.sh start ...) with code that has POST /experiment,
veriqos/linemon.py running on THIS machine (it measures the call side: ping to 1.1.1.1 / 8.8.8.8 every 0.2 s),
this machine connected to the router's Wi-Fi, and a big download running on another device the whole time.

Phases, interleaved so a slow change of the mobile line hits all settings alike:
  none  = CAKE off (router's normal queues)   fixed = CAKE at a fixed limit   auto = VeriQoS adapting
Each phase: switch, wait --settle-s (not scored), then score the rest. All raw data is kept.
Output: coordination/evidence/<run>/ (or --out): phases.json, router_metrics_*.json, summary.md.
Numbers are REAL but from ONE setup and ONE evening: report them with the run count, never as general results.
"""
import argparse, json, os, sqlite3, statistics, sys, time, urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORDERS = [["none", "fixed", "auto"], ["fixed", "auto", "none"], ["auto", "none", "fixed"]]


def call(router, path, body=None, timeout=5):
    req = urllib.request.Request(f"http://{router}{path}", data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="GET" if body is None else "POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def pct(v, p):
    v = sorted(v)
    return v[min(len(v) - 1, int(p / 100 * len(v)))] if v else None


def score(db, router_pts, t0, t1):
    rows = sqlite3.connect(db).execute("SELECT rtt_ms, jitter_ms, loss_pct, gw_rtt_ms FROM samples WHERE t > ? AND t <= ?",
                                       (t0, t1)).fetchall()
    rtt = [r[0] for r in rows if r[0] is not None]
    jit = [r[1] for r in rows if r[1] is not None]
    loss = [r[2] for r in rows if r[2] is not None]
    gw = [r[3] for r in rows if r[3] is not None]
    pts = [p for p in router_pts if t0 < p["t"] <= t1]
    down = [p["mbit"]["down"] for p in pts if p.get("mbit") and p["mbit"].get("down") is not None]
    up = [p["mbit"]["up"] for p in pts if p.get("mbit") and p["mbit"].get("up") is not None]
    lim = [p["limit_mbit"]["down"] for p in pts if p.get("limit_mbit") and p["limit_mbit"].get("down") is not None]
    r = lambda x, n=1: None if x is None else round(x, n)
    return {"seconds_call": len(rows), "seconds_router": len(pts),
            "call_rtt_p50_ms": r(pct(rtt, 50)), "call_rtt_p95_ms": r(pct(rtt, 95)),
            "call_jitter_mean_ms": r(statistics.mean(jit) if jit else None),
            "call_loss_mean_pct": r(statistics.mean(loss) if loss else None, 2),
            "wifi_link_rtt_p50_ms": r(pct(gw, 50)),
            "router_down_mbit_mean": r(statistics.mean(down) if down else None, 2),
            "router_up_mbit_mean": r(statistics.mean(up) if up else None, 2),
            "limit_down_mbit_min": r(min(lim) if lim else None, 2)}


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--router", default="10.42.0.1:8080")
    p.add_argument("--fixed-down", type=float, required=True)
    p.add_argument("--fixed-up", type=float, required=True)
    p.add_argument("--phase-s", type=int, default=180)
    p.add_argument("--settle-s", type=int, default=30)
    p.add_argument("--cycles", type=int, default=3)
    p.add_argument("--linemon-db", default=os.path.expanduser("~/veriqos-linemon/history.sqlite"))
    p.add_argument("--out")
    a = p.parse_args()
    run = time.strftime("P2-real-ab-%Y%m%d_%H%M%S")
    out = a.out or os.path.join(os.path.dirname(HERE), "coordination", "evidence", run)
    os.makedirs(out, exist_ok=False)
    info = call(a.router, "/info")
    if not os.path.exists(a.linemon_db):
        sys.exit(f"linemon history not found: {a.linemon_db} (start veriqos/linemon.py first)")
    json.dump({"router_info": info, "args": vars(a), "started": time.time()}, open(os.path.join(out, "setup.json"), "w"), indent=2)
    phases = []
    total = a.cycles * 3 * a.phase_s
    print(f"{run}: {a.cycles} cycles x 3 settings x {a.phase_s} s = {total / 60:.0f} min. Keep the download running.", flush=True)
    try:
        for c in range(a.cycles):
            for mode in ORDERS[c % len(ORDERS)]:
                body = {"mode": mode}
                if mode == "fixed":
                    body.update(down_mbit=a.fixed_down, up_mbit=a.fixed_up)
                t_switch = time.time()
                res = call(a.router, "/experiment", body)
                print(f"  cycle {c + 1} {mode:5s} {time.strftime('%H:%M:%S')} {res.get('rates_mbit')}", flush=True)
                time.sleep(a.phase_s)
                t_end = time.time()
                pts = call(a.router, f"/metrics?since={t_switch}", timeout=10)["points"]
                json.dump(pts, open(os.path.join(out, f"router_metrics_c{c + 1}_{mode}.json"), "w"))
                try:
                    json.dump(call(a.router, "/flows"), open(os.path.join(out, f"router_flows_c{c + 1}_{mode}.json"), "w"))
                except OSError:
                    pass
                phases.append({"cycle": c + 1, "mode": mode, "t_switch": t_switch, "t_score_from": t_switch + a.settle_s,
                               "t_end": t_end, "switch_reply": res, "_pts": pts})
    finally:
        try:
            call(a.router, "/experiment", {"mode": "auto"})
            print("router back to VeriQoS auto", flush=True)
        except OSError as e:
            print(f"could not switch the router back to auto: {e}", flush=True)
    time.sleep(12)   # linemon commits its history every 10 s: let the last phase land before scoring
    for ph in phases:
        ph.update(score(a.linemon_db, ph.pop("_pts"), ph["t_score_from"], ph["t_end"]))
    json.dump(phases, open(os.path.join(out, "phases.json"), "w"), indent=2)
    # summary: per setting, median over cycles of each phase's numbers (+ range)
    keys = ["call_rtt_p50_ms", "call_rtt_p95_ms", "call_jitter_mean_ms", "call_loss_mean_pct", "router_down_mbit_mean",
            "router_up_mbit_mean", "limit_down_mbit_min"]
    names = {"none": "No VeriQoS (normal router)", "fixed": f"CAKE fixed {a.fixed_down}/{a.fixed_up} Mbit/s",
             "auto": "VeriQoS (adaptive)"}
    lines = [f"# {run}: real A/B on the laptop router", "",
             f"REAL: real devices, real mobile internet ({info.get('label')}). {a.cycles} cycles, phases of {a.phase_s} s "
             f"(first {a.settle_s} s not scored), settings interleaved. One setup, one session: describe, don't generalise.",
             "Call = this Mac's pings to 1.1.1.1 / 8.8.8.8 (5/s each) through the router while another device downloads.",
             "Each cell: median over cycles [min - max].", "",
             "| Setting | " + " | ".join(keys) + " |", "|" + "---|" * (len(keys) + 1)]
    for mode in ("none", "fixed", "auto"):
        ph = [x for x in phases if x["mode"] == mode]
        cells = []
        for k in keys:
            v = [x[k] for x in ph if x.get(k) is not None]
            cells.append("–" if not v else f"{statistics.median(v):g} [{min(v):g}-{max(v):g}]")
        lines.append(f"| {names[mode]} ({len(ph)}) | " + " | ".join(cells) + " |")
    open(os.path.join(out, "summary.md"), "w").write("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(f"\nRaw data and summary: {out}")


if __name__ == "__main__":
    main()
