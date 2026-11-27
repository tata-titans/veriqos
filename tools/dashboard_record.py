#!/usr/bin/env python3
"""Record a dashboard session: every 2 s, every dashboard endpoint (+ each device's detail), and optionally the raw
`tc -s -j qdisc show` and `nft -j list table inet veriqos` next to it, so tools/dashboard_check_report.py can
compare the page with the kernel. Read-only: it only sends GET requests.

  python3 tools/dashboard_record.py --api http://10.42.0.1:8080 --out ~/vq-run --duration 300
  sudo python3 tools/dashboard_record.py --api http://10.42.0.1:8080 --out ~/vq-run --duration 300 --tc ap0,wlo1 --nft
      (run ON the gateway laptop to include the kernel reads)
At the end it saves the CSV and JSON export of the last 10 minutes.
"""
import argparse, json, os, subprocess, time, urllib.request

PATHS = ("/info", "/status", "/metrics?since=0", "/devices", "/queue-view?since=0", "/priority", "/run", "/health",
         "/receipts", "/flows", "/settings", "/history?window=10m")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--api", default="http://127.0.0.1:8080"); p.add_argument("--out", required=True)
    p.add_argument("--duration", type=float, default=300); p.add_argument("--every", type=float, default=2.0)
    p.add_argument("--tc", default="", help="comma-separated interfaces to read with tc (gateway only)")
    p.add_argument("--nft", action="store_true", help="also read nft -j list table inet veriqos (gateway only)")
    a = p.parse_args()
    out = os.path.expanduser(a.out)
    os.makedirs(out, exist_ok=True)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def get(path):
        try:
            with opener.open(a.api.rstrip("/") + path, timeout=4) as r:
                body = r.read().decode()
                return r.status, (json.loads(body) if "json" in r.headers.get("Content-Type", "") else body)
        except Exception as e:
            return getattr(e, "code", 0), str(e)

    devs = [d for d in a.tc.split(",") if d]
    n, t_end = 0, time.time() + a.duration
    with open(os.path.join(out, "snapshots.jsonl"), "w") as f:
        while time.time() < t_end:
            t = time.time()
            snap = {"t": t}
            for path in PATHS:
                snap[path] = get(path)
            dv = snap["/devices"][1].get("devices", []) if isinstance(snap["/devices"][1], dict) else []
            for d in dv:
                snap["/device?id=" + d["id"]] = get("/device?id=" + d["id"] + "&window=10m")
                snap["/device-history?id=" + d["id"]] = get("/device-history?id=" + d["id"] + "&window=10m")
            for dev in devs:
                snap["tc:" + dev] = subprocess.run(["tc", "-s", "-j", "qdisc", "show", "dev", dev],
                                                   capture_output=True, text=True).stdout
            if a.nft:
                snap["nft"] = subprocess.run(["nft", "-j", "list", "table", "inet", "veriqos"],
                                             capture_output=True, text=True).stdout
            f.write(json.dumps(snap) + "\n"); f.flush()
            n += 1
            time.sleep(max(0.1, a.every - (time.time() - t)))
    for fmt in ("csv", "json"):
        code, body = get(f"/export?window=10m&format={fmt}")
        with open(os.path.join(out, f"export.{fmt}"), "w") as f:
            f.write(body if isinstance(body, str) else json.dumps(body))
    print(f"recorded {n} snapshots in {out}")


if __name__ == "__main__":
    main()
