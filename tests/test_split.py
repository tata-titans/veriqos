"""SPLIT-01 step 2: the controller's kernel calls go through the runner. Offline: the "router" is a local
`sh` with a fake `tc` first on PATH (same code path as `ssh ... sh`). Run: python3 -m unittest tests.test_split -v"""
import json, os, stat, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "veriqos"))
import config as CFG   # noqa: E402
import runner as R     # noqa: E402

FAKE_TC = """#!/bin/sh
echo "$*" >> "$VQ_FAKE_LOG"
[ -e "$VQ_FAKE_FAIL" ] && { echo "RTNETLINK answers: No such device" >&2; exit 2; }
case "$*" in *-j*) echo '[{"kind":"cake","tins":[{"sent_bytes":1},{"sent_bytes":2},{"sent_bytes":3},{"sent_bytes":4}]}]';; esac
exit 0
"""


def write_cfg(d, **over):
    p = os.path.join(d, "c.json")
    with open(p, "w") as f:
        json.dump(over, f)
    return p


class SplitConfigTests(unittest.TestCase):
    def test_exec_requires_detector_off(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError):
                CFG.load(write_cfg(d, exec=["sh"]))
            self.assertEqual(CFG.load(write_cfg(d, exec=["sh"], detect={"enabled": False}))["exec"], ["sh"])

    def test_ssh_exec_needs_known_hosts(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError):
                CFG.load(write_cfg(d, exec={"ssh": {"host": "192.168.1.1"}}, detect={"enabled": False}))

    def test_default_is_local(self):
        self.assertIsNone(CFG.load()["exec"])


class SplitControllerTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        bindir = os.path.join(self.d, "bin")
        os.mkdir(bindir)
        tc = os.path.join(bindir, "tc")
        with open(tc, "w") as f:
            f.write(FAKE_TC)
        os.chmod(tc, os.stat(tc).st_mode | stat.S_IEXEC)
        self.log, self.fail = os.path.join(self.d, "tc.log"), os.path.join(self.d, "fail")
        self.env = {k: os.environ.get(k) for k in ("PATH", "VQ_FAKE_LOG", "VQ_FAKE_FAIL")}
        os.environ.update(PATH=bindir + os.pathsep + os.environ["PATH"], VQ_FAKE_LOG=self.log, VQ_FAKE_FAIL=self.fail)
        import controller as CT
        self.CT = CT
        a = type("A", (), {})()
        a.cfg = CFG.load(write_cfg(self.d, exec=["sh"], detect={"enabled": False}, marker="nft"))
        a.plan_down, a.plan_up, a.min_down, a.min_up = 20.0, 4.0, 2.0, 0.5
        a.logdir = a.state_dir = self.d
        self.ctl = CT.Controller(a)

    def tearDown(self):
        self.CT.RUNNER.close()
        self.CT.RUNNER = R.LocalRunner()
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def calls(self):
        with open(self.log) as f:
            return f.read().splitlines()

    def test_runner_is_shared_by_controller_and_marker(self):
        self.assertTrue(self.CT.RUNNER.remote)
        self.assertIs(self.ctl.marker.runner, self.CT.RUNNER)

    def test_rate_change_and_stats_go_through_the_remote_shell(self):
        ok, _ = self.CT.tc("qdisc", "change", "dev", "lan0", "root", "cake", "bandwidth", "15000kbit")
        self.assertTrue(ok)
        self.assertEqual(self.ctl.cake_tins("lan0")[2], {"sent_bytes": 3})
        self.assertIn("qdisc change dev lan0 root cake bandwidth 15000kbit", self.calls())
        self.assertEqual(self.CT.RUNNER.opens, 1)

    def test_remote_failure_is_surfaced_not_hidden(self):
        open(self.fail, "w").close()
        ok, msg = self.CT.tc("qdisc", "change", "dev", "lan0", "root", "cake", "bandwidth", "15000kbit")
        self.assertFalse(ok)
        self.assertIn("No such device", msg)
        self.assertIsNone(self.ctl.cake_tins("lan0"))

    def test_missing_counter_keeps_limit_and_logs_once(self):
        d = self.ctl.dirs["down"]
        d.dev = "vq-no-such-dev"            # remote read of /sys/... fails
        before = d.rate_kbit
        for i in range(3):
            self.ctl.control(d, [0.01], 1000.0 + 0.2 * i)
        self.assertEqual(d.rate_kbit, before)
        self.assertEqual([x["event"] for x in self.ctl.decisions].count("counter_unavailable"), 1)


if __name__ == "__main__":
    unittest.main()
