#!/bin/sh
# VeriQoS on a REAL router (Ubuntu laptop router or OpenWrt). POSIX sh, so it also runs on OpenWrt's ash.
#
#   sudo ./router/veriqos-router.sh preflight configs/laptop-router.json          read-only checks before start
#   sudo ./router/veriqos-router.sh check-reflectors configs/laptop-router.json   which servers answer ICMP timestamps?
#   sudo ./router/veriqos-router.sh start  configs/laptop-router.json              CAKE on, controller + watchdog on
#   sudo ./router/veriqos-router.sh status configs/laptop-router.json              what VeriQoS sees right now
#   sudo ./router/veriqos-router.sh stop   configs/laptop-router.json              everything off, router back to normal
#   sudo ./router/veriqos-router.sh reset  configs/laptop-router.json              stop + also kill strays; verify clean
# Never touches NAT/forwarding: on a laptop NetworkManager's hotspot ("shared" mode) keeps doing that.
#
# Same controller code as the lab; only the config file differs.
set -eu
HERE=$(cd "$(dirname "$0")/.." && pwd)
CMD=${1:-help}; CFG=${2:-}
[ "$(id -u)" -eq 0 ] || { echo "Run as root (sudo)"; exit 1; }
[ "$CMD" = help ] && { sed -n '2,13p' "$0"; exit 0; }
[ -n "$CFG" ] && [ -f "$CFG" ] || { echo "Give a config file, e.g. configs/laptop-router.json"; exit 1; }
CFG="$(cd "$(dirname "$CFG")" && pwd)/$(basename "$CFG")"

# read the config once (python prints shell assignments)
eval "$(cd "$HERE" && python3 -c "
import sys, shlex; sys.path.insert(0, 'veriqos'); import config as C
c = C.load(sys.argv[1])
for k in ('down_dev','up_dev','cake_down_opts','cake_up_opts','state_dir','plan_down_mbit','plan_up_mbit','api_port','api_bind'):
    print(f'{k.upper()}={shlex.quote(str(c[k]))}')
" "$CFG")"
LOGDIR="$STATE_DIR/logs"

preflight() {   # read-only; returns non-zero if VeriQoS should not start
  bad=0
  say() { printf '  %-5s %s\n' "$1" "$2"; [ "$1" = FAIL ] && bad=1; return 0; }
  for d in "$DOWN_DEV" "$UP_DEV"; do
    ip link show "$d" >/dev/null 2>&1 && say OK "interface $d exists" || say FAIL "interface $d missing (ip -br link)"
  done
  [ "$(cat /proc/sys/net/ipv4/ip_forward)" = 1 ] && say OK "IPv4 forwarding on (hotspot shares the internet)" \
    || say FAIL "IPv4 forwarding off: is the hotspot running in shared mode? (nmcli device wifi hotspot ...)"
  if command -v nft >/dev/null; then
    nft list tables 2>/dev/null | grep -q 'nm-shared' && say OK "NetworkManager NAT table present (left untouched)" \
      || say WARN "no nm-shared nft table seen (NAT may be iptables-based or not NetworkManager; fine if internet works)"
    nft list tables 2>/dev/null | grep -q 'inet veriqos' && say WARN "table inet veriqos already exists (old run? use reset)"
  else say FAIL "nft missing (sudo ./setup.sh)"; fi
  modprobe sch_cake 2>/dev/null && say OK "CAKE available" || say FAIL "CAKE module missing (sudo ./setup.sh)"
  command -v conntrack >/dev/null && say OK "conntrack present (detector sees home addresses through NAT)" \
    || say WARN "conntrack missing: devices show as the laptop's address (sudo apt-get install conntrack)"
  for d in "$DOWN_DEV" "$UP_DEV"; do
    q=$(tc qdisc show dev "$d" root 2>/dev/null | head -1)
    case "$q" in *cake*) say WARN "$d already has CAKE (old run? use reset)";; *) say OK "$d root queue: ${q:-default}";; esac
  done
  [ -f "$STATE_DIR/controller.pid" ] && kill -0 "$(cat "$STATE_DIR/controller.pid")" 2>/dev/null \
    && say FAIL "a VeriQoS controller is already running (stop it first)"
  ip -4 addr show 2>/dev/null | grep -q "inet $API_BIND/" || [ "$API_BIND" = 0.0.0.0 ] || [ "$API_BIND" = 127.0.0.1 ] \
    && say OK "dashboard address $API_BIND:$API_PORT" || say FAIL "dashboard address $API_BIND is not on this laptop"
  return $bad
}

start() {
  echo "Preflight:"; preflight || { echo "Preflight failed: nothing changed."; exit 1; }
  modprobe sch_cake 2>/dev/null || true
  mkdir -p "$STATE_DIR" "$LOGDIR"
  D=$(python3 -c "print(int(float('$PLAN_DOWN_MBIT')*950))"); U=$(python3 -c "print(int(float('$PLAN_UP_MBIT')*950))")
  # shellcheck disable=SC2086
  tc qdisc replace dev "$DOWN_DEV" root handle 1: cake bandwidth "${D}kbit" $CAKE_DOWN_OPTS
  # shellcheck disable=SC2086
  tc qdisc replace dev "$UP_DEV" root handle 1: cake bandwidth "${U}kbit" $CAKE_UP_OPTS
  echo "CAKE on: $DOWN_DEV (download) ${D} kbit/s, $UP_DEV (upload) ${U} kbit/s"
  nohup python3 "$HERE/veriqos/controller.py" --config "$CFG" --logdir "$LOGDIR" > "$LOGDIR/controller.out" 2>&1 &
  echo $! > "$STATE_DIR/controller.pid"
  nohup python3 "$HERE/veriqos/watchdog.py" --config "$CFG" --logdir "$LOGDIR" > "$LOGDIR/watchdog.out" 2>&1 &
  echo $! > "$STATE_DIR/watchdog.pid"
  sleep 2
  kill -0 "$(cat "$STATE_DIR/controller.pid")" 2>/dev/null && echo "VeriQoS running. Logs: $LOGDIR
Dashboard: http://$API_BIND:$API_PORT/  (from a device on the hotspot)" \
    || { echo "Controller did not start:"; tail -20 "$LOGDIR/controller.out"; exit 1; }
}

stop() {
  for p in controller watchdog; do
    [ -f "$STATE_DIR/$p.pid" ] && kill "$(cat "$STATE_DIR/$p.pid")" 2>/dev/null || true
    rm -f "$STATE_DIR/$p.pid"
  done
  sleep 1
  tc qdisc del dev "$DOWN_DEV" root 2>/dev/null || true
  tc qdisc del dev "$UP_DEV" root 2>/dev/null || true
  nft delete table inet veriqos 2>/dev/null || true
  echo "VeriQoS stopped; router back to its normal queues."
}

reset() {
  stop
  for pat in "veriqos/controller.py --config $CFG" "veriqos/watchdog.py --config $CFG"; do
    pkill -f "$pat" 2>/dev/null || true   # this script's own command line never contains these strings
  done
  sleep 1
  ok=1
  for d in "$DOWN_DEV" "$UP_DEV"; do tc qdisc show dev "$d" root | grep -q cake && { echo "  still CAKE on $d"; ok=0; }; done
  nft list tables 2>/dev/null | grep -q 'inet veriqos' && { echo "  table inet veriqos still there"; ok=0; }
  pgrep -f "[v]eriqos/(controller|watchdog).py" >/dev/null && { echo "  VeriQoS process still running"; ok=0; }
  [ $ok = 1 ] && echo "Clean: no CAKE, no veriqos nft table, no VeriQoS processes. NAT/hotspot untouched." || exit 1
}

case $CMD in
  start) start;;
  stop) stop;;
  reset) reset;;
  preflight) echo "Preflight:"; preflight && echo "Ready." || { echo "Not ready."; exit 1; };;
  status) python3 -c "
import json, urllib.request
h = '$API_BIND' if '$API_BIND' != '0.0.0.0' else '127.0.0.1'
print(json.dumps(json.load(urllib.request.urlopen(f'http://{h}:$API_PORT/status', timeout=3)), indent=2))";;
  check-reflectors) cd "$HERE" && python3 tools/check_reflectors.py --config "$CFG";;
  *) sed -n '2,13p' "$0";;
esac
