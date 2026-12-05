"""CTRL-02: the 5 Dec gateway collapse (CTRL-01 run A on the real laptop router) must not happen again, and an idle
line must climb back to the normal limit by itself. Offline, drives Controller.autorate tick by tick for BOTH directions
(so the shared "ping fallback" delay can be replayed). Run: python3 -m unittest tests.test_ctrl02 -v

The 5 Dec run (main 15a2bea, plan 20/9 Mbit/s, start 19/8.55, minimum 2.0/0.9, speed checker on ping fallback = one
round-trip delay for both directions). Decision log, 71 s in, all within ~2 s:
    up:   8.3 -> 4.1 (half), 4.1 -> 2.1 (half), 2.1 -> 1.0 (80% of throughput), 1.0 -> 0.9 (queue not draining)
    down: 17.1 -> 8.6 (half), 8.6 -> 5.6 (80% of throughput), then easing down to ~3.8
Trigger: a short burst from one Wi-Fi client. Upload then sat at the 0.9 minimum on an idle line.
The raw per-tick log was not available here, so INCIDENT below is RECONSTRUCTED, not measured. On the old controller
(main 15a2bea) it gives the same shape: upload 8.6 -> 7.7 -> 3.8 -> 1.9 -> 1.0 -> 0.9 (the minimum) within 1.2 s,
download 19 -> 17.1 -> 8.6 -> 5.6 -> 4.8 -> 3.2 -> 2.4, and neither came back on the idle line afterwards."""
import os, sys, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))
from test_ctrl01 import make, CT   # noqa: E402

# per 0.2 s tick: (upload kbit/s, download kbit/s, shared delay rise ms)
IDLE = (50, 120, 1.0)
INCIDENT = ([(7000, 16000, 24), (7000, 16000, 24), (2500, 9000, 22), (2400, 7000, 22), (1300, 7000, 43),
             (1300, 6000, 43), (1200, 5000, 40), (1200, 4000, 35), (1100, 3500, 30), (1100, 3500, 25),
             (900, 3000, 22), (800, 2500, 18)]
            + [(300, 800, 8)] * 5)


def run(ticks, plan=(20, 9), mins=(2.0, 0.9), shared=True, start=1000.0):
    c = make(plan[0], plan[1], mins[0], mins[1])
    now, log = start, []
    for up, down, delta in ticks:
        now += CT.TICK_S
        c.delay_shared = shared
        for name, ach in (("down", down), ("up", up)):
            d = c.dirs[name]
            d.delta_ms = delta
            d.ach_hist.append((now, ach))
            while d.ach_hist and d.ach_hist[0][0] < now - CT.PEAK_WINDOW_S:
                d.ach_hist.popleft()
            note = c.autorate(d, now, ach, ach / d.rate_kbit)
            log.append((now, name, d.rate_kbit, note))
    return c, log


def scenario(idle_after_s=60, longer=0):
    """71 s quiet, the short burst (optionally `longer` extra busy ticks first), then a quiet line again."""
    return ([IDLE] * int(71 / CT.TICK_S) + [INCIDENT[0]] * longer + INCIDENT
            + [IDLE] * int(idle_after_s / CT.TICK_S))


class Ctrl02Tests(unittest.TestCase):
    def setUp(self):
        self.p = mock.patch.object(CT, "tc", return_value=(True, "")); self.p.start()

    def tearDown(self):
        self.p.stop()

    def test_short_burst_costs_at_most_one_halving(self):
        """Shared (ping) delay, as on 5 Dec, with the burst 0-8 ticks longer than reconstructed. (With separate
        delays, a longer burst followed by a steady 1.2 Mbit/s and a standing upload queue IS what a slower line looks
        like, so a second, paced cut is then correct; test_real_upload_drop_still_followed covers that side.)"""
        for longer in (0, 2, 4, 8):
            with self.subTest(longer=longer):
                self.one_halving(*run(scenario(longer=longer), shared=True))
        self.one_halving(*run(scenario(), shared=False))

    def one_halving(self, c, log):
        for name in ("down", "up"):
            start = c.dirs[name].base_kbit
            low = min(r for _, n, r, _ in log if n == name)
            # one halving, plus at most two 10% back-offs before it (0.9 x 0.9 x 0.5 = 40%)
            self.assertGreaterEqual(low, 0.40 * start - 1, f"{name}: fell to {low} kbit/s (start {start:.0f})")
            slower = [t for t, n, _, note in log if n == name and note and note.startswith("line slower")]
            self.assertLessEqual(len(slower), 1, f"{name}: {len(slower)} 'line slower' cuts for one short burst")
            down = [(t, r) for t, n, r, _ in log if n == name]
            steps = [b[0] for a, b in zip(down, down[1:]) if b[1] < a[1]]
            self.assertTrue(all(b - a >= CT.TICK_S * 2 - 1e-6 for a, b in zip(steps, steps[1:])),
                            f"{name}: cuts stacked 0.2 s apart: {steps}")

    def test_never_sits_at_the_minimum(self):
        c, log = run(scenario())
        for name in ("down", "up"):
            floor = c.dirs[name].min_kbit
            self.assertFalse([t for t, n, r, _ in log if n == name and r <= floor], f"{name} hit the minimum")

    def test_idle_line_climbs_back_to_the_normal_limit(self):
        c, log = run(scenario(idle_after_s=60))
        t_end_burst = 1000.0 + (int(71 / CT.TICK_S) + len(INCIDENT)) * CT.TICK_S
        for name in ("down", "up"):
            d = c.dirs[name]
            back = next((t for t, n, r, _ in log if n == name and t > t_end_burst and r >= 0.95 * d.base_kbit), None)
            self.assertIsNotNone(back, f"{name} never recovered (now {d.rate_kbit} of {d.base_kbit:.0f})")
            self.assertLessEqual(back - t_end_burst, 30.0, f"{name} took {back - t_end_burst:.1f} s to recover")
            self.assertLessEqual(d.rate_kbit, d.base_kbit + 1, "idle recovery must stop at the normal limit")

    def test_stuck_at_the_old_minimum_recovers_too(self):
        """Exactly the state the gateway was left in: upload at 0.9, download at 3.8, line idle."""
        c = make(20, 9, 2.0, 0.9)
        c.dirs["up"].rate_kbit, c.dirs["down"].rate_kbit = 900, 3800
        now = 1000.0
        for _ in range(int(60 / CT.TICK_S)):
            now += CT.TICK_S
            for d in c.dirs.values():
                d.delta_ms = 1.0
                c.autorate(d, now, 50, 50 / d.rate_kbit)
        for name, d in c.dirs.items():
            self.assertGreaterEqual(d.rate_kbit, 0.95 * d.base_kbit, f"{name} still at {d.rate_kbit}")

    def test_no_recovery_while_the_line_is_queued(self):
        """Recovery is for a quiet line only: with a queue showing, the limit must not climb."""
        c = make(20, 9, 2.0, 0.9)
        d = c.dirs["up"]; d.rate_kbit = 3000; now = 1000.0
        for _ in range(int(30 / CT.TICK_S)):
            now += CT.TICK_S
            d.delta_ms = CT.MILD_MS + 1
            c.autorate(d, now, 50, 50 / d.rate_kbit)
        self.assertEqual(d.rate_kbit, 3000)

    def test_shared_delay_does_not_cut_the_quiet_direction(self):
        """Ping fallback: download queue, upload nearly idle. Only the download may be cut."""
        ticks = [IDLE] * 50 + [(400, 19000, 1.0)] * 15 + [(400, 9000, 40.0)] * 20 + [(400, 9000, 2.0)] * 20
        c, log = run(ticks)
        up_cuts = [note for _, n, _, note in log if n == "up" and note and "->" in note
                   and not note.startswith("line idle")]
        self.assertEqual(up_cuts, [])
        self.assertLess(min(r for _, n, r, _ in log if n == "down"), c.dirs["down"].base_kbit)

    def test_floor_is_a_share_of_the_start_limit(self):
        c = make(20, 9, 2.0, 0.9)
        self.assertEqual(c.dirs["up"].min_kbit, int(CT.MIN_OF_START * 9 * 1000 * CT.START_FRACTION))
        self.assertEqual(c.dirs["up"].cfg_min_kbit, 900)
        c = make(20, 9, 5.0, 4.0)                     # a configured minimum above the share wins
        self.assertEqual(c.dirs["up"].min_kbit, 4000)

    def test_real_upload_drop_still_followed(self):
        """Busy upload, line 9 -> 3 Mbit/s: the limit must still come down to the new line (cuts are just paced)."""
        c = make(20, 9, 2.0, 0.9); d = c.dirs["up"]; now = 1000.0; post = []
        for i in range(150):
            line = 9000 if i < 50 else 3000
            now += CT.TICK_S
            ach = min(d.rate_kbit, line)
            d.delta_ms = 40.0 if d.rate_kbit > 0.97 * line else 2.0
            d.ach_hist.append((now, ach))
            while d.ach_hist and d.ach_hist[0][0] < now - CT.PEAK_WINDOW_S:
                d.ach_hist.popleft()
            c.autorate(d, now, ach, ach / d.rate_kbit)
            if i >= 50:
                post.append(d.rate_kbit)
        settle = next((i for i in range(len(post) - 15) if all(x <= 3000 for x in post[i:i + 15])), None)
        self.assertIsNotNone(settle, f"upload never settled under the 3 Mbit/s line: {post[-5:]}")
        self.assertLessEqual(settle * CT.TICK_S, 6.0)


if __name__ == "__main__":
    unittest.main()
