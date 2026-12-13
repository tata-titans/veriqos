#!/usr/bin/env bash
# VeriQoS Evaluator: one command for evaluators (guide: docs/EVALUATOR.md).
# Checks this machine, then serves the Evaluator page with the case brief's three tests (LAB = emulated line).
#
#   sudo ./setup.sh        once: installs iproute2, iperf3, CAKE/netem kernel modules, matplotlib
#   sudo ./evaluate.sh     then open http://localhost:8080/evaluate  (from a VM's host: http://<VM address>:8080/evaluate)
#   PORT=8090 sudo -E ./evaluate.sh     another port
#
# Needs Linux (tested on Ubuntu 22.04 and 24.04; a VM on a Mac or Windows PC is fine) and root, because each test builds a
# pretend home network out of Linux network namespaces and removes it again. It changes nothing else on the machine.
# The page listens on every address of this machine (so a VM's host can open it) and has no login: run it on a
# test machine or VM, not on a shared server.
set -euo pipefail
cd "$(dirname "$0")"
[ "$(uname -s)" = Linux ] || { echo "The Evaluator needs Linux (use a Linux VM on a Mac or Windows PC)."; exit 1; }
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo:  sudo ./evaluate.sh"; exit 1; }
missing=()
for t in ip tc iperf3 ethtool python3; do command -v "$t" >/dev/null 2>&1 || missing+=("$t"); done
python3 -c 'import matplotlib' 2>/dev/null || missing+=("python3-matplotlib")
if [ ${#missing[@]} -gt 0 ]; then
  echo "Missing: ${missing[*]}"
  echo "Run once:  sudo ./setup.sh"
  exit 1
fi
./lab.sh down >/dev/null 2>&1 || true          # a lab left over from an interrupted test
PORT=${PORT:-8080}
echo "VeriQoS Evaluator"
echo "  open  http://localhost:$PORT/evaluate"
for ip in $(hostname -I 2>/dev/null); do case "$ip" in *:*) ;; *) echo "   or   http://$ip:$PORT/evaluate";; esac; done
echo "  Ctrl-C stops it (a running test is stopped and the lab removed)."
trap './lab.sh down >/dev/null 2>&1 || true' EXIT
python3 veriqos/evaluator.py serve --port "$PORT"
