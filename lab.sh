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
# LIVE mode (real internet, see LIVE.md): the same home + router, but the far end is this machine's
# real internet connection (in the VM: Mac -> Wi-Fi / friend's hotspot -> internet).
#
#   [vq-home] ---- [vq-rtr] ---- [vq-wan] ---- this machine ---- real internet
#   10.0.1.x       router, NAT    optional        NAT
#                  CAKE+VeriQoS   emulated cap
#
#   sudo ./lab.sh live-up            build it (no speed cap: the real line is the limit)
#   sudo ./lab.sh line <down> <up>   cap the line in vq-wan (EMULATED), e.g. line 30 5; 'line off' removes the cap
#   sudo ./lab.sh live-selftest      home device reaches the real internet (ping + DNS + HTTPS)
#   sudo ./lab.sh live-down          remove it and undo the NAT / port forward on this machine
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
CAKE_EXTRA=${CAKE_EXTRA:-}             # live mode: "nat" (the router NATs; CAKE looks up the home address)
LIVE_STATE=${LIVE_STATE:-/run/veriqos-live.state}   # remembers what live-up changed on this machine, so live-down can undo it
UI_PORT=${UI_PORT:-8080}               # dashboard port, forwarded from this machine's uplink to the router

HAS_V6=1; [ -d /proc/sys/net/ipv6 ] || HAS_V6=0   # some kernels have no IPv6
v6() { [ "$HAS_V6" -eq 1 ] && "$@" || true; }

cable() {  # cable <tmpA> <nsA> <nameA> <tmpB> <nsB> <nameB>
  # emulated lab: a leftover cable from an interrupted run is removed first. Live mode sets
  # CABLE_KEEP=1: live_collisions already refused any existing name, so nothing foreign is deleted.
  [ "${CABLE_KEEP:-0}" = 1 ] || ip link del "$1" 2>/dev/null || true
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

# Live mode changes the machine itself (sysctl, NAT, uplink offload, /etc/netns), so it is journaled:
# every resource is written to $LIVE_STATE BEFORE it is created, and live-down undoes exactly the
# journaled resources, nothing else. live-up refuses to start if any of its names already exist.
own() { echo "own=$1" >> "$LIVE_STATE"; }

live_collisions() {
  local c=""
  [ -e "$LIVE_STATE" ] && c="$c live-state record $LIVE_STATE (run: sudo ./lab.sh live-down);"
  for ns in $NS_HOME $NS_RTR $NS_WAN $NS_SRV; do
    ip netns list 2>/dev/null | grep -qw "^$ns" && c="$c namespace $ns (lab or another run in use?);"
  done
  for l in vq-up vqc-h0 vqc-r0 vqc-r1 vqc-w0 vqc-w1; do   # every name live-up creates in this namespace
    ip link show "$l" >/dev/null 2>&1 && c="$c link $l;"
  done
  nft list table ip vqlive >/dev/null 2>&1 && c="$c nft table ip vqlive;"
  for ns in $NS_HOME $NS_RTR; do [ -e /etc/netns/$ns ] && c="$c /etc/netns/$ns;"; done
  echo "$c"
}

live_up() {
  local uplink clash
  uplink=$(ip route show default | awk '{print $5; exit}')
  [ -n "$uplink" ] || { echo "No default route: this machine has no internet connection."; exit 1; }
  clash=$(live_collisions)
  if [ -n "$clash" ]; then
    echo "live-up refused, these already exist (nothing was changed):$clash" >&2
    exit 1
  fi
  { echo "uplink=$uplink"; echo "fwd=$(cat /proc/sys/net/ipv4/ip_forward)"
    echo "gro=$(ethtool -k "$uplink" 2>/dev/null | awk '/^generic-receive-offload/ {print $2}')"; } > "$LIVE_STATE"
  for ns in $NS_HOME $NS_RTR $NS_WAN; do
    own "netns:$ns"
    ip netns add $ns
    ip -n $ns link set lo up
  done
  for l in vqc-h0 vqc-r0 vqc-r1 vqc-w0 vqc-w1; do own "link:$l"; done   # temporary names, if setup stops half-way
  CABLE_KEEP=1 cable vqc-h0 $NS_HOME eth0   vqc-r0 $NS_RTR lan0    # home <-> router (LAN side)
  CABLE_KEEP=1 cable vqc-r1 $NS_RTR  wan0   vqc-w0 $NS_WAN w-in    # router <-> line
  own "link:vq-up"                                     # line <-> this machine (vq-up stays here)
  ip link add vqc-w1 type veth peer name vq-up
  ip link set vqc-w1 netns $NS_WAN; ip -n $NS_WAN link set vqc-w1 name w-out
  ip -n $NS_WAN link add br0 type bridge
  ip -n $NS_WAN link set w-in master br0
  ip -n $NS_WAN link set w-out master br0

  # home devices: call laptop .10, PC .20, console .30, TVs .41-.43 (same plan as the household test)
  for a in 10 20 30 41 42 43; do ip -n $NS_HOME addr add 10.0.1.$a/24 dev eth0; done
  ip -n $NS_RTR addr add 10.0.1.1/24 dev lan0
  ip -n $NS_RTR addr add 10.99.0.2/24 dev wan0
  ip addr add 10.99.0.1/24 dev vq-up
  ip -n $NS_HOME link set eth0 up
  ip -n $NS_RTR link set lan0 up; ip -n $NS_RTR link set wan0 up
  ip -n $NS_WAN link set w-in up; ip -n $NS_WAN link set w-out up; ip -n $NS_WAN link set br0 up
  ip link set vq-up up
  ip -n $NS_HOME route add default via 10.0.1.1
  ip -n $NS_RTR route add default via 10.99.0.1
  nsx $NS_RTR sysctl -qw net.ipv4.ip_forward=1

  # the router does NAT like a real home router, so VeriQoS sees exactly what it will see on the box
  printf '%s\n' 'table ip vqnat {' \
    '  chain post { type nat hook postrouting priority srcnat; policy accept; oifname "wan0" masquerade; }' \
    '}' | nsx $NS_RTR nft -f -
  # this machine: NAT the router out to the real internet, and forward the dashboard port to the router
  own "sysctl:ip_forward"
  sysctl -qw net.ipv4.ip_forward=1
  own "nft:vqlive"
  printf '%s\n' 'table ip vqlive {' \
    "  chain post { type nat hook postrouting priority srcnat; policy accept; ip saddr 10.99.0.0/24 oifname \"$uplink\" masquerade; }" \
    "  chain pre  { type nat hook prerouting priority dstnat; policy accept; iifname \"$uplink\" tcp dport $UI_PORT dnat to 10.99.0.2:$UI_PORT; }" \
    '}' | nft -f -
  # DNS inside the namespaces (this machine's own 127.0.0.53 resolver is not reachable from them)
  # (live_collisions guaranteed these directories did not exist, so they are ours to remove later)
  for ns in $NS_HOME $NS_RTR; do
    own "netnsdir:$ns"
    mkdir /etc/netns/$ns 2>/dev/null || mkdir -p /etc/netns/$ns
    printf 'nameserver 1.1.1.1\nnameserver 9.9.9.9\n' > /etc/netns/$ns/resolv.conf
  done
  # no packet merging on the path, so the line and CAKE see real packets (on the uplink too:
  # merged 64 KB "packets" arriving from the internet would make the emulated line bursty)
  own "gro:$uplink"
  ethtool -K "$uplink" gro off >/dev/null 2>&1 || true
  ethtool -K vq-up gro off gso off tso off >/dev/null 2>&1 || true
  no_offload $NS_HOME eth0; no_offload $NS_RTR lan0; no_offload $NS_RTR wan0
  no_offload $NS_WAN w-in; no_offload $NS_WAN w-out; no_offload $NS_WAN br0
  echo "Live lab is up: home 10.0.1.x -> router (NAT) -> $uplink -> real internet. No speed cap."
}

live_down() {   # undoes ONLY what the journal says live-up created, newest first
  if [ ! -f "$LIVE_STATE" ]; then
    echo "No live-state record ($LIVE_STATE): nothing of the live lab to remove; nothing touched."
    return 0
  fi
  local uplink fwd gro entry kind name
  uplink=$(sed -n 's/^uplink=//p' "$LIVE_STATE"); fwd=$(sed -n 's/^fwd=//p' "$LIVE_STATE")
  gro=$(sed -n 's/^gro=//p' "$LIVE_STATE")
  for entry in $(sed -n 's/^own=//p' "$LIVE_STATE" | tac); do
    kind=${entry%%:*}; name=${entry#*:}
    case $kind in
      netns)    ip netns pids "$name" 2>/dev/null | xargs -r kill 2>/dev/null || true
                ip netns del "$name" 2>/dev/null || true ;;
      link)     ip link del "$name" 2>/dev/null || true ;;
      nft)      nft delete table ip "$name" 2>/dev/null || true ;;
      sysctl)   [ -n "$fwd" ] && sysctl -qw net.ipv4.ip_forward="$fwd" ;;
      netnsdir) rm -f "/etc/netns/$name/resolv.conf"; rmdir "/etc/netns/$name" 2>/dev/null || true ;;
      gro)      if [ "$gro" = on ]; then ethtool -K "$name" gro on >/dev/null 2>&1 || true; fi ;;
    esac
  done
  rm -f "$LIVE_STATE"
  echo "Live lab removed; this machine's network settings restored."
}

line() {  # line <down_mbit> <up_mbit> | line off       EMULATED cap on the real line, inside vq-wan
  if [ "${1:-}" = off ]; then
    nsx $NS_WAN tc qdisc del dev w-in root 2>/dev/null || true
    nsx $NS_WAN tc qdisc del dev w-out root 2>/dev/null || true
    echo "Line cap off (real internet speed)."
  else
    WAN_DELAY_MS=${LINE_DELAY_MS:-0} wan "${1:?down Mbit/s}" "${2:?up Mbit/s}"
    echo "Line capped at $1 down / $2 up Mbit/s (EMULATED: +${LINE_DELAY_MS:-0} ms, ${WAN_BUFFER_PKTS}-packet buffer)."
  fi
}

live_selftest() {
  local ok=1
  nsx $NS_HOME ping -c 2 -W 2 -I 10.0.1.10 1.1.1.1 >/dev/null && echo "  PASS  home -> internet (ping 1.1.1.1)" || { echo "  FAIL  ping"; ok=0; }
  nsx $NS_HOME getent hosts speed.cloudflare.com >/dev/null && echo "  PASS  DNS" || { echo "  FAIL  DNS"; ok=0; }
  local got   # HTTP status must be 2xx (--fail) AND all 100000 bytes must arrive
  got=$(nsx $NS_HOME curl -sS --fail -m 10 -o /dev/null -w '%{size_download}' --interface 10.0.1.20 \
        -r 0-99999 "https://proof.ovh.net/files/1Gb.dat" 2>&1) || got="error: $got"   # same server as the test download
  [ "$got" = 100000 ] && echo "  PASS  HTTPS download (100000 bytes)" || { echo "  FAIL  HTTPS download ($got)"; ok=0; }
  [ $ok -eq 1 ]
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
  local down_shape up_shape                         # the plan may be a decimal in live mode
  down_shape=$(awk -v p="$PLAN_DOWN_MBIT" 'BEGIN {printf "%d", p * 950}')kbit
  up_shape=$(awk -v p="$PLAN_UP_MBIT" 'BEGIN {printf "%d", p * 950}')kbit
  case $m in
    fifo)
      # no smart queueing: the ISP's big buffer fills up (what most homes have)
      ;;
    cake_static|veriqos)
      # CAKE at 95% of the plan speed. veriqos then adapts this number live.
      nsx $NS_RTR tc qdisc add dev lan0 root handle 1: cake bandwidth ${down_shape} diffserv4 dual-dsthost $CAKE_EXTRA
      nsx $NS_RTR tc qdisc add dev wan0 root handle 1: cake bandwidth ${up_shape} diffserv4 dual-srchost $CAKE_EXTRA
      ;;
    cake_low)
      # CAKE fixed low enough for the worst case: always safe, wastes speed
      nsx $NS_RTR tc qdisc add dev lan0 root handle 1: cake bandwidth ${LOW_DOWN_MBIT}mbit diffserv4 dual-dsthost $CAKE_EXTRA
      nsx $NS_RTR tc qdisc add dev wan0 root handle 1: cake bandwidth ${up_shape} diffserv4 dual-srchost $CAKE_EXTRA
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
  live-up) live_up;; live-down) live_down;; line) line "$@";; live-selftest) live_selftest;;
  *) sed -n '2,32p' "$0";;
esac
