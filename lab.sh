#!/usr/bin/env bash
# VeriQoS Lab - builds a pretend home network inside one Linux machine.
#
#   [vq-home] ---- [vq-rtr] ---- [vq-wan] ---- [vq-srv]
#   laptop+PC      home router    fake ISP line   internet server
#   10.0.1.10 (call laptop)       (speed/delay     198.51.100.10
#   10.0.1.20 (download PC)        we control)
#
# Usage (always with sudo):
#   sudo ./lab.sh up                 build the pretend network
#   sudo ./lab.sh down               delete it (clean reset)
#   sudo ./lab.sh wan <down> <up>    set fake internet speed in Mbit/s, e.g. wan 100 20
#   sudo ./lab.sh mode <name>        router setting: fifo | cake_static | cake_low | veriqos
#   sudo ./lab.sh status             show addresses and queue settings
#   sudo ./lab.sh selftest           ping test across the network (IPv4 + IPv6)
#
# Emulation note: the ISP line is EMULATED with Linux netem (fixed delay,
# fixed rate, 1000-packet buffer like an oversized modem buffer).
set -euo pipefail
trap 'echo "lab.sh: FAILED at line $LINENO: $BASH_COMMAND" >&2' ERR

NS_HOME=vq-home; NS_RTR=vq-rtr; NS_WAN=vq-wan; NS_SRV=vq-srv
WAN_DELAY_MS=${WAN_DELAY_MS:-10}      # one-way delay of the fake ISP line
WAN_BUFFER_PKTS=${WAN_BUFFER_PKTS:-1000}  # oversized modem buffer
PLAN_DOWN_MBIT=${PLAN_DOWN_MBIT:-100}  # the speed "on the bill"
PLAN_UP_MBIT=${PLAN_UP_MBIT:-20}
LOW_DOWN_MBIT=${LOW_DOWN_MBIT:-18}     # cake_low: always safe, but wastes speed

HAS_V6=1; [ -d /proc/sys/net/ipv6 ] || HAS_V6=0   # some kernels have no IPv6
v6() { [ "$HAS_V6" -eq 1 ] && "$@" || true; }

cable() {  # cable <tmpA> <nsA> <nameA> <tmpB> <nsB> <nameB>
  ip link del "$1" 2>/dev/null || true
  ip link add "$1" type veth peer name "$4"
  ip link set "$1" netns "$2"; ip -n "$2" link set "$1" name "$3"
  ip link set "$4" netns "$5"; ip -n "$5" link set "$4" name "$6"
}

need_root() { [ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }; }
nsx() { ip netns exec "$@"; }
no_offload() {  # turn off packet merging so the fake line counts real packets
  nsx "$1" ethtool -K "$2" gro off gso off tso off >/dev/null 2>&1 || true
}

up() {
  down quiet
  sleep 1      # give the kernel a moment to finish removing old cables
  for ns in $NS_HOME $NS_RTR $NS_WAN $NS_SRV; do
    ip netns add $ns
    ip -n $ns link set lo up
    v6 nsx $ns sysctl -qw net.ipv6.conf.all.accept_dad=0 net.ipv6.conf.default.accept_dad=0
  done

  # virtual cables. Made with unique temporary names first, then moved into
  # their namespace and renamed (avoids clashes with this machine's own eth0).
  cable vqc-h0 $NS_HOME eth0   vqc-r0 $NS_RTR lan0    # home <-> router (LAN side)
  cable vqc-r1 $NS_RTR  wan0   vqc-w0 $NS_WAN w-in    # router <-> fake ISP line
  cable vqc-w1 $NS_WAN  w-out  vqc-s0 $NS_SRV eth0    # fake ISP line <-> internet server

  # fake ISP box is a simple bridge (a wire with a queue on each side)
  ip -n $NS_WAN link add br0 type bridge
  ip -n $NS_WAN link set w-in master br0
  ip -n $NS_WAN link set w-out master br0

  # addresses (IPv4 + IPv6)
  ip -n $NS_HOME addr add 10.0.1.10/24 dev eth0
  ip -n $NS_HOME addr add 10.0.1.20/24 dev eth0
  v6 ip -n $NS_HOME addr add fd00:1::10/64 dev eth0 nodad
  v6 ip -n $NS_HOME addr add fd00:1::20/64 dev eth0 nodad
  ip -n $NS_RTR  addr add 10.0.1.1/24 dev lan0
  v6 ip -n $NS_RTR  addr add fd00:1::1/64 dev lan0 nodad
  ip -n $NS_RTR  addr add 198.51.100.1/24 dev wan0
  v6 ip -n $NS_RTR  addr add 2001:db8::1/64 dev wan0 nodad
  ip -n $NS_SRV  addr add 198.51.100.10/24 dev eth0
  v6 ip -n $NS_SRV  addr add 2001:db8::10/64 dev eth0 nodad

  # switch everything on
  ip -n $NS_HOME link set eth0 up
  ip -n $NS_RTR link set lan0 up; ip -n $NS_RTR link set wan0 up
  ip -n $NS_WAN link set w-in up; ip -n $NS_WAN link set w-out up; ip -n $NS_WAN link set br0 up
  ip -n $NS_SRV link set eth0 up

  # routes
  ip -n $NS_HOME route add default via 10.0.1.1
  v6 ip -n $NS_HOME -6 route add default via fd00:1::1
  ip -n $NS_SRV route add 10.0.1.0/24 via 198.51.100.1
  v6 ip -n $NS_SRV -6 route add fd00:1::/64 via 2001:db8::1
  nsx $NS_RTR sysctl -qw net.ipv4.ip_forward=1
  v6 nsx $NS_RTR sysctl -qw net.ipv6.conf.all.forwarding=1
  [ "$HAS_V6" -eq 1 ] || echo "NOTE: this kernel has no IPv6 - running IPv4 only."

  no_offload $NS_HOME eth0; no_offload $NS_RTR lan0; no_offload $NS_RTR wan0
  no_offload $NS_WAN w-in; no_offload $NS_WAN w-out; no_offload $NS_WAN br0
  no_offload $NS_SRV eth0

  wan "$PLAN_DOWN_MBIT" "$PLAN_UP_MBIT"
  echo "Lab is up. Fake internet: ${PLAN_DOWN_MBIT} down / ${PLAN_UP_MBIT} up Mbit/s (EMULATED)."
}

down() {
  for ns in $NS_HOME $NS_RTR $NS_WAN $NS_SRV; do
    ip netns pids $ns 2>/dev/null | xargs -r kill 2>/dev/null || true
    ip netns del $ns 2>/dev/null || true
  done
  [ "${1:-}" = quiet ] || echo "Lab removed."
}

wan() {  # wan <down_mbit> <up_mbit>
  local d=$1 u=$2
  local q="delay ${WAN_DELAY_MS}ms limit ${WAN_BUFFER_PKTS}"
  # download direction leaves the fake ISP box towards the router (w-in)
  if nsx $NS_WAN tc qdisc show dev w-in | grep -q netem; then
    nsx $NS_WAN tc qdisc change dev w-in root netem rate ${d}mbit $q
    nsx $NS_WAN tc qdisc change dev w-out root netem rate ${u}mbit $q
  else
    nsx $NS_WAN tc qdisc add dev w-in root netem rate ${d}mbit $q
    nsx $NS_WAN tc qdisc add dev w-out root netem rate ${u}mbit $q
  fi
}

mode() {
  local m=$1
  # remove any old router settings (filters go with the qdisc)
  nsx $NS_RTR tc qdisc del dev lan0 root 2>/dev/null || true
  nsx $NS_RTR tc qdisc del dev wan0 root 2>/dev/null || true
  local down_shape=$(( PLAN_DOWN_MBIT * 95 / 100 ))
  local up_shape=$(( PLAN_UP_MBIT * 95 / 100 ))
  case $m in
    fifo)
      # no smart queueing: the ISP's big buffer fills up (what most homes have)
      ;;
    cake_static|veriqos)
      # CAKE at 95% of the plan speed. veriqos then adapts this number live.
      nsx $NS_RTR tc qdisc add dev lan0 root handle 1: cake bandwidth ${down_shape}mbit diffserv4 dual-dsthost
      nsx $NS_RTR tc qdisc add dev wan0 root handle 1: cake bandwidth ${up_shape}mbit diffserv4 dual-srchost
      ;;
    cake_low)
      # CAKE fixed low enough for the worst case: always safe, wastes speed
      nsx $NS_RTR tc qdisc add dev lan0 root handle 1: cake bandwidth ${LOW_DOWN_MBIT}mbit diffserv4 dual-dsthost
      nsx $NS_RTR tc qdisc add dev wan0 root handle 1: cake bandwidth ${up_shape}mbit diffserv4 dual-srchost
      ;;
    *) echo "unknown mode: $m (use fifo | cake_static | cake_low | veriqos)"; exit 1;;
  esac
  echo "Router mode: $m"
}

status() {
  for ns in $NS_HOME $NS_RTR $NS_WAN $NS_SRV; do
    echo "--- $ns"; ip -n $ns -br addr 2>/dev/null || echo "(not running)"
  done
  echo "--- router queues";   nsx $NS_RTR tc -s qdisc show dev lan0 2>/dev/null || true
  nsx $NS_RTR tc -s qdisc show dev wan0 2>/dev/null || true
  echo "--- fake ISP line";   nsx $NS_WAN tc qdisc show 2>/dev/null | grep netem || true
}

selftest() {
  local ok=1
  nsx $NS_HOME ping -c 2 -W 2 -I 10.0.1.10 198.51.100.10 >/dev/null && echo "  PASS  IPv4 home -> server" || { echo "  FAIL  IPv4"; ok=0; }
  if [ "$HAS_V6" -eq 1 ]; then
    nsx $NS_HOME ping -6 -c 2 -W 2 -I fd00:1::10 2001:db8::10 >/dev/null && echo "  PASS  IPv6 home -> server" || { echo "  FAIL  IPv6"; ok=0; }
  else
    echo "  SKIP  IPv6 (not available in this kernel)"
  fi
  [ $ok -eq 1 ]
}

need_root
cmd=${1:-help}; shift || true
case $cmd in
  up) up;; down) down;; wan) wan "$@";; mode) mode "$@";;
  status) status;; selftest) selftest;;
  *) sed -n '2,20p' "$0";;
esac
