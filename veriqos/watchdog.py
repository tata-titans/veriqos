#!/usr/bin/env python3
"""VeriQoS fail-safe watchdog. A tiny separate program with one job.

The controller writes a heartbeat file 5 times a second. If the heartbeat stops
for more than 2 s (controller crashed, killed, or hung), the watchdog:
  1. sets CAKE to a fixed SAFE speed limit in both directions
     (the lower of: the controller's last limit, and the configured safe limit,
     by default 18% of the plan - the "always safe, wastes speed" setting), and
  2. removes every priority rule (back to plain fair sharing),
and writes a receipt. When a heartbeat appears again (controller restarted),
it writes a second receipt and goes back to watching. It never raises a limit.

  python3 watchdog.py --config configs/lab.json --state-dir results/x --logdir results/x
"""
import argparse, json, os, signal, subprocess, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config as CFG
from marker import Marker, TC_PRIO

STALE_S = 2.0
POLL_S = 0.25


def tc_rate(dev, kbit):
    r = subprocess.run(["tc", "qdisc", "change", "dev", dev, "root", "cake", "bandwidth", f"{int(kbit)}kbit"],
                       capture_output=True, text=True)
    return r.returncode == 0, r.stderr.strip()


def enforce(cfg, devs, rates):
    errors = []
    for key, dev in devs.items():
        try:
            ok, error = tc_rate(dev, rates[key])
        except OSError as exc:
            ok, error = False, str(exc)
        if not ok:
            errors.append(f"{dev}: {error}")
    try:
        marker = Marker(cfg["marker"], devs["down"], devs["up"])
        ok, error = marker.clear_all()
        if not ok:
            errors.append(f"priority cleanup: {error}")
        # tc deletion tolerates absent filters. Check that our priorities are actually gone.
        if cfg["marker"] == "tc":
            for dev in devs.values():
                rows = subprocess.check_output(["tc", "-j", "filter", "show", "dev", dev, "parent", "1:"])
                if any(str(row.get("pref")) in TC_PRIO.values() for row in json.loads(rows)):
                    errors.append(f"{dev}: priority filter still present")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        errors.append(f"priority cleanup: {exc}")
    return errors


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config")
    p.add_argument("--state-dir")
    p.add_argument("--logdir", default=".")
    a = p.parse_args()
    cfg = CFG.load(a.config)
    state = a.state_dir or cfg["state_dir"]
    os.makedirs(a.logdir, exist_ok=True)
    hb_path = os.path.join(state, "heartbeat.json")
    log = open(os.path.join(a.logdir, "watchdog.jsonl"), "a")
    safe = {"down": cfg["failsafe_down_mbit"] * 1000, "up": cfg["failsafe_up_mbit"] * 1000}
    devs = {"down": cfg["down_dev"], "up": cfg["up_dev"]}
    running = [True]
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: running.__setitem__(0, False))

    def write(event, receipt, **kw):
        log.write(json.dumps({"t": round(time.time(), 3), "event": event, "receipt": receipt, **kw}) + "\n")
        log.flush()

    write("start", f"{time.strftime('%H:%M:%S')} watchdog watching {hb_path} "
                   f"(safe limits {safe['down']/1000:g}/{safe['up']/1000:g} Mbit/s)")
    tripped, last_seen, last = False, None, None
    retry_at, previous_errors = 0.0, []
    while running[0]:
        time.sleep(POLL_S)
        try:
            with open(hb_path) as heartbeat:
                hb = json.load(heartbeat)
        except (OSError, ValueError):
            hb = None                       # no file yet, or controller stopped cleanly (file removed)
        now = time.monotonic()
        if hb:
            if hb["t"] != (last or {}).get("t"):
                last, last_seen = hb, now
                if tripped or previous_errors:
                    retry_at, previous_errors = 0.0, []
                    tripped = False
                    write("recovered", f"{time.strftime('%H:%M:%S')} watchdog: controller heartbeat is back "
                                       f"(pid {hb['pid']}) -> controller in charge again")
            if not tripped and last_seen is not None and now - last_seen > STALE_S and now >= retry_at:
                t0 = time.perf_counter()
                rates = {k: int(min(safe[k], last["rates_kbit"].get(k, safe[k]))) for k in devs}
                errors = enforce(cfg, devs, rates)
                duration = round((time.perf_counter() - t0) * 1000, 1)
                if errors:
                    retry_at = now + 1.0
                    if errors != previous_errors:
                        write("failsafe_failed", "Incomplete fallback; retrying: " + "; ".join(errors),
                              errors=errors, act_ms=duration)
                    previous_errors = errors
                else:
                    tripped = True
                    limits = ", ".join(f"{k} {v/1000:.1f} Mbit/s" for k, v in rates.items())
                    write("failsafe", f"{time.strftime('%H:%M:%S')} watchdog: no controller heartbeat for "
                                      f"{now - last_seen:.1f} s -> SAFE fixed limits ({limits}), priorities removed",
                          rates_kbit=rates, silent_s=round(now - last_seen, 2), act_ms=duration)
        else:
            last_seen = None if not tripped else last_seen
    write("stop", f"{time.strftime('%H:%M:%S')} watchdog stopped")


if __name__ == "__main__":
    main()
