"""Offline tests for the EXPERIMENTAL ML classifier and the rules/ML switch. Standard library only.
Run: python3 -m unittest discover -s tests"""
import json, os, sys, tempfile, time, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "veriqos"))
import config as CFG              # noqa: E402
import classifier as C            # noqa: E402
import flowwatch as FW            # noqa: E402
import ml_classifier as ML        # noqa: E402

PARITY = os.path.join(ROOT, "tests", "data", "ml_parity.json")          # ml/make_parity.py (synthetic windows)
PARITY_MODEL = os.path.join(ROOT, "tests", "data", "parity_model.json.gz")
KEY = ("udp", "10.0.1.10", 50000, "198.51.100.10", 9100)


def call_rows(t0, n=100, size=1100):
    """2 s of a two-way UDP flow, 25 packets/s each way: enough for both classifiers."""
    rows = []
    for i in range(n):
        up = i % 2 == 0
        rows.append({"t": t0 + i * (2.0 / n), "dir": "up" if up else "down", "proto": "udp",
                     "src": "10.0.1.10" if up else "198.51.100.10", "sport": 50000 if up else 9100,
                     "dst": "198.51.100.10" if up else "10.0.1.10", "dport": 9100 if up else 50000,
                     "length": size})
    return rows


class ParityTests(unittest.TestCase):
    """Pure-Python features + tree walker must reproduce ml/features.py (numpy) + scikit-learn's predict_proba.
    The fixture forest (tests/data/parity_model.json.gz) is exported exactly like the shipped models."""
    @classmethod
    def setUpClass(cls):
        cls.model, err = ML.load(PARITY_MODEL)
        assert cls.model, err
        with open(PARITY) as f:
            cls.p = json.load(f)

    def test_parity_file_matches_fixture_model(self):
        self.assertEqual(self.p["model"], os.path.basename(PARITY_MODEL))
        self.assertGreaterEqual(len(self.p["windows"]), 40)
        shipped, err = ML.load()
        self.assertIsNotNone(shipped, err)
        self.assertEqual(self.model.features, shipped.features)       # every feature the shipped model uses is checked

    def test_features_match_numpy(self):
        for w in self.p["windows"]:
            f = ML.window_features(w["ts"], w["size"], w["dirn"], w["proto_udp"])
            for c, v in w["features"].items():
                self.assertAlmostEqual(f[c], v, delta=1e-9 * max(1.0, abs(v)), msg=f"{w['src']} {c}")

    def test_probabilities_match_sklearn(self):
        for w in self.p["windows"]:
            p = self.model.proba(ML.window_features(w["ts"], w["size"], w["dirn"], w["proto_udp"]))
            for c in p:
                self.assertAlmostEqual(p[c], w["proba"][c], delta=1e-5, msg=f"{w['src']} {c}")
            self.assertEqual(max(p, key=p.get), max(w["proba"], key=w["proba"].get), w["src"])


class ShippedModelTests(unittest.TestCase):
    def test_default_is_own_gw2_with_its_gate(self):
        self.assertEqual(os.path.basename(ML.DEFAULT_MODEL), "own_gw2.json.gz")
        m, err = ML.load()
        self.assertIsNotNone(m, err)
        self.assertEqual(len(m.trees), 100)
        self.assertAlmostEqual(ML.rt_min_conf(m, 0.6), 0.90)


class ClassifyTests(unittest.TestCase):
    def setUp(self):
        self.model, _ = ML.load()

    def test_labels_are_controller_labels(self):
        pk = ML.flow_packets(call_rows(100.0), CFG.lan_networks(CFG.load()), C.is_home)[KEY]
        label, conf, reasons, d = ML.classify(self.model, pk, "udp", 100.0)
        self.assertIn(label, set(ML.CTRL_CLASSES) | {"unknown"})
        self.assertTrue(0.0 <= conf <= 1.0)
        self.assertEqual(d["windows"], 2)                              # two 1-second halves
        self.assertAlmostEqual(sum(d["probs"].values()), 1.0, places=2)

    def test_streaming_counts_as_bulk(self):
        fake = mock.Mock(trees=[0] * 3, proba=lambda f: {"call": 0.1, "streaming": 0.5, "bulk": 0.3, "interactive": 0.1})
        pk = [(100.0 + i * 0.05, "down", 1400) for i in range(20)]
        label, conf, reasons, _ = ML.classify(fake, pk, "tcp", 100.0)
        self.assertEqual(label, "bulk")
        self.assertAlmostEqual(conf, 0.8)
        self.assertTrue(any("streaming" in r for r in reasons))

    def test_low_confidence_is_unknown(self):
        fake = mock.Mock(trees=[0], proba=lambda f: {"call": 0.4, "streaming": 0.1, "bulk": 0.1, "interactive": 0.4})
        pk = [(100.0 + i * 0.05, "up", 200) for i in range(20)]
        self.assertEqual(ML.classify(fake, pk, "udp", 100.0)[0], "unknown")

    def test_too_few_packets_gives_no_answer(self):
        pk = [(100.0 + i * 0.3, "up", 200) for i in range(6)]            # at most 4 in any 1-second half
        self.assertIsNone(ML.classify(self.model, pk, "udp", 100.0))

    def test_missing_or_broken_model_never_raises(self):
        m, err = ML.load(os.path.join(ROOT, "no-such-model.json.gz"))
        self.assertIsNone(m); self.assertIn("not loaded", err)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            f.write('{"format": "something-else"}')
        m, err = ML.load(f.name)
        self.assertIsNone(m); self.assertIn("not a VeriQoS forest", err)
        os.unlink(f.name)


class SwitchTests(unittest.TestCase):
    def watch(self, d, **kw):
        return FW.FlowWatch("lo", CFG.lan_networks(CFG.load()), d, **kw)

    def step(self, fw, t0):
        rows = call_rows(t0)
        wins = C.flow_windows_rows(rows, t0=t0, lan=fw.lan)
        fw.update(wins, t0 + 2.0, pkts=ML.flow_packets(rows, fw.lan, C.is_home), t0=t0)

    def test_rules_is_the_default_and_both_run(self):
        with tempfile.TemporaryDirectory() as d:
            fw = self.watch(d)
            self.assertEqual(fw.mode, "rules")
            self.step(fw, 100.0)
            s = fw.snapshot()[0]
            self.assertEqual(s["decided_by"], "rules")
            self.assertIsNotNone(s["rules"]); self.assertIsNotNone(s["ml"])
            self.assertEqual(s["detected"], s["rules"]["label"])
            st = fw.classifier_status()
            self.assertEqual(st["agreement"]["windows_compared"], 1)
            self.assertTrue(st["ml_available"])

    def test_ml_decides_when_switched_on_and_switch_is_saved(self):
        with tempfile.TemporaryDirectory() as d:
            fw = self.watch(d)
            self.assertEqual(fw.set_mode("ml"), (True, ""))
            self.step(fw, 100.0)
            s = fw.snapshot()[0]
            self.assertEqual(s["decided_by"], "ml")
            self.assertEqual(s["detected"], s["ml"]["label"])
            self.assertEqual(self.watch(d).mode, "ml")                  # survives a controller restart
            self.assertFalse(fw.set_mode("deep-learning")[0])

    def test_model_file_confidence_gate(self):
        """A model file's meta "rt_min_conf" makes ITS call/game votes need more confidence; rules are unchanged."""
        self.assertEqual(ML.rt_min_conf(None, 0.6), 0.6)
        m = mock.Mock(meta={})
        self.assertEqual(ML.rt_min_conf(m, 0.6), 0.6)                  # old files: unchanged behaviour
        for bad in (0.3, 1.0, "x", None):                              # looser, impossible or broken: ignored
            m.meta = {"rt_min_conf": bad}
            self.assertEqual(ML.rt_min_conf(m, 0.6), 0.6)
        m.meta = {"rt_min_conf": 0.9}
        self.assertEqual(ML.rt_min_conf(m, 0.6), 0.9)
        with tempfile.TemporaryDirectory() as d:
            fw = self.watch(d)
            fw.set_mode("ml")
            fw.ml_rt_conf = 0.9
            ans = ("video_call", 0.8, ["test"], {"probs": {}, "windows": 2})
            with mock.patch.object(FW.ML, "classify", return_value=ans):
                for k in range(4):
                    self.step(fw, 100.0 + 2 * k)
            self.assertEqual(fw.protect_candidates(FW.RT_MIN_CONF, 9), [])       # 0.8 < gate 0.9
            self.assertIn("below 0.90", fw.skip_reasons()[0]["reason"])
            fw.ml_rt_conf = FW.RT_MIN_CONF
            with mock.patch.object(FW.ML, "classify", return_value=ans):
                for k in range(2):
                    self.step(fw, 120.0 + 2 * k)
            self.assertEqual(len(fw.protect_candidates(FW.RT_MIN_CONF, 9)), 1)   # without the gate: protected

    def test_ml_without_answer_falls_back_to_rules(self):
        with tempfile.TemporaryDirectory() as d:
            fw = self.watch(d)
            fw.set_mode("ml")
            with mock.patch.object(FW.ML, "classify", return_value=None):
                self.step(fw, 100.0)
            s = fw.snapshot()[0]
            self.assertEqual(s["decided_by"], "rules")
            self.assertIn("rules used", s["why"][0])

    def test_model_error_falls_back_and_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            fw = self.watch(d)
            fw.set_mode("ml")
            with mock.patch.object(FW.ML, "classify", side_effect=ZeroDivisionError("boom")):
                self.step(fw, 100.0)
            self.assertEqual(fw.snapshot()[0]["decided_by"], "rules")
            self.assertIn("boom", fw.classifier_status()["ml_error"])

    def test_switch_restarts_each_flows_decision(self):
        with tempfile.TemporaryDirectory() as d:
            fw = self.watch(d)
            with mock.patch.object(FW.C, "rules_classify", return_value=("video_call", 0.9, [])):
                self.step(fw, 100.0); self.step(fw, 102.0)
            self.assertEqual(len(fw.protect_candidates(0.6, 4)), 1)      # sticky under rules
            fw.set_mode("ml")
            self.assertEqual(fw.protect_candidates(0.6, 4), [])          # ML has to earn it itself
            self.assertEqual(fw.classifier_status()["agreement"]["windows_compared"], 0)

    def test_ml_requested_but_model_missing_stays_on_rules(self):
        with tempfile.TemporaryDirectory() as d:
            fw = self.watch(d, classifier="ml", ml_model=os.path.join(d, "missing.json.gz"))
            self.assertEqual(fw.mode, "rules")
            ok, err = fw.set_mode("ml")
            self.assertFalse(ok); self.assertIn("not loaded", err)
            self.step(fw, 100.0)
            self.assertIsNone(fw.snapshot()[0]["ml"])

    def test_config_classifier_value_checked(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"detect": {"classifier": "magic"}}, f)
        with self.assertRaises(ValueError):
            CFG.load(f.name)
        os.unlink(f.name)
        self.assertEqual(CFG.load()["detect"]["classifier"], "rules")


if __name__ == "__main__":
    unittest.main()
