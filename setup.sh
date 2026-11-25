#!/usr/bin/env bash
# VeriQoS Lab - one-time setup for Ubuntu 24.04.
# Installs the tools and loads the Linux kernel features the lab needs,
# then checks that everything works. Run it with:  sudo ./setup.sh
set -u

if [ "$(id -u)" -ne 0 ]; then
  echo "Please run with sudo:  sudo ./setup.sh"
  exit 1
fi

echo "== 1/3  Installing tools (this can take a few minutes) =="
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q iproute2 iputils-ping iperf3 ethtool python3 python3-matplotlib curl nftables fping procps conntrack

echo "== 2/3  Loading kernel features (CAKE, netem) =="
MODULES="sch_cake sch_netem cls_u32 act_skbedit veth bridge nf_tables"
load_all() {
  local ok=1
  for m in $MODULES; do
    modprobe "$m" 2>/dev/null || ok=0
  done
  return $((1 - ok))
}
if ! load_all; then
  echo "Some features are missing. Installing the extra kernel modules package..."
  apt-get install -y -q "linux-modules-extra-$(uname -r)" || true
  if ! load_all; then
    echo
    echo "STILL MISSING. Fix: install the standard Ubuntu kernel and restart the VM:"
    echo "   sudo apt-get install -y linux-generic && sudo reboot"
    echo "Then run  sudo ./setup.sh  again."
    exit 1
  fi
fi

echo "== 3/3  Self-test =="
PASS=1
check() {  # check "description" command...
  local name="$1"; shift
  if "$@" >/dev/null 2>&1; then echo "  PASS  $name"; else echo "  FAIL  $name"; PASS=0; fi
}
ip netns add vq-selftest 2>/dev/null
ip -n vq-selftest link add vt0 type veth peer name vt1
ip -n vq-selftest link set vt0 up
check "network namespaces + virtual cables" ip -n vq-selftest link show vt0
check "CAKE (smart queue manager)" ip netns exec vq-selftest tc qdisc add dev vt0 root handle 1: cake bandwidth 10mbit diffserv4
check "tc filter -> CAKE priority lane" ip netns exec vq-selftest tc filter add dev vt0 parent 1: protocol ip prio 10 u32 match ip dst 10.9.9.9/32 action skbedit priority 1:4
check "nftables priority marking" ip netns exec vq-selftest nft add table inet vqtest
check "netem (fake internet line)" ip netns exec vq-selftest tc qdisc replace dev vt1 root netem rate 10mbit delay 10ms limit 1000
check "iperf3 (download generator)" iperf3 -v
check "python3 + matplotlib (graphs)" python3 -c "import matplotlib"
ip netns del vq-selftest 2>/dev/null

echo "== optional: cake-autorate (only for the head-to-head test 'h2h') =="
if [ -f "$(dirname "$0")/third_party/cake-autorate/cake-autorate.sh" ]; then
  echo "  OK    cake-autorate already downloaded"
else
  sudo -u "${SUDO_USER:-root}" "$(dirname "$0")/tools/get_cake_autorate.sh" || echo "  SKIP  could not download cake-autorate (h2h test only)"
fi

echo
if [ "$PASS" -eq 1 ]; then
  echo "ALL CHECKS PASSED. Next step:  sudo ./lab.sh up"
else
  echo "Some checks FAILED. Copy the output above and ask for help."
  exit 1
fi
