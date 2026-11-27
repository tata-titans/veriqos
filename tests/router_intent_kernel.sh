#!/usr/bin/env bash
# Tests the production router launcher, API, NAT, nftables and both CAKE queues.
# sudo bash tests/router_intent_kernel.sh NEW_OUTPUT_DIRECTORY
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ ${1:-} != --private ]]; then
  [[ $# == 1 && $EUID == 0 ]] || { echo "Usage: sudo $0 NEW_OUTPUT_DIRECTORY" >&2; exit 2; }
  out=$(realpath -m "$1")
  mkdir "$out"  # require a new directory, retain every run
  exec unshare --mount --net --propagation private bash tests/router_intent_kernel.sh --private "$out"
fi
out=$2
[[ $(readlink /proc/self/ns/net) != "$(readlink /proc/1/ns/net)" ]]
[[ $(readlink /proc/self/ns/mnt) != "$(readlink /proc/1/ns/mnt)" ]]
mkdir -p /run/netns
mount -t tmpfs tmpfs /run/netns
cleanup() {
  if [[ -f "$out/state/controller.pid" ]]; then
    ip netns exec vq-rtr sh router/veriqos-router.sh stop "$out/site.json" || true
  fi
  ./lab.sh down
}
trap cleanup EXIT
./lab.sh up
python3 - "$out" <<'PY'
import json, pathlib, sys
out = pathlib.Path(sys.argv[1])
cfg = json.loads(pathlib.Path("configs/lab-realmode.json").read_text())
cfg.update(state_dir=str(out / "state"), api_port=18089)
(out / "site.json").write_text(json.dumps(cfg))
PY
ip netns exec vq-rtr nft -f - <<'NFT'
table ip test_nat {
  chain post {
    type nat hook postrouting priority srcnat; policy accept;
    oifname "wan0" masquerade
  }
}
NFT
ip netns exec vq-rtr sh router/veriqos-router.sh start "$out/site.json"
api() { ip netns exec vq-rtr curl -fsS --max-time 3 "http://127.0.0.1:18089/$1" "${@:2}"; }
api status > "$out/status.json"
ip netns exec vq-srv python3 -u - > "$out/server.log" <<'PY' &
import selectors, socket
sel = selectors.DefaultSelector()
for family, ip in [(socket.AF_INET, "198.51.100.10"), (socket.AF_INET6, "2001:db8::10")]:
    s = socket.socket(family, socket.SOCK_DGRAM)
    s.bind((ip, 17000))
    sel.register(s, selectors.EVENT_READ)
print("ready", flush=True)
while True:
    for key, _ in sel.select():
        data, addr = key.fileobj.recvfrom(256)
        key.fileobj.sendto(data, addr)
PY
for i in {1..50}; do grep -q ready "$out/server.log" && break; sleep .1; done
grep -q ready "$out/server.log"
api intent -H 'Content-Type: application/json' -d '{"hosts":["10.0.1.10","fd00:1::10"],"minutes":1}' > "$out/intent.json"
ip netns exec vq-rtr nft list table inet veriqos > "$out/intent.nft"
sample() {
  for dev in lan0 wan0; do
    ip netns exec vq-rtr tc -s -j qdisc show dev "$dev" > "$out/$1-$dev.json"
  done
}
exchange() {
  ip netns exec vq-home python3 - "$1" "$2" <<'PY'
import socket, sys
src, dst = sys.argv[1:]
with socket.socket(socket.AF_INET6 if ":" in src else socket.AF_INET, socket.SOCK_DGRAM) as sock:
    sock.settimeout(2)
    sock.bind((src, 0))
    sock.connect((dst, 17000))
    for i in range(20):
        payload = i.to_bytes(4, "big")
        sock.send(payload)
        assert sock.recv(256) == payload
PY
}
sample before
exchange 10.0.1.10 198.51.100.10
sample ipv4
exchange fd00:1::10 2001:db8::10
sample ipv6
api intent -X DELETE > "$out/cancel.json"
exchange 10.0.1.10 198.51.100.10
sample cancelled
python3 - "$out" <<'PY'
import json, pathlib, sys
out = pathlib.Path(sys.argv[1])
for dev in ("lan0", "wan0"):
    def counter(phase):
        rows = json.loads((out / f"{phase}-{dev}.json").read_text())
        return next(q for q in rows if q["kind"] == "cake")["tins"][2]["sent_packets"]
    a,b,c,d = [counter(p) for p in ("before","ipv4","ipv6","cancelled")]
    print(f"{dev}: IPv4 +{b-a}, IPv6 +{c-b}, after cancel +{d-c}")
    assert (b-a,c-b,d-c) == (20,20,0)
PY
