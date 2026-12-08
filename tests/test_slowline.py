"""Slow-line fix (8 Dec 2026): after the line drops by MORE than half (10 -> 1 Mbit/s), the first "line slower" cut
stops at half the old limit, and the traffic can then never fill the new limit, so no other rule cut again: in the
lab (run_experiment.py slowline) the limit stuck at ~4.4 Mbit/s on a 1 Mbit/s line with a queue of seconds.
Now a burst measured after the cut, while the queue is still big, keeps cutting toward 80% of the measured line
(at most half per step, each step checked by a new burst). Run: python3 -m unittest tests.test_slowline -v"""
import os, sys, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))
from test_ctrl01 import make, CT   # noqa: E402


class SlowLineTests(unittest.TestCase):
    def setUp(self):
        self.p = mock.patch.object(CT, "tc", return_value=(True, "")); self.p.start()
        self.c = make(10, 3, 0.5, 0.25)
        self.d = self.c.dirs["down"]
        self.d.min_kbit = 500            # as configs/lab-lowfloor.json (min_down_mbit 0.5, floor_of_start 0.05)

    def tearDown(self):
        self.p.stop()

    def after_cut(self, now, before, rate, line_kbit, delta, tid):
        """State right after a 'line slower' cut that asked for a burst; the burst then measured line_kbit."""
        c, d = self.c, self.d
        d.set_rate(rate)
        d.slow_check = {"t": now - 0.8, "before": before, "tid": tid}
        c.train_est.append((now, line_kbit, tid + 1))
        c.tid_sent = tid + 1
        d.delta_ms = delta
        d.ach_hist.append((now, line_kbit))
        return c.autorate(d, now, line_kbit, line_kbit / d.rate_kbit)

    def test_keeps_cutting_to_the_measured_line(self):
        now, rate, before, tid, notes = 1000.0, 4430.0, 8870.0, 5, []
        for _ in range(3):
            note = self.after_cut(now, before, rate, 1000, 800, tid)
            notes.append(note)
            before, rate, tid, now = rate, self.d.rate_kbit, tid + 1, now + 1.2
        self.assertAlmostEqual(self.d.rate_kbit, 800, delta=1, msg=notes)   # 80% of the measured 1.0 Mbit/s
        self.assertIn("cut again", notes[0])
        self.assertAlmostEqual(2215, 4430 * CT.SLOWER_MAX_CUT, delta=1)      # first step: at most half

    def test_no_further_cut_once_the_queue_drained(self):
        note = self.after_cut(1000.0, 8870, 4430, 1000, 5, 5)                # delay back to normal
        self.assertEqual(self.d.rate_kbit, 4430, note)

    def test_fast_burst_still_undoes_a_wrong_cut(self):
        note = self.after_cut(1000.0, 8870, 4430, 9500, 5, 5)                # line still measures fast
        self.assertGreater(self.d.rate_kbit, 4430, note)

    def test_never_below_the_minimum(self):
        self.after_cut(1000.0, 1200, 900, 300, 800, 5)                       # line measures 0.3 Mbit/s
        self.assertGreaterEqual(self.d.rate_kbit, self.d.min_kbit)


if __name__ == "__main__":
    unittest.main()
