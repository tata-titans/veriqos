#!/usr/bin/env python3
"""CTRL-01 live check: read a real gateway run's controller logs and print PASS / FAIL per criterion.

    python3 tools/ctrl01_live_check.py /run/veriqos/logs --mode idle          # 10-minute idle run
    python3 tools/ctrl01_live_check.py /run/veriqos/logs --mode busy          # mixed-traffic run
    python3 tools/ctrl01_live_check.py ~/veriqos-runs/<copy> --mode idle --last-s 600 --json out.json

Read-only. Uses controller_ticks.jsonl (one line per 0.2 s tick and direction) and config_used.json,
both written by veriqos/controller.py into its --logdir (on the laptop router: <state_dir>/logs).
The controller truncates these files on every start, so copy the folder before restarting it.

Idle mode (the question NEXT.md asks: does the limit stay put on a quiet but noisy mobile line?)
  I1  >= 95% of ticks keep the limit at >= 80% of the starting limit           (same gate as the offline replay;
      "starting" = the limit at controller start, also when --last-s scores only the end of the log)
  I2  the limit never falls below 60% of the starting limit
  I3  the limit never sits at the minimum (effective_min_*_mbit in config_used.json, else min_*_mbit)
  I4  the run really was idle: mean traffic <= 30% of the starting limit (otherwise INCONCLUSIVE, not PASS)
Both modes (invariants of the fix, true on any traffic):
  C1  no single tick lowers the limit below 50% of the previous tick's limit
  C2  every "line slower" cut happened while the line was busy: the 2 s peak filled >= 75% of the old limit
      (cuts within 3 s of a "line looks faster" jump are exempt: that path checks a jump the line could not carry)
Busy mode only reports (no pass/fail) how long the limit sat at the minimum and the lowest limit seen.
Exit code: 0 = all PASS, 1 = a FAIL, 2 = INCONCLUSIVE or no data.
"""
import argparse, json, os, sys

SHARE_OK, KEEP, NEVER_BELOW, IDLE_MAX_LOAD = 0.95, 0.80, 0.60, 0.30
MAX_CUT, SLOWER_NEEDS_BUSY, PEAK_WINDOW_S, JUMP_VERIFY_S = 0.50, 0.75, 2.0, 3.0
EPS = 0.02   # rates are logged rounded to 0.01 Mbit/s


def load_ticks(logdir, last_s=None):
    path = os.path.join(logdir, "controller_ticks.jsonl")
    rows = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue          # a half-written last line while the controller is still running
    starts = {}
    for r in rows:                      # the limit the controller STARTED with, even when only a window is scored
        starts.setdefault(r["dir"], r["rate_mbit"])
    if rows and last_s:
        t_end = rows[-1]["t"]
        rows = [r for r in rows if r["t"] >= t_end - last_s]
    by_dir = {}
    for r in rows:
        by_dir.setdefault(r["dir"], []).append(r)
    return by_dir, starts


def load_minimums(logdir):
    try:
        cfg = json.load(open(os.path.join(logdir, "config_used.json")))
        # CTRL-02: the controller writes the floor it really uses (a share of the start limit, or the configured
        # minimum if higher); older logs only have the configured minimum
        return {k: float(cfg.get(f"effective_min_{k}_mbit") or cfg[f"min_{k}_mbit"]) for k in ("down", "up")}
    except (OSError, ValueError, KeyError):
        return {}


def check_dir(rows, minimum, mode, start=None):
    """Pure: one direction's ticks -> list of (id, status, text) plus summary numbers. `start` = the limit at controller
    start (CTRL-02: with --last-s the window may begin AFTER a collapse; measuring from the already-low limit there made
    I1/I2 pass on 5 Dec). Defaults to the first scored tick."""
    out = []
    start = start if start is not None else rows[0]["rate_mbit"]
    lims = [r["rate_mbit"] for r in rows]
    ach = [r["achieved_mbit"] for r in rows]
    secs = (rows[-1]["t"] - rows[0]["t"]) if len(rows) > 1 else 0.0
    low = min(lims)
    at_min = sum(1 for x in lims if minimum is not None and x <= minimum + EPS)
    tick_s = secs / max(1, len(rows) - 1)
    summary = {"seconds": round(secs, 1), "ticks": len(rows), "start_mbit": start, "lowest_mbit": low,
               "end_mbit": lims[-1], "mean_traffic_mbit": round(sum(ach) / len(ach), 2),
               "seconds_at_minimum": round(at_min * tick_s, 1),
               "cuts": sum(1 for a, b in zip(lims, lims[1:]) if b < a - EPS)}

    if mode == "idle":
        share = sum(1 for x in lims if x >= KEEP * start - EPS) / len(lims)
        out.append(("I1", "PASS" if share >= SHARE_OK else "FAIL",
                    f"{share:.1%} of ticks at >= {KEEP:.0%} of the start limit {start:.2f} Mbit/s (need {SHARE_OK:.0%})"))
        out.append(("I2", "PASS" if low >= NEVER_BELOW * start - EPS else "FAIL",
                    f"lowest limit {low:.2f} Mbit/s = {low / start:.0%} of start (need >= {NEVER_BELOW:.0%})"))
        if minimum is None:
            out.append(("I3", "SKIP", "config_used.json missing: minimum unknown"))
        else:
            out.append(("I3", "PASS" if at_min == 0 else "FAIL",
                        f"{summary['seconds_at_minimum']} s at the minimum {minimum:.2f} Mbit/s (need 0)"))
        load = summary["mean_traffic_mbit"] / start if start else 0
        out.append(("I4", "PASS" if load <= IDLE_MAX_LOAD else "INCONCLUSIVE",
                    f"mean traffic {summary['mean_traffic_mbit']:.2f} Mbit/s = {load:.0%} of start "
                    f"(idle means <= {IDLE_MAX_LOAD:.0%}; above that this is not an idle run)"))

    pairs = [(a, b) for a, b in zip(lims, lims[1:]) if a > 0]
    wa, wb = min(pairs, key=lambda p: p[1] / p[0], default=(1.0, 1.0))
    txt = f"largest one-tick cut keeps {wb / wa:.0%} of the old limit (need >= {MAX_CUT:.0%})"
    if wb < wa:
        txt += f" [{wa:.2f} -> {wb:.2f} Mbit/s]"
    out.append(("C1", "PASS" if all(b >= MAX_CUT * a - EPS for a, b in pairs) else "FAIL", txt))

    bad, n_slower = [], 0
    last_jump = None
    for i, r in enumerate(rows):
        act = r.get("action") or ""
        if act.startswith("line looks faster"):
            last_jump = r["t"]
        if not act.startswith("line slower") or i == 0:
            continue
        n_slower += 1
        if last_jump is not None and r["t"] - last_jump < JUMP_VERIFY_S:
            continue
        old = rows[i - 1]["rate_mbit"]
        peak = max(x["achieved_mbit"] for x in rows[:i + 1] if x["t"] >= r["t"] - PEAK_WINDOW_S)
        if peak < SLOWER_NEEDS_BUSY * old - EPS:
            bad.append(f"t={r['t']:.1f} peak {peak:.2f} < {SLOWER_NEEDS_BUSY:.0%} of {old:.2f}")
    out.append(("C2", "PASS" if not bad else "FAIL",
                f"{n_slower} 'line slower' cuts, {len(bad)} without a busy line" + (": " + "; ".join(bad[:3]) if bad else "")))
    return out, summary


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("logdir", help="controller log folder, e.g. /run/veriqos/logs or a copy of it")
    p.add_argument("--mode", choices=["idle", "busy"], required=True)
    p.add_argument("--last-s", type=float, help="only score the last N seconds of the log")
    p.add_argument("--min-s", type=float, default=0, help="report NO DATA if a direction has fewer seconds than this")
    p.add_argument("--json", help="also write the result to this file")
    a = p.parse_args(argv)

    by_dir, starts = load_ticks(a.logdir, a.last_s)
    mins = load_minimums(a.logdir)
    report, statuses = {"mode": a.mode, "logdir": os.path.abspath(a.logdir), "directions": {}}, []
    print(f"CTRL-01 live check ({a.mode}) on {a.logdir}")
    for name in ("down", "up"):
        rows = by_dir.get(name, [])
        if len(rows) < 2 or rows[-1]["t"] - rows[0]["t"] < a.min_s:
            print(f"\n[{name}] NO DATA ({len(rows)} ticks)")
            statuses.append("NO DATA")
            report["directions"][name] = {"status": "NO DATA"}
            continue
        checks, summary = check_dir(rows, mins.get(name), a.mode, start=starts.get(name))
        print(f"\n[{name}] {summary['seconds']:.0f} s, start {summary['start_mbit']:.2f}, lowest {summary['lowest_mbit']:.2f}, "
              f"end {summary['end_mbit']:.2f} Mbit/s, mean traffic {summary['mean_traffic_mbit']:.2f} Mbit/s, "
              f"{summary['cuts']} cuts, {summary['seconds_at_minimum']} s at minimum")
        for cid, st, txt in checks:
            print(f"  {st:<12} {cid}  {txt}")
            statuses.append(st)
        report["directions"][name] = {"summary": summary, "checks": [dict(id=c, status=s, text=t) for c, s, t in checks]}
    overall = ("FAIL" if "FAIL" in statuses else
               "INCONCLUSIVE" if ("INCONCLUSIVE" in statuses or "NO DATA" in statuses) else "PASS")
    report["overall"] = overall
    print(f"\nOVERALL: {overall}")
    if a.json:
        with open(a.json, "w") as f:
            json.dump(report, f, indent=2)
    return {"PASS": 0, "FAIL": 1}.get(overall, 2)


if __name__ == "__main__":
    sys.exit(main())
