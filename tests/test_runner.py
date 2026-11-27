"""SPLIT-01 runner tests. Offline: the remote shell is a local `sh`, which is the same code path
as `ssh ... sh` (only the prefix differs). Run: python3 -m unittest tests.test_runner -v"""
import os, sys, tempfile, time, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "veriqos"))
import runner as R   # noqa: E402
import marker as M   # noqa: E402


class ShellRunnerTests(unittest.TestCase):
    def setUp(self):
        self.r = R.ShellRunner(["sh"], reopen_backoff_s=0.0)

    def tearDown(self):
        self.r.close()

    def test_stdout_stderr_rc_kept_apart(self):
        res = self.r.run(["sh", "-c", 'echo out; echo err >&2; exit 3'])
        self.assertEqual((res.rc, res.out, res.err), (3, "out\n", "err\n"))
        self.assertFalse(res.ok)
        self.assertEqual(res.msg, "err")

    def test_one_session_many_commands(self):
        for i in range(50):
            self.assertEqual(self.r.run(["echo", str(i)]).out, f"{i}\n")
        self.assertEqual(self.r.opens, 1)

    def test_no_trailing_newline_and_empty_output(self):
        self.assertEqual(self.r.run(["printf", "abc"]).out, "abc")
        self.assertEqual(self.r.run(["true"]), (0, "", ""))

    def test_awkward_arguments_are_quoted(self):
        arg = "a b 'c' \"d\" $HOME `x` ; rm -rf /nonexistent \\ *"
        self.assertEqual(self.r.run(["printf", "%s", arg]).out, arg)

    def test_stdin_delivered_exactly_even_with_marker_like_text(self):
        text = "table inet veriqos {}\nEOF\nVQ0000IN\n$(echo no)\n"
        self.assertEqual(self.r.run(["cat"], stdin=text).out, text)

    def test_command_cannot_swallow_the_protocol(self):
        # `cat` with no stdin must get /dev/null, not the session's command stream
        self.assertEqual(self.r.run(["cat"]).out, "")
        self.assertEqual(self.r.run(["echo", "still here"]).out, "still here\n")

    def test_timeout_kills_session_and_next_call_recovers(self):
        t0 = time.monotonic()
        res = self.r.run(["sleep", "5"], timeout=0.4)
        self.assertEqual(res.rc, R.TIMEOUT_RC)
        self.assertLess(time.monotonic() - t0, 2.5)
        self.assertEqual(self.r.run(["echo", "ok"]).out, "ok\n")
        self.assertEqual(self.r.opens, 2)

    def test_atomic_write_then_read(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "heartbeat")
            self.assertTrue(self.r.write(p, "17 19000 3600").ok)
            self.assertEqual(self.r.read(p), "17 19000 3600\n")
            self.assertFalse(os.path.exists(p + ".tmp"))
            with self.assertRaises(OSError):
                self.r.read(os.path.join(d, "missing"))

    def test_session_death_is_reported_then_reopened(self):
        res = self.r.run(["sh", "-c", "kill -9 $PPID"])      # kills the session shell itself
        self.assertEqual(res.rc, R.DEAD_RC)
        self.assertEqual(self.r.run(["echo", "back"]).out, "back\n")


class BoundsTests(unittest.TestCase):
    def test_unreachable_far_side_fails_fast_and_backs_off(self):
        r = R.ShellRunner(["sh", "-c", "exit 255"], reopen_backoff_s=60)
        try:
            t0 = time.monotonic()
            self.assertEqual(r.run(["true"]).rc, R.DEAD_RC)
            self.assertEqual(r.run(["true"]).rc, R.DEAD_RC)   # inside backoff: no new attempt
            self.assertEqual(r.opens, 1)
            self.assertLess(time.monotonic() - t0, 3)
        finally:
            r.close()

    def test_ssh_prefix_requires_known_hosts_and_strict_checking(self):
        with self.assertRaises(ValueError):
            R.ssh_prefix("192.168.1.1")
        with tempfile.NamedTemporaryFile() as kh:
            a = R.ssh_prefix("192.168.1.1", key="/k", known_hosts=kh.name)
        self.assertIn("StrictHostKeyChecking=yes", a)
        self.assertIn("BatchMode=yes", a)
        self.assertEqual(a[-2:], ["root@192.168.1.1", "sh"])

    def test_from_config(self):
        self.assertIsInstance(R.from_config(None), R.LocalRunner)
        self.assertIsInstance(R.from_config(["sh"]), R.ShellRunner)
        with self.assertRaises(ValueError):
            R.from_config("ssh root@x")

    def test_local_runner_timeout(self):
        self.assertEqual(R.LocalRunner().run(["sleep", "3"], timeout=0.2).rc, R.TIMEOUT_RC)


class MarkerInjectionTests(unittest.TestCase):
    def test_marker_sends_nft_script_through_runner(self):
        class Fake:
            def __init__(self):
                self.calls = []

            def run(self, argv, stdin=None, timeout=5.0):
                self.calls.append((argv, stdin))
                return R.Result(0)
        f = Fake()
        m = M.Marker("nft", "lan0", "wan0", runner=f)
        ok, _ = m.set_group("intent", [{"host": "10.0.1.10", "proto": 17, "port": 40000}])
        self.assertTrue(ok)
        argv, script = f.calls[-1]
        self.assertEqual(argv, ["nft", "-f", "-"])
        self.assertIn("ip daddr 10.0.1.10 meta l4proto udp udp dport 40000 counter meta priority set 1:3", script)

    def test_marker_failure_text_comes_from_remote_stderr(self):
        class Bad:
            def run(self, argv, stdin=None, timeout=5.0):
                return R.Result(1, "", "Error: syntax error\n")
        ok, err = M.Marker("nft", "lan0", "wan0", runner=Bad()).set_group("auto", [{"host": "fd00:1::10"}])
        self.assertFalse(ok)
        self.assertEqual(err, "Error: syntax error")


if __name__ == "__main__":
    unittest.main()
