"""tools/ctrl01_live_check.py: the pass/fail reader for a real gateway CTRL-01 run.
Feeds it the real controller on the P1 replay (should PASS) and hand-made bad logs (should FAIL).
Run: python3 -m unittest tests.test_ctrl01_live_check -v"""
import contextlib, io, json, os, sys, tempfile, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ctrl01_live_check as LC  # noqa: E402
import test_ctrl01 as T  # noqa: E402   (reuses its controller factory and tick helper)


def write_log(rows, min_down=1.8, min_up=0.6):
    d = tempfile.mkdtemp()
    with open(os.path.join(d, "controller_ticks.jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    json.dump({"min_down_mbit": min_down, "min_up_mbit": min_up}, open(os.path.join(d, "config_used.json"), "w"))
    return d


def run(logdir, *args):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        code = LC.main([logdir, *args])
    return code, out.getvalue()


def row(t, name, rate, ach, action=None):
    return {"t": t, "dir": name, "delta_ms": 0.0, "achieved_mbit": ach, "rate_mbit": rate, "action": action}


class LiveCheckTests(unittest.TestCase):
    def test_real_controller_on_p1_replay_passes_idle(self):
        """The fixed controller on the real P1 idle+noise trace must pass every idle gate."""
        p1 = json.load(open(os.path.join(ROOT, "tests", "data", "p1_laptop_router.json")))["rows"]
        rows = []
        with mock.patch.object(T.CT, "tc", return_value=(True, "")):
            for name, col_a, col_d in (("down", 1, 3), ("up", 2, 4)):
                c = T.make(18, 6); d = c.dirs[name]; now = 1000.0
                for r in p1[:120]:
                    for k in range(5):
                        now += T.CT.TICK_S
                        ach = (r[col_a] or 0) * 1000 * (5 if k == 0 else 0)
                        d.delta_ms = r[col_d] or 0.0
                        d.ach_hist.append((now, ach))
                        while d.ach_hist and d.ach_hist[0][0] < now - T.CT.PEAK_WINDOW_S:
                            d.ach_hist.popleft()
                        act = c.autorate(d, now, ach, ach / d.rate_kbit)
                        rows.append(row(round(now, 3), name, round(d.rate_kbit / 1000, 2), round(ach / 1000, 2), act))
        code, out = run(write_log(rows), "--mode", "idle")
        self.assertEqual(code, 0, out)

    def test_collapse_to_minimum_fails(self):
        """The 26 Nov failure shape: idle line, limit stepped 17.1 -> 1.8 by 'line slower' cuts."""
        rows, rate, t = [], 17.1, 0.0
        for i in range(600):
            t += 0.2
            act = None
            if i in (50, 52, 54, 56):
                rate, act = max(1.8, rate * 0.4), "line slower: cut to 80% of real throughput"
            rows.append(row(t, "down", rate, 0.3, act))
            rows.append(row(t, "up", 5.7, 0.1))
        code, out = run(write_log(rows), "--mode", "idle")
        self.assertEqual(code, 1, out)
        for cid in ("I1", "I2", "I3", "C1", "C2"):
            self.assertRegex(out, rf"FAIL\s+{cid}\b")

    def test_busy_traffic_is_not_called_idle(self):
        rows = [row(i * 0.2, d, 10.0, 8.0) for i in range(300) for d in ("down", "up")]
        code, out = run(write_log(rows), "--mode", "idle")
        self.assertEqual(code, 2, out)
        self.assertIn("INCONCLUSIVE", out)

    def test_busy_mode_real_drop_with_two_half_cuts_passes(self):
        """A real busy drop 20 -> 8 handled in two halving steps is allowed in busy mode."""
        rows, t = [], 0.0
        for i, (rate, ach, act) in enumerate([(19.0, 18.5, None)] * 20 + [(9.5, 8.0, "line slower: cut by half")]
                                             + [(7.6, 7.5, "line slower: cut to 80% of real throughput")]
                                             + [(7.6, 7.5, None)] * 40):
            t += 0.2
            rows.append(row(t, "down", rate, ach, act))
            rows.append(row(t, "up", 4.0, 0.5))
        code, out = run(write_log(rows), "--mode", "busy")
        self.assertEqual(code, 0, out)

    def test_half_written_last_line_is_ignored(self):
        d = write_log([row(i * 0.2, x, 10.0, 0.1) for i in range(100) for x in ("down", "up")])
        with open(os.path.join(d, "controller_ticks.jsonl"), "a") as f:
            f.write('{"t": 20.2, "dir": "do')
        code, out = run(d, "--mode", "idle")
        self.assertEqual(code, 0, out)

    def test_window_after_a_collapse_is_judged_against_the_real_start(self):
        """5 Dec run A: crash at 1:10, the 10-minute window (--last-s 600) began after it. Measured from the already-low
        limit, I1/I2 passed. They must be judged against the limit the controller started with."""
        rows, t = [], 0.0
        for i in range(int(750 / 0.2)):
            t += 0.2
            down, up = (19.0, 8.55) if t < 70 else (4.0, 0.9) if t < 360 else (19.8, 7.1)
            rows.append(row(round(t, 1), "down", down, 0.2))
            rows.append(row(round(t, 1), "up", up, 0.1))
        code, out = run(write_log(rows, 2.0, 0.9), "--mode", "idle", "--last-s", "600")
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"FAIL\s+I1\b")
        self.assertRegex(out, r"FAIL\s+I2\b")

    def test_effective_minimum_is_used_for_i3(self):
        rows = [row(i * 0.2, d, r, 0.1) for i in range(300) for d, r in (("down", 19.0), ("up", 1.71))]
        d = write_log(rows, 2.0, 0.9)
        cfg = json.load(open(os.path.join(d, "config_used.json")))
        cfg.update(effective_min_down_mbit=3.8, effective_min_up_mbit=1.71)
        json.dump(cfg, open(os.path.join(d, "config_used.json"), "w"))
        code, out = run(d, "--mode", "idle")
        self.assertRegex(out, r"FAIL\s+I3\b.*1\.71")


if __name__ == "__main__":
    unittest.main()
