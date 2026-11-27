#!/usr/bin/env python3
"""Run as root on Linux: python3 tests/watchdog_kernel.py NEW_RESULT_DIR."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]


def command(*args):
    return subprocess.check_output(args, text=True)


def exercise(out):
    # Only the unshare child calls this; refuse to touch a namespace with existing links.
    assert [link["ifname"] for link in json.loads(command("ip", "-j", "link"))] == ["lo"]
    for dev in ("lan0", "wan0"):
        command("ip", "link", "add", dev, "type", "dummy")
        command("ip", "link", "set", dev, "up")
    command("tc", "qdisc", "add", "dev", "lan0", "root", "handle", "1:", "cake", "bandwidth", "12Mbit")
    command("nft", "add", "table", "inet", "veriqos")
    command("nft", "add", "chain", "inet", "veriqos", "vq_forward")
    command("nft", "add", "rule", "inet", "veriqos", "vq_forward", "meta", "priority", "set", "1:3")
    hb = out / "heartbeat.json"
    heartbeat = {"pid": 123, "t": time.time(), "rates_kbit": {"down": 12000, "up": 19000}}
    hb.write_text(json.dumps(heartbeat))

    def events():
        path = out / "watchdog.jsonl"
        return [json.loads(row) for row in path.read_text().splitlines()] if path.exists() else []

    def wait_for(event):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"watchdog exited {proc.returncode}")
            if any(row["event"] == event for row in events()):
                return
            time.sleep(.05)
        raise AssertionError(f"missing {event}, observed {events()}")

    proc = subprocess.Popen([sys.executable, ROOT / "veriqos/watchdog.py", "--config",
                             ROOT / "configs/lab-realmode.json", "--state-dir", out, "--logdir", out])
    try:
        # The upload qdisc is absent. A partial write must not count as a successful fallback.
        wait_for("failsafe_failed")
        assert not any(row["event"] == "failsafe" for row in events())
        command("tc", "qdisc", "add", "dev", "wan0", "root", "handle", "1:", "cake", "bandwidth", "19Mbit")
        wait_for("failsafe")
        for dev, expected in (("lan0", "12Mbit"), ("wan0", "3600Kbit")):
            qdisc = command("tc", "qdisc", "show", "dev", dev)
            (out / (dev + ".txt")).write_text(qdisc)
            assert "bandwidth " + expected in qdisc, qdisc
        tables = command("nft", "list", "tables")
        (out / "tables.txt").write_text(tables)
        assert "table inet veriqos" not in tables
        heartbeat["t"] = time.time()
        tmp = hb.with_suffix(".tmp")
        tmp.write_text(json.dumps(heartbeat))
        tmp.replace(hb)
        wait_for("recovered")
        print("PASS: partial failure, automatic retry, both kernel rates, priority cleanup and recovery")
    finally:
        proc.terminate()
        proc.wait(timeout=5)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--private":
        exercise(Path(sys.argv[2]))
    elif len(sys.argv) == 2 and os.geteuid() == 0:
        result = Path(sys.argv[1]).resolve()
        result.mkdir(parents=True, exist_ok=False)
        subprocess.run(["unshare", "--net", sys.executable, __file__, "--private", result], check=True)
    else:
        sys.exit(__doc__)
