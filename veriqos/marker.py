"""Puts chosen traffic into CAKE's priority lane. Header fields only (addresses,
protocol number, the home device's port to pin one flow); payload is never read.

Two interchangeable back-ends, chosen in the config ("marker"):
  tc   u32 filters on the shaped interfaces (lab). Simple, but on a router that
       does NAT the upload side only sees the router's public address.
  nft  one nftables table ("inet veriqos") in the forward path. It sees the home
       device's real address in both directions (before SNAT, after DNAT), so it
       is the right choice for a real router. Rules set skb->priority = 1:<tin>,
       which CAKE reads as "put this packet in that lane".

Rules are kept in named groups ("intent" = the user's request, "auto" = what the
detector protected). Every change re-writes the whole group, so the kernel state
is always exactly what the controller believes it is.
"""
import ipaddress, subprocess

TC_PRIO = {("intent", 4): "10", ("intent", 6): "11", ("auto", 4): "20", ("auto", 6): "21"}
NFT_TABLE = "veriqos"


def run(cmd, stdin=None):
    r = subprocess.run(cmd, input=stdin, capture_output=True, text=True)
    return r.returncode == 0, (r.stderr or r.stdout).strip()


class Marker:
    def __init__(self, kind, down_dev, up_dev, lane="1:3", runner=None):
        """runner: None = run here (default); else a runner.LocalRunner/ShellRunner (split mode, SPLIT-01)."""
        self.kind, self.down_dev, self.up_dev, self.lane = kind, down_dev, up_dev, lane
        self.runner = runner
        self.groups = {"intent": [], "auto": []}

    def _run(self, cmd, stdin=None):
        if self.runner is None:
            return run(cmd, stdin)
        r = self.runner.run(cmd, stdin=stdin)
        return r.ok, r.msg

    # rule = {"host": "10.0.1.10", "proto": 17 or 6 or None, "port": 40000 or None}
    def set_group(self, group, rules):
        old = self.groups[group]
        self.groups[group] = [dict(r) for r in rules]
        ok, err = (self._tc_group(group) if self.kind == "tc" else self._nft_all())
        if not ok:
            self.groups[group] = old
            (self._tc_group(group) if self.kind == "tc" else self._nft_all())
        return ok, err

    def clear_all(self):
        for g in self.groups:
            self.groups[g] = []
        if self.kind == "tc":
            ok = True
            for g in self.groups:
                ok = self._tc_group(g)[0] and ok
            return ok, ""
        return self._run(["nft", "-f", "-"], stdin=f"table inet {NFT_TABLE} {{}}\ndelete table inet {NFT_TABLE}\n")

    # ---------------- tc u32 ----------------
    def _tc_group(self, group):
        for dev in (self.down_dev, self.up_dev):
            for v in (4, 6):
                self._run(["tc", "filter", "del", "dev", dev, "parent", "1:", "prio", TC_PRIO[(group, v)]])
        ok_all, errs = True, []
        for r in self.groups[group]:
            ip = ipaddress.ip_address(r["host"])
            v = ip.version
            proto, field, plen = ("ip", "ip", 32) if v == 4 else ("ipv6", "ip6", 128)
            for dev, where, port_where in ((self.down_dev, "dst", "dport"), (self.up_dev, "src", "sport")):
                cmd = ["tc", "filter", "add", "dev", dev, "parent", "1:", "protocol", proto,
                       "prio", TC_PRIO[(group, v)], "u32", "match", field, where, f"{ip}/{plen}"]
                if r.get("proto"):
                    cmd += ["match", field, "protocol", str(r["proto"]), "0xff"]
                if r.get("port"):
                    cmd += ["match", field, port_where, str(int(r["port"])), "0xffff"]
                cmd += ["action", "skbedit", "priority", self.lane]
                ok, err = self._run(cmd)
                if not ok:
                    ok_all = False; errs.append(err)
        return ok_all, "; ".join(errs)

    # ---------------- nftables ----------------
    def _nft_all(self):
        lines = []
        for group, rules in self.groups.items():
            for r in rules:
                ip = ipaddress.ip_address(r["host"])
                fam = "ip" if ip.version == 4 else "ip6"
                l4 = {17: "udp", 6: "tcp"}.get(r.get("proto"))
                for addr_dir, port_dir in (("daddr", "dport"), ("saddr", "sport")):   # download, upload
                    m = f"{fam} {addr_dir} {ip}"
                    if l4:
                        m += f" meta l4proto {l4}"
                        if r.get("port"):
                            m += f" {l4} {port_dir} {int(r['port'])}"
                    elif r.get("port"):
                        m += f" th {port_dir} {int(r['port'])}"
                    tag = f"{group} r{r['rid']}" if r.get("rid") else group   # rid links the rule to the dashboard ledger
                    lines.append(f'    {m} counter meta priority set {self.lane} comment "{tag}"')
        script = (f"table inet {NFT_TABLE} {{}}\ndelete table inet {NFT_TABLE}\n"
                  f"table inet {NFT_TABLE} {{\n  chain vq_forward {{\n    type filter hook forward priority mangle; policy accept;\n"
                  + "\n".join(lines) + "\n  }\n}\n")
        return self._run(["nft", "-f", "-"], stdin=script)
