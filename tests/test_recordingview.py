"""Dataset recording page: the controller only reads the recorder's live file (ml/record_session.py LiveStatus)."""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "veriqos"))
import controller          # noqa: E402
import recordingview as RV  # noqa: E402


def write(state_dir, doc):
    with open(os.path.join(state_dir, RV.LIVE_FILE), "w") as fh:
        json.dump(doc, fh) if isinstance(doc, dict) else fh.write(doc)


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_no_recording(self):
        self.assertEqual(RV.read(self.dir, now=100.0), (200, {"t": 100.0, "state": "none"}))

    def test_fresh_file_is_live(self):
        write(self.dir, {"phase": "recording", "updated": 1000.0, "block_no": 3})
        code, body = RV.read(self.dir, now=1003.0)
        self.assertEqual((code, body["state"], body["block_no"], body["age_s"]), (200, "live", 3, 3.0))

    def test_silent_recorder_is_stale_not_recording(self):
        write(self.dir, {"phase": "recording", "updated": 1000.0})
        self.assertEqual(RV.read(self.dir, now=1000.0 + RV.STALE_S + 1)[1]["state"], "stale")

    def test_finished_recording_stays_ended_however_old(self):
        for phase in RV.ENDED:
            write(self.dir, {"phase": phase, "updated": 1000.0})
            self.assertEqual(RV.read(self.dir, now=99999.0)[1]["state"], "ended")

    def test_unreadable_file_is_an_error_not_a_crash(self):
        for bad in ("{not json", "[1, 2]"):
            write(self.dir, bad)
            code, body = RV.read(self.dir, now=1.0)
            self.assertEqual((code, body["state"]), (200, "error"))


class RouteTests(unittest.TestCase):
    """GET /dataset serves the page and GET /dataset-state the recorder's state; neither needs the controller lock."""
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()

        class Ctl:
            state_dir = cls.tmp.name
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), controller.make_handler(Ctl()))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as r:
            return r.status, r.headers.get("Content-Type"), r.read()

    def test_page_is_separate_from_the_front_page(self):
        code, ctype, page = self.get("/dataset")
        self.assertEqual(code, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b"/dataset-state", page)
        front = self.get("/")[2]
        self.assertNotIn(b"/dataset-state", front)
        self.assertIn(b'href="/dataset"', front)                # but the front page links to it

    def test_state_endpoint(self):
        write(self.tmp.name, {"phase": "gap", "updated": 0})
        code, _, body = self.get("/dataset-state")
        self.assertEqual((code, json.loads(body)["state"]), (200, "stale"))


if __name__ == "__main__":
    unittest.main()
