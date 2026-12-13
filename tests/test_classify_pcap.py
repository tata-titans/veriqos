"""tools/classify_pcap.py: reads pcap and pcapng, replays flows through the gateway detector (rules + ML).
Standard library only. Run: python3 -m unittest discover -s tests"""
import io, os, random, struct, sys, tempfile, unittest
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import classify_pcap as CP   # noqa: E402

HOME_CALL, HOME_DL, REMOTE = "192.168.1.20", "192.168.1.30", "203.0.113.7"


def _frame(src, dst, sp, dp, proto, length):
    a = lambda s: bytes(int(x) for x in s.split("."))
    l4 = struct.pack("!HH", sp, dp) + (b"\0" * 16 if proto == 6 else struct.pack("!HH", length - 20, 0))
    ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, length, 0, 0, 64, proto, 0, a(src), a(dst))
    return (b"\0" * 12 + b"\x08\x00" + ip + l4)[:96]


def _packets(seconds=20):
    rnd, out, t = random.Random(1), [], 1000.0
    for i in range(seconds * 30):                       # call-like UDP: 30 frames/s each way
        for d in (1, -1):
            for k in range(rnd.randint(1, 3)):
                n = rnd.randint(300, 1200)
                ts = t + i / 30 + rnd.uniform(0, 0.004) + k * 0.0003
                out.append((ts, _frame(HOME_CALL, REMOTE, 50000, 3478, 17, n) if d > 0
                            else _frame(REMOTE, HOME_CALL, 3478, 50000, 17, n)))
    for i in range(seconds * 600):                      # TCP download: full packets down, ACKs up
        ts = t + i / 600
        out.append((ts, _frame(HOME_DL, REMOTE, 40000, 443, 6, 52) if i % 3 == 0
                    else _frame(REMOTE, HOME_DL, 443, 40000, 6, 1400)))
    out.append((t, _frame("192.168.1.5", "192.168.1.6", 1, 2, 17, 100)))     # local only: ignored
    return sorted(out)


def write_pcap(path, pkts):
    with open(path, "wb") as f:
        f.write(struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 96, 1))
        for ts, b in pkts:
            s = int(ts)
            f.write(struct.pack("<IIII", s, int((ts - s) * 1e6), len(b), len(b)) + b)


def write_pcapng(path, pkts):
    def blk(t, body):
        body += b"\0" * (-len(body) % 4)
        return struct.pack("<II", t, 12 + len(body)) + body + struct.pack("<I", 12 + len(body))
    with open(path, "wb") as f:
        f.write(blk(0x0A0D0D0A, struct.pack("<IHHq", 0x1A2B3C4D, 1, 0, -1)))
        f.write(blk(1, struct.pack("<HHI", 1, 0, 96) + struct.pack("<HHB3x", 9, 1, 9) + struct.pack("<HH", 0, 0)))
        for ts, b in pkts:
            ns = int(round(ts * 1e9))
            f.write(blk(6, struct.pack("<IIIII", 0, ns >> 32, ns & 0xFFFFFFFF, len(b), len(b)) + b))


class ClassifyPcapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp()
        pk = _packets()
        cls.pcap, cls.pcapng = os.path.join(cls.d, "t.pcap"), os.path.join(cls.d, "t.pcapng")
        write_pcap(cls.pcap, pk)
        write_pcapng(cls.pcapng, pk)

    def run_tool(self, path):
        out = os.path.join(self.d, "o.json")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(self._main(path, out), 0)
        import json
        return {(f["proto"], f["home"]): f for f in json.load(open(out))["flows"]}

    def _main(self, path, out):
        old = sys.argv
        sys.argv = ["classify_pcap.py", path, "--json", out]
        try:
            return CP.main()
        finally:
            sys.argv = old

    def test_pcap_and_pcapng_give_the_same_answer(self):
        a, b = self.run_tool(self.pcap), self.run_tool(self.pcapng)
        self.assertEqual(set(a), {("udp", HOME_CALL), ("tcp", HOME_DL)})       # local-only flow left out
        for k in a:
            self.assertEqual(a[k]["packets"], b[k]["packets"])
            self.assertEqual(a[k]["ml"]["labels"], b[k]["ml"]["labels"])

    def test_call_is_protected_download_is_not(self):
        f = self.run_tool(self.pcap)
        call, dl = f[("udp", HOME_CALL)], f[("tcp", HOME_DL)]
        for det in ("rules", "ml"):
            self.assertIsNotNone(call[det]["protected_after_s"], det)
            self.assertLessEqual(call[det]["protected_after_s"], 10, det)
            self.assertIsNone(dl[det]["protected_after_s"], det)

    def test_not_a_capture(self):
        p = os.path.join(self.d, "x.pcap")
        open(p, "wb").write(b"hello world, not a capture")
        with self.assertRaises(ValueError):
            list(CP.read_packets(p))


if __name__ == "__main__":
    unittest.main()
