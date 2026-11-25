#!/usr/bin/env python3
"""Which reflectors in the config answer ICMP timestamp requests (type 13)?
VeriQoS's real-router speed checker prefers them (upload and download delay
measured separately); the others can still be used with normal ping.
Sends 5 requests to each, 0.2 s apart. Needs root (raw socket)."""
import argparse, os, socket, struct, sys, time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "veriqos"))
import config as C


def csum(b):
    if len(b) % 2:
        b += b"\0"
    v = sum(struct.unpack(f"!{len(b) // 2}H", b))
    v = (v >> 16) + (v & 0xFFFF)
    v += v >> 16
    return (~v) & 0xFFFF


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config")
    p.add_argument("reflectors", nargs="*")
    a = p.parse_args()
    refl = a.reflectors or C.load(a.config)["probe"].get("reflectors") or []
    s = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
    s.settimeout(0.5)
    ident = os.getpid() & 0xFFFF
    for r in refl:
        ok, rtts = 0, []
        for seq in range(5):
            t = time.time()
            ms = int((t % 86400) * 1000)
            hdr = struct.pack("!BBHHHIII", 13, 0, 0, ident, seq, ms, 0, 0)
            s.sendto(struct.pack("!BBHHHIII", 13, 0, csum(hdr), ident, seq, ms, 0, 0), (r, 0))
            end = t + 0.5
            while time.time() < end:
                try:
                    data, addr = s.recvfrom(2048)
                except socket.timeout:
                    break
                icmp = data[(data[0] & 0x0F) * 4:]
                if addr[0] == r and icmp[0] == 14 and struct.unpack_from("!HH", icmp, 4) == (ident, seq):
                    ok += 1; rtts.append((time.time() - t) * 1000); break
            time.sleep(0.2)
        verdict = "OK (timestamps)" if ok >= 3 else "no timestamp replies -> VeriQoS will use normal ping for it"
        print(f"{r:>16}: {ok}/5 replies{f', rtt ~{min(rtts):.0f} ms' if rtts else ''}  {verdict}")


if __name__ == "__main__":
    main()
