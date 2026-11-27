#!/usr/bin/env bash
# Dashboard lab check: real CAKE + nftables + the real controller in the namespace lab, with three EMULATED
# home clients that have their own MAC addresses (macvlan), so the device inventory sees three devices:
#   vq-c1  10.0.1.31 + fd00:1::31   video call (UDP, ~2.5 Mbit/s down) + IPv6 pings (v4/v6 identity merge)
#   vq-c2  10.0.1.32                sustained download (iperf3 -R, 4 streams)
#   vq-c3  10.0.1.33                idle after one ping (connected but not transferring)
# Scenario (about 140 s): baseline -> load -> manual priority for the call laptop (1 min, expires) -> known line
# step 20 -> 10 Mbit/s -> pushed bad limit (self-check must roll it back) -> line back to 20 Mbit/s.
# Every 2 s it records each dashboard endpoint and the raw `tc -s -j qdisc show` next to it.
#
#   sudo ./tools/dashboard_lab_check.sh OUTDIR                 (or without sudo: ./tools/userns.sh ./tools/dashboard_lab_check.sh OUTDIR)
#
# Everything here is EMULATED (lab line, lab internet, macvlan clients). It checks the dashboard plumbing
# against the real kernel, not Wi-Fi behaviour: there is no Wi-Fi association data in the lab.
set -euo pipefail
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY all_proxy ALL_PROXY   # lab addresses are local
HERE=$(cd "$(dirname "$0")/.." && pwd)
OUT=${1:?give an output folder}
mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd)
IPERF3=${IPERF3:-iperf3}
DUR=${DUR:-140}
export PLAN_DOWN_MBIT=20 PLAN_UP_MBIT=4
cd "$HERE"
nsx() { ip netns exec "$@"; }

./lab.sh up >/dev/null
./lab.sh mode veriqos >/dev/null
for i in 1 2 3; do
  ns=vq-c$i
  ip netns add $ns; ip -n $ns link set lo up
  ip -n vq-home link add c$i link eth0 type macvlan mode bridge
  ip -n vq-home link set c$i netns $ns
  ip -n $ns addr add 10.0.1.3$i/24 dev c$i
  ip -n $ns link set c$i up
  ip -n $ns route add default via 10.0.1.1
done
ip -n vq-c1 addr add fd00:1::31/64 dev c1 nodad 2>/dev/null || true
ip -n vq-c1 -6 route add default via fd00:1::1 2>/dev/null || true

cat > "$OUT/config.json" <<EOF
{"name": "lab-dashboard", "label": "namespace lab · dashboard check (EMULATED)", "plan_down_mbit": 20, "plan_up_mbit": 4,
 "min_down_mbit": 2, "min_up_mbit": 1, "down_dev": "lan0", "up_dev": "wan0", "lan_dev": "lan0",
 "lan_prefixes": ["10.0.1.0/24", "fd00:1::/64"], "probe": {"mode": "veriqos", "reflector": "198.51.100.10", "src": "198.51.100.1"},
 "marker": "nft", "detect": {"enabled": true, "auto_protect": false, "side": "wan"}, "api_bind": "0.0.0.0",
 "history": "$OUT/history.sqlite", "state_dir": "$OUT/state", "inventory": {"leases": "$OUT/no-leases"}}
EOF
nsx vq-srv python3 veriqos/probe.py echo >/dev/null 2>&1 &
nsx vq-srv python3 veriqos/probe.py vserver >/dev/null 2>&1 &
nsx vq-srv "$IPERF3" -s -B 198.51.100.10 >/dev/null 2>&1 &
nsx vq-rtr python3 veriqos/controller.py --config "$OUT/config.json" --logdir "$OUT/logs" > "$OUT/controller.out" 2>&1 &
sleep 0.5
nsx vq-rtr python3 veriqos/watchdog.py --config "$OUT/config.json" --state-dir "$OUT/state" --logdir "$OUT/logs" > "$OUT/watchdog.out" 2>&1 &
sleep 3

nsx vq-rtr python3 - "$OUT" "$DUR" <<'PY' &
import json, subprocess, sys, time, urllib.request
out, dur = sys.argv[1], float(sys.argv[2])
f = open(f"{out}/snapshots.jsonl", "w")
def get(path):
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080" + path, timeout=3) as r:
            body = r.read().decode()
            return r.status, (json.loads(body) if "json" in r.headers.get("Content-Type", "") else body)
    except Exception as e:
        return getattr(e, "code", 0), str(e)
t_end = time.time() + dur
while time.time() < t_end:
    t = time.time()
    snap = {"t": t}
    for p in ("/info", "/status", "/metrics?since=0", "/devices", "/queue-view?since=0", "/priority", "/run", "/health",
              "/receipts", "/flows", "/settings", "/history?window=10m"):
        snap[p] = get(p)
    devs = snap["/devices"][1].get("devices", []) if isinstance(snap["/devices"][1], dict) else []
    for d in devs:
        snap["/device?id=" + d["id"]] = get("/device?id=" + d["id"] + "&window=10m")
        snap["/device-history?id=" + d["id"]] = get("/device-history?id=" + d["id"] + "&window=10m")
    for dev in ("lan0", "wan0"):
        snap["tc:" + dev] = subprocess.run(["tc", "-s", "-j", "qdisc", "show", "dev", dev], capture_output=True, text=True).stdout
    snap["nft"] = subprocess.run(["nft", "-j", "list", "table", "inet", "veriqos"], capture_output=True, text=True).stdout
    f.write(json.dumps(snap) + "\n"); f.flush()
    time.sleep(max(0.1, 2.0 - (time.time() - t)))
code, body = get("/export?window=10m&format=csv")
open(f"{out}/export.csv", "w").write(body if isinstance(body, str) else json.dumps(body))
code, body = get("/export?window=10m&format=json")
open(f"{out}/export.json", "w").write(json.dumps(body) if not isinstance(body, str) else body)
PY
REC=$!

api() { nsx vq-rtr curl -s -m 4 -H 'Content-Type: application/json' "$@"; echo; }
ev() { api -X POST http://127.0.0.1:8080/run/event -d "$1" >> "$OUT/actions.log"; }
log() { echo "$(date +%T) $*" >> "$OUT/actions.log"; }

log "phase baseline; idle client pings once; call starts"
ev '{"kind":"phase","phase":"baseline","who":"lab-check"}'
nsx vq-c3 ping -c 2 -W 1 10.0.1.1 >/dev/null || true
nsx vq-c1 ping -6 -i 1 -c "$DUR" 2001:db8::10 >/dev/null 2>&1 &
nsx vq-c1 python3 veriqos/probe.py video --dst 198.51.100.10 --src 10.0.1.31 --duration "$DUR" --out "$OUT/video.csv" >/dev/null 2>&1 &
nsx vq-c1 python3 tools/vq_client_probe.py --gateway 10.0.1.1 --internet 198.51.100.10 --api http://10.0.1.1:8080 > "$OUT/client_probe.log" 2>&1 &
sleep 8
log "reach check from the call laptop: $(nsx vq-c1 curl -s -m 3 -o /dev/null -w '%{http_code}' http://10.0.1.1:8080/info || echo failed)"
log "load start: download on c2"
ev '{"kind":"phase","phase":"call + download","who":"lab-check"}'
ev '{"kind":"load_start","who":"lab-check","note":"iperf3 -R -P 4 from 10.0.1.32"}'
ev '{"kind":"demand","hosts":["10.0.1.32"],"who":"lab-check"}'
nsx vq-c2 "$IPERF3" -c 198.51.100.10 -B 10.0.1.32 -R -P 4 -t $((DUR - 20)) > "$OUT/iperf3.log" 2>&1 &
sleep 6
log "manual priority for the call laptop, 1 min"
api -X POST http://127.0.0.1:8080/intent -d '{"hosts":["10.0.1.31"],"minutes":1,"who":"lab-check"}' >> "$OUT/actions.log"
sleep 20
log "rollback test: push a limit 20% above the line (the dashboard's demo button)"
ev '{"kind":"phase","phase":"rollback test","who":"lab-check"}'
api -X POST http://127.0.0.1:8080/policy -d '{"autorate":false,"down_mbit":24,"who":"lab-check"}' >> "$OUT/actions.log"
sleep 10
api -X POST http://127.0.0.1:8080/policy -d '{"autorate":true,"who":"lab-check"}' >> "$OUT/actions.log"   # in case it was kept
sleep 6
step() {   # mark first (with the time of the change), then change the emulated line
  ev "{\"kind\":\"line_step\",\"line_mbit\":$1,\"direction\":\"down\",\"t\":$(date +%s.%N | cut -c1-14),\"who\":\"lab-check\"}"
  ./lab.sh wan "$1" 4 >/dev/null
}
log "known line step 20 -> 10 Mbit/s"
ev '{"kind":"phase","phase":"line step","who":"lab-check"}'
step 10
sleep 35
log "line back to 20 Mbit/s"
step 20
ev '{"kind":"phase","phase":"recovery","who":"lab-check"}'
wait $REC || true
log "done"
cp "$OUT/logs/decisions.jsonl" "$OUT/" 2>/dev/null || true
./lab.sh down >/dev/null 2>&1 || true
for i in 1 2 3; do ip netns del vq-c$i 2>/dev/null || true; done
echo "recorded $(wc -l < "$OUT/snapshots.jsonl") snapshots in $OUT"
