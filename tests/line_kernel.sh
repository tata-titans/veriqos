#!/usr/bin/env bash
# Real-kernel test of line/line.py (AUD-02) on dummy interfaces in a PRIVATE network namespace.
#   sudo bash tests/line_kernel.sh NEW_OUTPUT_DIRECTORY
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ ${1:-} != --private ]]; then
  [[ $# == 1 && $EUID == 0 ]] || { echo "Usage: sudo $0 NEW_OUTPUT_DIRECTORY" >&2; exit 2; }
  out=$(realpath -m "$1"); mkdir "$out"
  exec unshare --net bash tests/line_kernel.sh --private "$out"
fi
out=$2
[[ $(readlink /proc/self/ns/net) != "$(readlink /proc/1/ns/net)" ]]
export VQ_LINE_STATE=$out/line.json
L="python3 line/line.py --down-dev dn0 --up-dev up0"
pass=0; fail=0
ok()  { echo "  PASS  $*" | tee -a "$out/result.txt"; pass=$((pass + 1)); }
bad() { echo "  FAIL  $*" | tee -a "$out/result.txt"; fail=$((fail + 1)); }
root() { tc -j qdisc show dev "$1" | python3 -c 'import json,sys; q=[x for x in json.load(sys.stdin) if x.get("root")]; print(q[0]["kind"] if q else "none", q[0]["handle"] if q else "")'; }
ip link add dn0 type dummy; ip link add up0 type dummy; ip link set dn0 up; ip link set up0 up
base_dn=$(root dn0); base_up=$(root up0)

$L set 20 5 > "$out/set.txt" && ok "set 20/5" || bad "set 20/5"
[[ $(root dn0) == netem* && $(root up0) == netem* ]] && ok "both netem installed" || bad "both netem installed"
tc -s qdisc show dev dn0 | grep -q "rate 20Mbit" && ok "down rate 20Mbit in kernel" || bad "down rate in kernel"
$L set 8 > /dev/null && tc qdisc show dev dn0 | grep -q "rate 8Mbit" && tc qdisc show dev up0 | grep -q "rate 5Mbit" \
  && ok "drop to 8, upload kept 5" || bad "drop to 8, upload kept 5"
$L off > /dev/null && [[ $(root dn0) == "$base_dn" && $(root up0) == "$base_up" ]] && ok "off restores defaults" || bad "off restores defaults"

# someone else's queue must never be replaced or removed
tc qdisc replace dev up0 root handle 77: cake bandwidth 50mbit
if $L set 20 5 > "$out/foreign.txt" 2>&1; then bad "foreign cake refused"; else ok "foreign cake refused"; fi
[[ $(root dn0) == "$base_dn" ]] && ok "down untouched when up is foreign" || bad "down untouched"
[[ $(root up0) == "cake 77:" ]] && ok "foreign cake kept" || bad "foreign cake kept"

# second interface disappears between the check and the change -> first one rolled back
tc qdisc del dev up0 root
ip link del up0
if $L set 20 5 > "$out/partial.txt" 2>&1; then bad "missing upload interface fails"; else ok "missing upload interface fails"; fi
[[ $(root dn0) == "$base_dn" ]] && ok "download not left half-changed" || bad "download not left half-changed"
echo "passed $pass, failed $fail" | tee -a "$out/result.txt"
[[ $fail == 0 ]]
