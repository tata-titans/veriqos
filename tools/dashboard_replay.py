#!/usr/bin/env python3
"""Replay a recorded dashboard session (tools/dashboard_lab_check.sh -> snapshots.jsonl) for UI checks.

Serves the real dashboard page and answers every API call from the recorded snapshots, stepping one snapshot
per 2 s of wall time. Everything shown is marked REPLAYED (data_kind). Write calls (priority, marks, aliases)
are answered with a stub and change nothing. For browser checks the page clock is expected to be shifted to the
recording time (the check script does this); otherwise graphs show the recording's own timestamps.

  python3 tools/dashboard_replay.py RUNDIR [--port 8099] [--speed 1]
"""
import argparse, json, os, sys, time, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGES = {"/": "dashboard.html", "/dashboard": "dashboard.html", "/dashboard-v2.js": "dashboard-v2.js", "/theme.css": "theme.css",
         "/queues": "queues.html"}


def load(rundir):
    snaps = [json.loads(l) for l in open(os.path.join(rundir, "snapshots.jsonl"))]
    if not snaps:
        sys.exit("no snapshots")
    return snaps


def mark(body):
    if isinstance(body, dict):
        if "data_kind" in body:
            body["data_kind"] = "replayed (" + str(body["data_kind"]) + ")"
        tp = body.get("topology")
        if isinstance(tp, dict) and "data_kind" in tp:
            tp["data_kind"] = "replayed (" + str(tp["data_kind"]) + ")"
    return body


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("rundir"); p.add_argument("--port", type=int, default=8099)
    p.add_argument("--speed", type=float, default=1.0); p.add_argument("--start", type=int, default=0,
                                                                         help="first snapshot index")
    p.add_argument("--hold", type=int, default=None, help="always serve this snapshot index (for screenshots)")
    a = p.parse_args()
    snaps = load(a.rundir)
    t0 = time.time()

    def cur():
        if a.hold is not None:
            return snaps[min(a.hold, len(snaps) - 1)]
        i = a.start + int((time.time() - t0) * a.speed / 2.0)
        return snaps[min(i, len(snaps) - 1)]

    class H(BaseHTTPRequestHandler):
        def log_message(self, *x):
            pass

        def send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else (json.dumps(body).encode() if ctype == "application/json" else str(body).encode())
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            if u.path in PAGES:
                with open(os.path.join(HERE, "veriqos", PAGES[u.path]), "rb") as f:
                    return self.send(200, f.read(), "text/javascript" if u.path.endswith(".js") else "text/html")
            s, qs = cur(), urllib.parse.parse_qs(u.query)
            arg = lambda k, d=None: qs.get(k, [d])[0]
            key = {"/metrics": "/metrics?since=0", "/queue-view": "/queue-view?since=0"}.get(u.path, u.path)
            if u.path == "/history":
                key = "/history?window=10m"
            if u.path in ("/device", "/device-history"):
                key = f"{u.path}?id={arg('id', '')}"
            if u.path == "/queue-state":
                return self.send(200, {"t": s["t"], "device_probe": {"host": arg("host"), "lan_rtt_ms": None,
                                                                     "detail": "replay: no live ping"},
                                       "queues": {}, "flows": [], "errors": [], "status": s["/status"][1]})
            if u.path == "/export":
                return self.send(404, {"error": "export is not replayed; see export.csv / export.json in the run folder"})
            if key not in s:
                return self.send(404, {"error": f"not recorded: {key}"})
            code, body = s[key]
            body = json.loads(json.dumps(body))
            if u.path == "/metrics" and isinstance(body, dict):
                since = float(arg("since", "0") or 0)
                body["points"] = [x for x in body["points"] if x["t"] > since]
            if u.path == "/queue-view" and isinstance(body, dict):
                since = float(arg("since", "0") or 0)
                body["series"] = {k: [x for x in v if x["t"] > since] for k, v in body["series"].items()}
            return self.send(code or 502, mark(body))

        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0) or 0)
            self.rfile.read(n)
            return self.send(200, {"status": "replay: nothing changed", "t": cur()["t"], "ledger_id": "-"})

        do_DELETE = do_POST

    print(f"replaying {len(snaps)} snapshots from {a.rundir} on http://127.0.0.1:{a.port}/ (first t={snaps[0]['t']:.0f})")
    ThreadingHTTPServer(("127.0.0.1", a.port), H).serve_forever()


if __name__ == "__main__":
    main()
