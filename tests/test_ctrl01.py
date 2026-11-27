"""CTRL-01: the speed limit must not collapse on a noisy but idle line, and must still follow a real drop.
Offline, drives Controller.autorate tick by tick. Run: python3 -m unittest tests.test_ctrl01 -v"""
import json, os, sys, tempfile, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "veriqos"))
import config as CFG   # noqa: E402
import marker as M     # noqa: E402
import controller as CT  # noqa: E402


def make(plan_down, plan_up, min_down=1.8, min_up=0.6):
    a = type("A", (), {})()
    a.cfg = CFG.load(); a.plan_down, a.plan_up, a.min_down, a.min_up = plan_down, plan_up, min_down, min_up
    a.logdir = a.state_dir = tempfile.mkdtemp()
    with mock.patch.object(M, "run", return_value=(True, "")):
        return CT.Controller(a)


def tick(c, d, now, ach, delta):
    d.delta_ms = delta
    d.ach_hist.append((now, ach))
    while d.ach_hist and d.ach_hist[0][0] < now - CT.PEAK_WINDOW_S:
        d.ach_hist.popleft()
    c.autorate(d, now, ach, ach / d.rate_kbit)


class Ctrl01Tests(unittest.TestCase):
    def setUp(self):
        self.p = mock.patch.object(CT, "tc", return_value=(True, "")); self.p.start()

    def tearDown(self):
        self.p.stop()

    def test_idle_noisy_real_line_keeps_the_limit(self):
        """Replay of P1 (real laptop router on an iPhone hotspot, 26 Nov): per-second usage and outside delay,
        each second's bytes arriving in one 0.2 s burst. Before the fix the limit fell 17.1 -> 5.1 Mbit/s here
        (and to the 1.8 minimum live). Pass (Codex band A form): >= 95% of ticks at >= 80% of the start limit, and
        never below 60% (short back-offs on bursts are allowed; the useless-cut guard restores them)."""
        rows = json.load(open(os.path.join(ROOT, "tests", "data", "p1_laptop_router.json")))["rows"]
        for name, col_a, col_d in (("down", 1, 3), ("up", 2, 4)):
            c = make(18, 6); d = c.dirs[name]; start = d.rate_kbit; now = 1000.0; lims = []
            for r in rows[:120]:
                for k in range(5):
                    now += CT.TICK_S
                    tick(c, d, now, (r[col_a] or 0) * 1000 * (5 if k == 0 else 0), r[col_d] or 0.0)
                    lims.append(d.rate_kbit)
            ok = sum(x >= 0.80 * start for x in lims) / len(lims)
            self.assertGreaterEqual(ok, 0.95, f"{name}: only {ok:.0%} of ticks at >= 80% of {start:.0f} kbit/s")
            self.assertGreaterEqual(min(lims), 0.60 * start, f"{name}: limit fell to {min(lims):.0f} kbit/s")

    def test_real_drop_20_to_8_still_settles_fast(self):
        """Busy download, line 20 -> 8 Mbit/s: limit inside 6.4-8 Mbit/s within 5 s and staying 3 s (Codex gate B)."""
        c = make(20, 4); d = c.dirs["down"]; now = 1000.0; post = []
        for i in range(150):
            line = 20000 if i < 50 else 8000
            now += CT.TICK_S
            tick(c, d, now, min(d.rate_kbit, line), 40.0 if d.rate_kbit > 0.97 * line else 2.0)
            if i >= 50:
                post.append(d.rate_kbit)
        settle = next((i for i in range(len(post) - 15) if all(6400 <= x <= 8000 for x in post[i:i + 15])), None)
        self.assertIsNotNone(settle)
        self.assertLessEqual(settle * CT.TICK_S, 5.0)

    def test_one_cut_never_more_than_half(self):
        c = make(20, 4); d = c.dirs["down"]; now = 1000.0
        for _ in range(15):
            now += CT.TICK_S; tick(c, d, now, 19000, 1.0)          # busy at the limit
        before = d.rate_kbit
        now += CT.TICK_S; tick(c, d, now, 2000, 60.0)              # throughput collapses + big delay in one tick
        self.assertGreaterEqual(d.rate_kbit, 0.5 * before - 1)


if __name__ == "__main__":
    unittest.main()


class ExperimentApiTests(unittest.TestCase):
    def test_modes_change_the_kernel_and_policy(self):
        c = make(20, 4); calls = []
        with mock.patch.object(CT, "tc", side_effect=lambda *a: (calls.append(a), (True, ""))[1]), \
             mock.patch.object(M, "run", return_value=(True, "")):
            self.assertEqual(c.api_experiment({"mode": "none"})[0], 200)
            self.assertEqual([a[:2] for a in calls], [("qdisc", "del")] * 2)
            self.assertEqual(c.policy, {"autorate": False, "experiment": "none"})
            calls.clear()
            code, body = c.api_experiment({"mode": "fixed", "down_mbit": 12, "up_mbit": 3})
            self.assertEqual((code, body["rates_mbit"]), (200, {"down": 12.0, "up": 3.0}))
            self.assertTrue(all(a[:2] == ("qdisc", "replace") and "cake" in a for a in calls))
            self.assertFalse(c.policy["autorate"])
            code, body = c.api_experiment({"mode": "auto"})
            self.assertEqual((code, body["rates_mbit"]["down"], c.policy["autorate"]), (200, 19.0, True))
            self.assertEqual(c.api_experiment({"mode": "fixed"})[0], 400)
            self.assertEqual(c.api_experiment({"mode": "off"})[0], 400)
        self.assertEqual([d["event"] for d in c.decisions].count("experiment"), 3)
