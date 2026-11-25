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
from marker import Marker

STALE_S = 2.0
POLL_S = 0.25


def tc_rate(dev, kbit):
    r = subprocess.run(["tc", "qdisc", "change", "dev", dev, "root", "cake", "bandwidth", f"{int(kbit)}kbit"],
                       capture_output=True, text=True)
    return r.returncode == 0, r.stderr.strip()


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
    while running[0]:
        time.sleep(POLL_S)
        try:
            hb = json.load(open(hb_path))
        except (OSError, ValueError):
            hb = None                       # no file yet, or controller stopped cleanly (file removed)
        now = time.time()
        if hb:
            if hb["t"] != (last or {}).get("t"):
                last, last_seen = hb, now
                if tripped:
                    tripped = False
                    write("recovered", f"{time.strftime('%H:%M:%S')} watchdog: controller heartbeat is back "
                                       f"(pid {hb['pid']}) -> controller in charge again")
            if not tripped and last_seen and now - last_seen > STALE_S:
                t0 = time.perf_counter()
                done = []
                for k in ("down", "up"):
                    kbit = min(safe[k], last["rates_kbit"].get(k, safe[k]))
                    ok, err = tc_rate(devs[k], kbit)
                    done.append(f"{k} {kbit/1000:.1f} Mbit/s" + ("" if ok else f" (FAILED: {err})"))
                m = Marker(cfg["marker"], devs["down"], devs["up"])
                m.clear_all()
                tripped = True
                write("failsafe", f"{time.strftime('%H:%M:%S')} watchdog: no controller heartbeat for "
                                  f"{now - last_seen:.1f} s -> SAFE fixed limits ({', '.join(done)}), priorities removed",
                      silent_s=round(now - last_seen, 2), act_ms=round((time.perf_counter() - t0) * 1000, 1))
        else:
            last_seen = None if not tripped else last_seen
    write("stop", f"{time.strftime('%H:%M:%S')} watchdog stopped")


if __name__ == "__main__":
    main()
