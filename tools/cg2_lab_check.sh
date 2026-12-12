#!/usr/bin/env bash
# Real-kernel check of the two-player cloud game test (run inside tools/userns.sh): namespace lab, the REAL controller
# with CAKE, the emulated line (tools/wan_cap.sh on the router's WAN) stepping 50 -> 10 -> 50, two player devices that
# join, download for real and report like the /cloudgame page, a start from the API, dumps, the report.
set -uo pipefail
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY all_proxy ALL_PROXY
HERE=$(cd "$(dirname "$0")/.." && pwd); cd "$HERE"
OUT=${1:-/tmp/cg2out}; mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd)
LINE="PLAN_DOWN_MBIT=100 PLAN_UP_MBIT=3"     # the lab line = the "phone": fast down, slow up (lab.sh only: the
                                             # controller would take these as its plan speeds)
nsx() { ip netns exec "$@"; }
env $LINE ./lab.sh up >/dev/null || { echo "lab up failed"; exit 1; }
env $LINE ./lab.sh mode veriqos >/dev/null
unset PLAN_DOWN_MBIT PLAN_UP_MBIT
cat > "$OUT/config.json" <<EOF
{"name": "lab-cg2", "label": "namespace lab · cloud game check (EMULATED)", "plan_down_mbit": 50, "plan_up_mbit": 1.6,
 "min_down_mbit": 1, "min_up_mbit": 0.5, "floor_of_start": 0.05, "down_dev": "lan0", "up_dev": "wan0", "lan_dev": "lan0",
 "lan_prefixes": ["10.0.1.0/24", "fd00:1::/64"], "probe": {"mode": "veriqos", "reflector": "198.51.100.10", "src": "198.51.100.1"},
 "marker": "tc", "detect": {"enabled": true, "auto_protect": false, "side": "wan"}, "api_bind": "0.0.0.0",
 "state_dir": "$OUT/state", "dataset_dir": "$OUT/data", "inventory": {"leases": "$OUT/no-leases"}}
EOF
nsx vq-rtr env WAN_DEV=wan0 tools/wan_cap.sh on 50 > "$OUT/wan_cap_on.txt" 2>&1 || { echo "wan_cap on failed"; cat "$OUT/wan_cap_on.txt"; }
nsx vq-srv python3 veriqos/probe.py echo >/dev/null 2>&1 &
nsx vq-srv python3 veriqos/probe.py vserver >/dev/null 2>&1 &
nsx vq-srv python3 -c '
import http.server, socketserver
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Type", "application/octet-stream"); self.end_headers()
        try:
            while True: self.wfile.write(b"x" * 65536)
        except OSError: pass
socketserver.ThreadingTCPServer.allow_reuse_address = True
socketserver.ThreadingTCPServer(("198.51.100.10", 8000), H).serve_forever()' >/dev/null 2>&1 &
nsx vq-rtr python3 veriqos/controller.py --config "$OUT/config.json" --logdir "$OUT/logs" > "$OUT/controller.out" 2>&1 &
for i in $(seq 20); do nsx vq-rtr curl -s -m 1 http://127.0.0.1:8080/health >/dev/null && break; sleep 0.5; done
echo "controller up after ~$((i / 2)) s; settings: $(nsx vq-rtr curl -s http://127.0.0.1:8080/settings | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["plan_mbit"], d["floor_mbit"])')"
nsx vq-home python3 "$HERE/tools/cg2_lab_players.py" "$OUT" > "$OUT/players.log" 2>&1
echo "--- players / run log"; tail -25 "$OUT/players.log"
echo "--- per setup: VeriQoS download limit and the game's lab round trip, normal line vs slow line"
python3 - "$OUT" <<'PY'
import csv, glob, json, os, statistics, sys
out = sys.argv[1]
d = sorted(glob.glob(os.path.join(out, "veriqos-runs", "test-labcg2-*")))[-1]
ph = json.load(open(os.path.join(d, "phases.json")))
smp = [json.loads(x) for x in open(os.path.join(d, "samples.jsonl"))]
game = {}
for r in ("p1", "p2"):
    with open(os.path.join(out, f"game-{r}.csv"), newline="") as f:
        game[r] = [(float(x["t_send"]), float(x["t_recv"]) - float(x["t_send"])) for x in csv.DictReader(f) if x["t_recv"]]
for p in ph:
    for name, a, b in (("normal", 5, 10), ("SLOW 10", 13, 20), ("back 50", 22, 30)):
        t0, t1 = p["t_switch"] + a, p["t_switch"] + b
        lim = [s["limits_mbit"]["down"] for s in smp if s["phase"] == p["phase"] and t0 <= s["t"] < t1
               and (s.get("limits_mbit") or {}).get("down") is not None and (s.get("policy") or {}).get("experiment") != "none"]
        rtt = {r: [v for t, v in game[r] if t0 <= t < t1] for r in game}
        print(f"  {p['arm']:5s} {name:8s} limit {statistics.median(lim) if lim else '-':>6}  game RTT median ms: "
              + "  ".join(f"{r} {statistics.median(v) * 1000:6.1f}" if v else f"{r} -" for r, v in rtt.items()))
print("  run folder:", d)
PY
echo "--- wan_cap rate calls (decisions)"; grep -c . "$OUT/logs/decisions.jsonl" 2>/dev/null
grep -h '"experiment"' "$OUT/logs/decisions.jsonl" 2>/dev/null | python3 -c '
import json,sys
for l in sys.stdin:
    d=json.loads(l); print(" ", d.get("summary") or d.get("text") or str(d)[:160])' | head -12
echo "--- tc on the emulated line now"; nsx vq-rtr tc qdisc show dev ifbvq0
./lab.sh down >/dev/null 2>&1 || true
