#!/usr/bin/env bash
# Regression test for AUD-01 (High): lab.sh live-up / live-down must only touch what live-up created.
# Runs in PRIVATE mount + network namespaces (tmpfs over /etc/netns and /run/netns), so the machine's
# real network, resolver files and lab namespaces are never touched.
#   sudo bash tests/live_cleanup_kernel.sh NEW_OUTPUT_DIRECTORY
# Cases: (1) a pre-existing /etc/netns/vq-home file -> live-up refuses, file survives, live-down without a
# record touches nothing; (2) clean up/down -> everything created is gone, ip_forward restored;
# (3) setup fails half-way (nft stub fails on the host NAT table) -> live-down still removes every partial resource.
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ ${1:-} != --private ]]; then
  [[ $# == 1 && $EUID == 0 ]] || { echo "Usage: sudo $0 NEW_OUTPUT_DIRECTORY" >&2; exit 2; }
  out=$(realpath -m "$1"); mkdir "$out"
  [[ -d /etc/netns ]] || { mkdir /etc/netns; echo "created empty /etc/netns on this machine (mount point)" > "$out/note.txt"; }
  exec unshare --mount --net --propagation private bash tests/live_cleanup_kernel.sh --private "$out"
fi
out=$2
[[ $(readlink /proc/self/ns/net) != "$(readlink /proc/1/ns/net)" ]]
mkdir -p /run/netns
mount -t tmpfs tmpfs /run/netns
mount -t tmpfs tmpfs /etc/netns
export LIVE_STATE=$out/live.state
pass=0; fail=0
ok()  { echo "  PASS  $*" | tee -a "$out/result.txt"; pass=$((pass + 1)); }
bad() { echo "  FAIL  $*" | tee -a "$out/result.txt"; fail=$((fail + 1)); }
check() { local what=$1; shift; if "$@"; then ok "$what"; else bad "$what"; fi; }
snapshot() { { ip -br link; ip netns list; nft list ruleset; sysctl -n net.ipv4.ip_forward; ls -R /etc/netns; } 2>&1; }

# a private "uplink" with a default route, like the VM's eth0
ip link set lo up
ip link add up0 type dummy; ip addr add 192.0.2.2/24 dev up0; ip link set up0 up
ip route add default via 192.0.2.1
sysctl -qw net.ipv4.ip_forward=0
base=$(snapshot); echo "$base" > "$out/baseline.txt"

echo "case 1: somebody else's /etc/netns/vq-home" | tee -a "$out/result.txt"
mkdir /etc/netns/vq-home; echo keep > /etc/netns/vq-home/test-owner-file
if bash lab.sh live-up > "$out/case1_up.txt" 2>&1; then bad "live-up refused"; else ok "live-up refused"; fi
check "owner's file survives live-up" test -f /etc/netns/vq-home/test-owner-file
check "no namespace created" bash -c '! ip netns list | grep -q vq-'
bash lab.sh live-down > "$out/case1_down.txt" 2>&1
check "owner's file survives live-down without a record" test -f /etc/netns/vq-home/test-owner-file
rm -rf /etc/netns/vq-home

echo "case 2: clean up and down" | tee -a "$out/result.txt"
bash lab.sh live-up > "$out/case2_up.txt" 2>&1
check "namespaces up" bash -c 'ip netns list | grep -q vq-rtr'
check "host NAT table present" nft list table ip vqlive
check "resolver file present" test -f /etc/netns/vq-home/resolv.conf
check "forwarding on while up" test "$(sysctl -n net.ipv4.ip_forward)" = 1
bash lab.sh live-down > "$out/case2_down.txt" 2>&1
after=$(snapshot); echo "$after" > "$out/case2_after.txt"
check "machine back to baseline (links, namespaces, nft, ip_forward, /etc/netns)" test "$base" = "$after"
check "journal removed" test ! -e "$LIVE_STATE"

echo "case 3: live-up fails half-way" | tee -a "$out/result.txt"
stub=$out/stub; mkdir "$stub"
real_nft=$(command -v nft)
cat > "$stub/nft" <<EOF
#!/usr/bin/env bash
if [[ " \$* " == *" -f "* ]]; then in=\$(cat); [[ \$in == *vqlive* ]] && { echo "stub: refusing vqlive" >&2; exit 1; }
  printf '%s\n' "\$in" | "$real_nft" "\$@"; else exec "$real_nft" "\$@"; fi
EOF
chmod +x "$stub/nft"
if PATH=$stub:$PATH bash lab.sh live-up > "$out/case3_up.txt" 2>&1 < /dev/null; then bad "stubbed live-up failed"; else ok "stubbed live-up failed"; fi
check "journal kept after the failure" test -s "$LIVE_STATE"
bash lab.sh live-down > "$out/case3_down.txt" 2>&1
after=$(snapshot); echo "$after" > "$out/case3_after.txt"
check "partial setup fully removed (back to baseline)" test "$base" = "$after"

echo "case 4: an unrelated link already uses a temporary cable name (AUD-02)" | tee -a "$out/result.txt"
for l in vqc-h0 vqc-r1; do
  ip link add "$l" type dummy
  if bash lab.sh live-up > "$out/case4_up_$l.txt" 2>&1; then bad "live-up refused ($l exists)"; else ok "live-up refused ($l exists)"; fi
  check "unrelated $l survives" ip link show "$l"
  check "no namespace created ($l)" bash -c '! ip netns list | grep -q vq-'
  check "no journal left ($l)" test ! -e "$LIVE_STATE"
  ip link del "$l"
done
after=$(snapshot)
check "back to baseline after case 4" test "$base" = "$after"

echo "passed $pass, failed $fail" | tee -a "$out/result.txt"
[[ $fail == 0 ]]
