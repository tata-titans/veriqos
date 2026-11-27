"""Dashboard history store. Offline. Run: python3 -m unittest tests.test_history -v"""
import os, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "veriqos"))
import history as H  # noqa: E402


def point(t, rtt=20.0, down=10.0, loss=0.0):
    return {"t": t, "rtt_ms": rtt, "jitter_ms": 1.0, "probe_loss_pct": loss, "mbit": {"down": down, "up": 1.0},
            "limit_mbit": {"down": 19.0, "up": 3.8}, "queue_ms": {"down": 2.0, "up": None},
            "added_ms": {"down": 3.0, "up": 1.0}, "cake_drop_pct": {"down": None}, "mos": 4.3}


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.now = 1_000_000.0
        self.h = H.History(os.path.join(self.d, "h.sqlite"), clock=lambda: self.now)

    def tearDown(self):
        self.h.close()

    def test_window_is_bucketed_with_avg_and_worst(self):
        for i in range(3600):
            self.h.record(point(self.now - 3600 + i + 1, rtt=20 + (i % 10), down=5.0))
        q = self.h.query("1h")
        self.assertEqual(q["bucket_s"], 12.0)
        self.assertEqual(len(q["points"]), 300)
        p = q["points"][0]           # seconds 1..12 of the window: rtt 20..29 then 20, 21
        self.assertEqual((p["rtt_ms_max"], p["down_mbit_avg"], p["n"]), (29.0, 5.0, 12))
        self.assertAlmostEqual(p["rtt_ms_avg"], (sum(range(20, 30)) + 20 + 21) / 12, places=2)
        self.assertEqual(q["seconds_recorded"], 3600)

    def test_unmeasured_stays_null_not_zero(self):
        self.h.record(point(self.now - 5))
        p = self.h.query("10m")["points"][0]
        self.assertIsNone(p["queue_up_ms_max"])
        self.assertIsNone(p["drop_down_pct_avg"])
        self.assertEqual(p["queue_down_ms_max"], 2.0)

    def test_gap_means_no_bucket(self):
        self.h.record(point(self.now - 590)); self.h.record(point(self.now - 5))
        self.assertEqual(len(self.h.query("10m")["points"]), 2)

    def test_events_and_window_limits(self):
        self.h.event(self.now - 30, "rollback", "ROLLED BACK: lag got worse")
        self.h.event(self.now - 7200, "intent", "old")
        ev = self.h.query("10m")["events"]
        self.assertEqual([e["event"] for e in ev], ["rollback"])

    def test_survives_restart(self):
        self.h.record(point(self.now - 10)); self.h.close()
        self.h = H.History(os.path.join(self.d, "h.sqlite"), clock=lambda: self.now)
        self.assertEqual(self.h.query("10m")["seconds_recorded"], 1)

    def test_old_rows_pruned(self):
        self.h.record(point(self.now - 8 * 86400))
        self.h.record(point(self.now))          # triggers prune (first call)
        self.h.flush()
        n = self.h.db.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
        self.assertEqual(n, 1)

    def test_bad_values_never_break_the_loop(self):
        self.assertTrue(self.h.record(dict(point(self.now), rtt_ms=float("nan"), mos="x")))
        self.assertFalse(self.h.record({"no_t": 1}))
        with self.assertRaises(ValueError):
            self.h.query("forever")


if __name__ == "__main__":
    unittest.main()
