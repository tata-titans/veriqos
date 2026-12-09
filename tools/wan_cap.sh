#!/usr/bin/env bash
# EMULATED slow internet line on the gateway itself, for the "Prioritise my call" A/B test (docs/INTENT_AB_TEST.md).
#
# Everything arriving FROM the internet on the WAN interface is sent through a netem queue with a fixed rate
# and a deep buffer, like a slow ISP/mobile line with an oversized modem buffer (bufferbloat). VeriQoS's CAKE
# then shapes the home side (ap0) a little BELOW that rate, so the queue forms in CAKE where priority can act.
# Only download is capped (upload stays the real line). Results with this on are "real internet, EMULATED line cap".
#
#   sudo tools/wan_cap.sh on 10            # 10 Mbit/s down, 500-packet buffer (~600 ms when full)
#   sudo tools/wan_cap.sh on 6 --limit 300 # 6 Mbit/s, smaller buffer
#   sudo tools/wan_cap.sh rate 5           # change the speed of the line that is ON, keeping its buffer and
#                                          # its queued packets (line-drop test: 10 -> 5 -> 10 mid-call)
#   sudo tools/wan_cap.sh show
#   sudo tools/wan_cap.sh off              # back to the real line
#
# Env: WAN_DEV (default wlo1), IFB_DEV (default ifbvq0). Does not touch CAKE, nftables or NetworkManager.
set -euo pipefail
WAN_DEV=${WAN_DEV:-wlo1}
IFB_DEV=${IFB_DEV:-ifbvq0}

usage() { sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
need_root() { [ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }; }

show() {
  echo "WAN $WAN_DEV ingress:"; tc qdisc show dev "$WAN_DEV" ingress 2>/dev/null || true
  tc filter show dev "$WAN_DEV" parent ffff: 2>/dev/null || true
  if ip link show "$IFB_DEV" >/dev/null 2>&1; then
    echo "$IFB_DEV (emulated line):"; tc -s qdisc show dev "$IFB_DEV"
  else
    echo "no emulated line ($IFB_DEV absent): real line speed"
  fi
}

off() {
  need_root
  tc qdisc del dev "$WAN_DEV" ingress 2>/dev/null || true
  ip link del "$IFB_DEV" 2>/dev/null || true
  echo "emulated line OFF: $WAN_DEV is the real line again"
}

on() {
  need_root
  local rate=${1:-}; shift || true
  local limit=500 delay=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --limit) limit=$2; shift 2;;
      --delay) delay=$2; shift 2;;
      *) usage;;
    esac
  done
  [[ "$rate" =~ ^[0-9]+([.][0-9]+)?$ ]] || usage
  ip link show "$WAN_DEV" >/dev/null || { echo "no interface $WAN_DEV (set WAN_DEV=...)"; exit 1; }
  modprobe ifb numifbs=0 2>/dev/null || true
  ip link show "$IFB_DEV" >/dev/null 2>&1 || ip link add "$IFB_DEV" type ifb
  ip link set "$IFB_DEV" up
  local kbit; kbit=$(python3 -c "print(int(round(float('$rate')*1000)))")
  tc qdisc replace dev "$IFB_DEV" root netem rate "${kbit}kbit" limit "$limit" delay "${delay}ms"
  tc qdisc del dev "$WAN_DEV" ingress 2>/dev/null || true
  tc qdisc add dev "$WAN_DEV" handle ffff: ingress
  tc filter add dev "$WAN_DEV" parent ffff: protocol all prio 10 matchall action mirred egress redirect dev "$IFB_DEV"
  echo "emulated line ON: download from the internet on $WAN_DEV capped at $rate Mbit/s, buffer $limit packets"
  echo "set VeriQoS a bit lower, e.g.: python3 tools/intent_ab.py ... --fixed $(python3 -c "print(round(float('$rate')*0.85,1))"),<up>"
  echo "undo: sudo tools/wan_cap.sh off"
}

rate() {
  # Only the speed changes ("tc qdisc change"): the buffer size and delay are read back from the running netem,
  # and packets already queued stay queued, like a real line that slows down.
  need_root
  local rate=${1:-}
  [[ "$rate" =~ ^[0-9]+([.][0-9]+)?$ ]] || usage
  ip link show "$IFB_DEV" >/dev/null 2>&1 || { echo "no emulated line ($IFB_DEV absent): run 'on' first"; exit 1; }
  local cur limit delay kbit
  cur=$(tc qdisc show dev "$IFB_DEV" root)
  limit=$(sed -n 's/.* limit \([0-9]*\).*/\1/p' <<<"$cur"); limit=${limit:-500}
  delay=$(sed -n 's/.* delay \([0-9.]*[mu]*s\).*/\1/p' <<<"$cur"); delay=${delay:-0ms}
  kbit=$(python3 -c "print(int(round(float('$rate')*1000)))")
  tc qdisc change dev "$IFB_DEV" root netem rate "${kbit}kbit" limit "$limit" delay "$delay"
  echo "emulated line now $rate Mbit/s (buffer $limit packets, delay $delay)"
}

case "${1:-}" in
  on) shift; on "$@";;
  rate) shift; rate "$@";;
  off) off;;
  show) show;;
  *) usage;;
esac
