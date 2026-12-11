"""Line-recovery fix (12 Dec 2026). Cloud-game test cg20-5a on the gateway (Xbox Cloud + a 4-stream download on one
laptop, emulated line 20 -> 5 -> 20 Mbit/s, VeriQoS in ICMP mode = no burst server): in all 4 VeriQoS phases where
the game ran through the drop, the download limit walked down to the 1 Mbit/s floor in the slow minute and stayed at
1-2 Mbit/s for the whole minute after the line came back to 20, while CAKE's own counters showed 13-15 Mbit/s
ARRIVING at the queue and the line delay was normal. Plain CAKE at 17 recovered at once.

Two changes, both download only and both driven by CAKE's arrival counter (what the line really delivered):
  1. more arrives than our limit lets through (>= 1.3x, 2 s) while the line delay is normal -> jump to 90% of it;
  2. once cuts proved useless (the queue sits upstream, fed by traffic that does not slow down), for 30 s no cut
     goes below 90% of what the line still delivers.
Offline, drives Controller.autorate tick by tick. Run: python3 -m unittest tests.test_recovery -v"""
import os, sys, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))
from test_ctrl01 import make, CT   # noqa: E402


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.p = mock.patch.object(CT, "tc", return_value=(True, "")); self.p.start()
        self.c = make(20, 3, 1.0, 0.9)            # gateway config: plan 20, min_down 1, floor_of_start 0.05
        self.d = self.c.dirs["down"]
        self.d.min_kbit = 1000
        self.now = 1000.0

    def tearDown(self):
        self.p.stop()

    def run_ticks(self, seconds, achieved, delta, arrival):
        """achieved/delta/arrival: numbers or functions of (second, limit kbit). Arrival is read once a second."""
        c, d, notes, lims = self.c, self.d, [], []
        f = lambda v, s: v(s, d.rate_kbit) if callable(v) else v
        for i in range(int(seconds / CT.TICK_S)):
            self.now += CT.TICK_S
            s = i * CT.TICK_S
            if i % 5 == 0:
                d.arrivals.append((self.now, f(arrival, s), d.rate_kbit))
            dl = f(delta, s)
            d.delta_ms = dl
            d.dhist.append((self.now, dl))
            while d.dhist and d.dhist[0][0] < self.now - CT.ARRIVAL_CLEAR_S:
                d.dhist.popleft()
            ach = f(achieved, s)
            d.ach_hist.append((self.now, ach))
            while d.ach_hist and d.ach_hist[0][0] < self.now - CT.PEAK_WINDOW_S:
                d.ach_hist.popleft()
            note = c.autorate(d, self.now, ach, ach / d.rate_kbit)
            if note:
                notes.append((round(s, 1), note))
            lims.append(d.rate_kbit)
        return notes, lims

    def test_climbs_back_after_the_line_returns(self):
        """12 Dec, last minute of each VeriQoS phase: limit ~1.0 Mbit/s, our queue full (achieved = limit), 13-15
        Mbit/s arriving, line delay normal with a game-burst bump (+20..90 ms) every 2-3 s. Before: the limit stayed
        at 1-2 Mbit/s for 60 s. Now: >= 11 Mbit/s within 3 s, and it stays up."""
        self.d.set_rate(1000)
        spikes = lambda s, lim: 45.0 if int(s * 5) % 12 == 0 else 2.0
        notes, lims = self.run_ticks(20, lambda s, lim: lim, spikes, 14000)
        t3 = lims[int(3 / CT.TICK_S)]
        self.assertGreaterEqual(t3, 11000, notes[:6])
        self.assertGreaterEqual(min(lims[int(3 / CT.TICK_S):]), 9000, notes)
        self.assertIn("line delivers more than our limit", notes[0][1])

    def test_no_jump_while_the_line_is_queued(self):
        """Slow minute: more arrives than we pass, but the delay is high (the line itself is the bottleneck): no
        jump. (The useless-cut rule may restore the limit to 90% of what arrives, never above it.)"""
        self.d.set_rate(2000)
        notes, lims = self.run_ticks(6, lambda s, lim: lim, 400.0, 5000)
        self.assertLessEqual(max(lims), 0.9 * 5000 + 1, notes)
        self.assertFalse(any("line delivers" in n for _, n in notes), notes)

    def test_normal_download_is_not_jumped(self):
        """TCP filling our limit: a few % more arrives than we pass (CAKE drops a little). Nothing changes."""
        self.d.set_rate(15000)
        notes, _ = self.run_ticks(10, lambda s, lim: lim, 2.0, lambda s, lim: 1.05 * lim)
        self.assertFalse(any("line delivers" in n for _, n in notes), notes)

    def test_slow_minute_holds_near_the_line_instead_of_the_floor(self):
        """12 Dec slow minute: line 5 Mbit/s, the game keeps pushing, so the line queue (+400 ms) does not drain
        whatever our limit is; 5 Mbit/s keeps arriving. Before: cuts walked the limit to the 1 Mbit/s floor (45-70%
        game packet loss in our queue). Now: after cuts proved useless it holds >= 90% of what arrives."""
        self.d.set_rate(4000)                      # just after the 'line slower' cut (80% of 5)
        notes, lims = self.run_ticks(40, lambda s, lim: min(lim, 5000), 400.0, 5000)
        after = lims[int(15 / CT.TICK_S):]
        self.assertGreaterEqual(min(after), 0.9 * 5000 * 0.99, notes)
        self.assertGreater(min(lims), 1500, notes)

    def test_stuck_hold_expires(self):
        """The hold lasts until 30 s after the line queue is gone; then normal cuts work again."""
        d = self.d
        d.set_rate(4500)
        d.useless_t = self.now
        d.arrivals.append((self.now, 5000, 4500))
        self.assertGreater(self.c.stuck_floor(d, self.now + 1), 4000)
        self.assertEqual(self.c.stuck_floor(d, self.now + CT.STUCK_MEMORY_S + 1), 0)

    def test_hold_follows_a_line_that_gets_slower_still(self):
        """The hold is 90% of what arrives NOW, so if the line drops further, so does the hold."""
        self.d.set_rate(4500)
        self.d.useless_t = self.now
        self.d.arrivals.append((self.now, 2000, 4500))
        self.assertAlmostEqual(self.c.stuck_floor(self.d, self.now + 0.1), 1800, delta=1)

    def test_upload_unchanged(self):
        """Upload arrivals are the home's own demand, not line evidence: the jump is download only."""
        u = self.c.dirs["up"]
        u.set_rate(1000)
        u.arrivals.extend([(self.now - 1, 9000, 1000), (self.now, 9000, 1000)])
        u.dhist.append((self.now, 1.0)); u.delta_ms = 1.0
        note = self.c.autorate(u, self.now + 0.2, 1000, 1.0)
        self.assertFalse(note and "line delivers" in note)


if __name__ == "__main__":
    unittest.main()
