#!/bin/sh
# VeriQoS on a REAL router (Ubuntu laptop router or OpenWrt). POSIX sh, so it also runs on OpenWrt's ash.
#
#   sudo ./router/veriqos-router.sh check-reflectors configs/laptop-router.json   which servers answer ICMP timestamps?
#   sudo ./router/veriqos-router.sh start  configs/laptop-router.json              CAKE on, controller + watchdog on
#   sudo ./router/veriqos-router.sh status configs/laptop-router.json              what VeriQoS sees right now
#   sudo ./router/veriqos-router.sh stop   configs/laptop-router.json              everything off, router back to normal
#
# Same controller code as the lab; only the config file differs.
set -eu
HERE=$(cd "$(dirname "$0")/.." && pwd)
CMD=${1:-help}; CFG=${2:-}
[ "$(id -u)" -eq 0 ] || { echo "Run as root (sudo)"; exit 1; }
[ "$CMD" = help ] && { sed -n '2,10p' "$0"; exit 0; }
[ -n "$CFG" ] && [ -f "$CFG" ] || { echo "Give a config file, e.g. configs/laptop-router.json"; exit 1; }
CFG="$(cd "$(dirname "$CFG")" && pwd)/$(basename "$CFG")"

# read the config once (python prints shell assignments)
eval "$(cd "$HERE" && python3 -c "
import sys, shlex; sys.path.insert(0, 'veriqos'); import config as C
c = C.load(sys.argv[1])
for k in ('down_dev','up_dev','cake_down_opts','cake_up_opts','state_dir','plan_down_mbit','plan_up_mbit','api_port'):
    print(f'{k.upper()}={shlex.quote(str(c[k]))}')
" "$CFG")"
LOGDIR="$STATE_DIR/logs"

start() {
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
  kill -0 "$(cat "$STATE_DIR/controller.pid")" 2>/dev/null && echo "VeriQoS running. Logs: $LOGDIR" \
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

case $CMD in
  start) start;;
  stop) stop;;
  status) python3 -c "
import json, urllib.request
print(json.dumps(json.load(urllib.request.urlopen('http://127.0.0.1:$API_PORT/status', timeout=3)), indent=2))";;
  check-reflectors) cd "$HERE" && python3 tools/check_reflectors.py --config "$CFG";;
  *) sed -n '2,10p' "$0";;
esac
