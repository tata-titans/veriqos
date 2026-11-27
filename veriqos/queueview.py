"""Read-only queue inspection and on-demand LAN RTT measurement."""
import ipaddress
import json
import re
import time


def inspect(ctl, runner, host=None):
    with ctl.lock:
        flows = ctl.watch.snapshot() if ctl.watch else []
        state = ctl.api_status()[1]
        devices = {k: d.dev for k, d in ctl.dirs.items()}
        networks = list(ctl.lan)
    result = {"t": time.time(), "status": state, "flows": flows, "queues": {}, "rules": None, "errors": []}
    if host:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return 400, {"error": "Invalid device address"}
        if not any(address in network for network in networks) or host not in {f["home"] for f in flows}:
            return 400, {"error": "Choose an observed home device"}
        reply = runner.run(["ping", "-n", "-c", "2", "-W", "1", str(address)], timeout=4)
        match = re.search(r"= [0-9.]+/([0-9.]+)/", reply.out)
        result["device_probe"] = {"host": host, "lan_rtt_ms": float(match[1]) if match else None,
                                  "detail": reply.out or reply.msg}
    for direction, device in devices.items():
        reply = runner.run(["tc", "-j", "-s", "qdisc", "show", "dev", device], timeout=2)
        try:
            result["queues"][direction] = json.loads(reply.out) if reply.ok else None
        except ValueError:
            result["queues"][direction] = None
        if result["queues"][direction] is None:
            result["errors"].append(direction + " queue inspection unavailable")
    reply = runner.run(["nft", "-j", "list", "table", "inet", "veriqos"], timeout=2)
    try:
        result["rules"] = json.loads(reply.out) if reply.ok else None
    except ValueError:
        pass
    if result["rules"] is None:
        result["errors"].append("Priority rule inspection unavailable or table absent")
    return 200, result
