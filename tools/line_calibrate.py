#!/usr/bin/env python3
"""Line-drop test, step 0: pick the plain-CAKE limits fairly, from data, BEFORE the A/B run (docs/LINE_DROP_TEST.md).

Runs on the gateway with the workload going (call + download). For each setting it waits --settle-s, then measures
--measure-s of the gateway's own internet probe (GET /metrics: RTT to public servers, which crosses the emulated line
but not the home-side CAKE queue) and the download through the gateway.

  normal line (--line-high): off (no shaping) and the typed-in limit (--high)
  slow line  (--line-low):  off, then each --candidates limit from the highest down, then the typed-in limit again

Selection rule (fixed before data): the reference is the typed-in limit's median probe RTT on the normal line. A
candidate PASSES if its p95 probe RTT on the slow line is at most reference + --budget-ms. safe-low = the highest
candidate that passes. compromise = the mean of the typed-in and safe-low limits. The off phases show where the
bottleneck queue builds (a large p95 = the queue sits in the emulated line, as it should).

  sudo tools/wan_cap.sh on 20
  python3 tools/line_calibrate.py            # defaults: line 20 -> 3, typed-in 17,3, candidates 2.7,2.5,2.2 (~5 min)
  -> ~/veriqos-runs/line-calibrate-<time>/calibration.json + .md; then use the printed --fixed-low on the Test page

Needs passwordless sudo for tools/wan_cap.sh (or run as root). Everything printed is MEASURED. Leaves the gateway on
VeriQoS autorate and the line at --line-high.
"""
import argparse, json, os, statistics, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import intent_ab as O  # noqa: E402


def pct(xs, q):
    xs = sorted(xs)
    if not xs:
        return None
    k = (len(xs) - 1) * q / 100
    lo = int(k)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def measure(api, t0, t1):
    pts = [p for p in api.get(f"/metrics?since={t0}").get("points", []) if t0 <= p["t"] < t1]
    rtt = [p["rtt_ms"] for p in pts if p.get("rtt_ms") is not None]
    dn = [(p.get("mbit") or {}).get("down") for p in pts]
    dn = [x for x in dn if x is not None]
    return {"n": len(pts), "rtt_med_ms": round(statistics.median(rtt), 1) if rtt else None,
            "rtt_p95_ms": round(pct(rtt, 95), 1) if rtt else None,
            "down_mean_mbit": round(sum(dn) / len(dn), 2) if dn else None}


def plan(a):
    hi = O.parse_fixed(a.high)
    cands = sorted({float(x) for x in a.candidates.split(",") if x.strip()}, reverse=True)
    steps = [("normal", a.line_high, "off", None), ("normal", a.line_high, "typed-in", hi),
             ("slow", a.line_low, "off", None)]
    steps += [("slow", a.line_low, f"candidate {c:g}", (c, hi[1])) for c in cands]
    steps.append(("slow", a.line_low, "typed-in", hi))
    return hi, cands, steps


def choose(results, hi, cands, budget_ms):
    """-> (reference ms, safe-low (down, up) or None, compromise or None, per-candidate pass list)."""
    ref = next((r["rtt_med_ms"] for r in results if r["line"] == "normal" and r["setting"] == "typed-in"), None)
    passes = []
    for c in cands:
        r = next((x for x in results if x["setting"] == f"candidate {c:g}"), None)
        ok = bool(r and ref is not None and r["rtt_p95_ms"] is not None and r["rtt_p95_ms"] <= ref + budget_ms)
        passes.append((c, ok))
    low = next((c for c, ok in passes if ok), None)
    if low is None:
        return ref, None, None, passes
    return ref, (low, hi[1]), (round((hi[0] + low) / 2, 2), hi[1]), passes


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--api", default="http://127.0.0.1:8080")
    p.add_argument("--high", default="17,3", help="DOWN,UP: the typed-in limit (the 'cake' arm)")
    p.add_argument("--candidates", default="2.7,2.5,2.2", help="safe-low DOWN candidates, Mbit/s")
    p.add_argument("--line-high", type=float, default=20.0)
    p.add_argument("--line-low", type=float, default=3.0)
    p.add_argument("--settle-s", type=float, default=15.0)
    p.add_argument("--measure-s", type=float, default=30.0)
    p.add_argument("--budget-ms", type=float, default=30.0)
    p.add_argument("--wan-cap", default=O.WAN_CAP)
    p.add_argument("--out")
    p.add_argument("--yes", action="store_true")
    a = p.parse_args()
    api = O.Api(a.api)
    hi, cands, steps = plan(a)
    cfg_min = (api.get("/settings").get("min_mbit") or {}).get("down")
    if cfg_min is not None and min(cands) < cfg_min:
        sys.exit(f"the gateway raises any fixed limit below its min_down_mbit ({cfg_min:g}), so candidates under it "
                 f"would not be what they say: lower min_down_mbit in the gateway config (e.g. 1) and restart VeriQoS")
    out = a.out or os.path.expanduser(f"~/veriqos-runs/line-calibrate-{time.strftime('%Y%m%d-%H%M')}")
    os.makedirs(out, exist_ok=False)
    mins = len(steps) * (a.settle_s + a.measure_s) / 60
    msg = (f"{len(steps)} settings x {a.settle_s + a.measure_s:g} s = about {mins:.0f} min. Start the call and the "
           f"download now and keep them running.")
    print(msg) if a.yes else input(msg + "  [Enter] ")
    try:
        api.call("POST", "/classifier", {"auto_protect": False, "release": True, "who": "line_calibrate"})
    except OSError:
        pass
    results = []
    try:
        for line, mbit, setting, lim in steps:
            ok, txt = O.wan_cap_rate(a.wan_cap, mbit)
            if not ok:
                sys.exit(f"cannot set the emulated line: {txt}. Turn it on: sudo tools/wan_cap.sh on {a.line_high:g}")
            body = {"mode": "none"} if lim is None else {"mode": "fixed", "down_mbit": lim[0], "up_mbit": lim[1]}
            code, rep = api.retry("POST", "/experiment", body)
            t0 = time.time() + a.settle_s
            time.sleep(a.settle_s + a.measure_s)
            m = measure(api, t0, time.time())
            row = dict(line=line, line_mbit=mbit, setting=setting, limit=lim, api_code=code, **m)
            results.append(row)
            print(f"  line {mbit:g}: {setting:<16} probe RTT median {m['rtt_med_ms']} ms, p95 {m['rtt_p95_ms']} ms, "
                  f"download {m['down_mean_mbit']} Mbit/s")
    finally:
        api.retry("POST", "/experiment", {"mode": "auto"})
        O.wan_cap_rate(a.wan_cap, a.line_high)
    ref, low, mid, passes = choose(results, hi, cands, a.budget_ms)
    doc = {"tool": "line_calibrate/1", "args": vars(a), "results": results, "reference_ms": ref,
           "budget_ms": a.budget_ms, "passes": passes, "fixed_low": low, "fixed_mid": mid}
    with open(os.path.join(out, "calibration.json"), "w") as f:
        json.dump(doc, f, indent=1)
    L = ["# Line-drop calibration (MEASURED)", "",
         f"Reference = typed-in limit {hi[0]:g}/{hi[1]:g} on the {a.line_high:g} Mbit/s line: probe RTT median {ref} ms. "
         f"Budget: p95 at most reference + {a.budget_ms:g} ms on the {a.line_low:g} Mbit/s line.", "",
         "| Line | Setting | probe RTT median ms | p95 ms | download Mbit/s |", "|---|---|---|---|---|"]
    L += [f"| {r['line_mbit']:g} | {r['setting']} | {r['rtt_med_ms']} | {r['rtt_p95_ms']} | {r['down_mean_mbit']} |"
          for r in results]
    L += ["", f"Safe-low (highest passing candidate): {'%g,%g' % low if low else 'NONE passed: add lower candidates'}",
          f"Compromise (mean of typed-in and safe-low): {'%g,%g' % mid if mid else '-'}"]
    with open(os.path.join(out, "calibration.md"), "w") as f:
        f.write("\n".join(L) + "\n")
    print("\n".join(L))
    print(f"\nwrote {out}")


if __name__ == "__main__":
    main()
