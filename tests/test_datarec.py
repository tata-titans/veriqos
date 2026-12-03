"""Dataset recording from the dashboard (veriqos/datarec.py): sessions started and stopped by clicking a use case."""
import csv
import gzip
import ipaddress
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "veriqos"))
import controller    # noqa: E402
import datarec as DR  # noqa: E402

LAN = [ipaddress.ip_network("10.42.0.0/24")]
A, B = "10.42.0.23", "10.42.0.30"


class Clock:
    def __init__(self, t=1_795_850_000.0):
        self.t = t

    def __call__(self):
        return self.t


def pkt(t, home, remote="142.250.1.1", up=True, length=1200, proto="udp"):
    if up:
        return {"t": t, "dir": "up", "proto": proto, "src": home, "sport": 50000, "dst": remote, "dport": 443, "length": length}
    return {"t": t, "dir": "down", "proto": proto, "src": remote, "sport": 443, "dst": home, "dport": 50000, "length": length}


class DatasetRecorderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.join(self.tmp.name, "veriqos-data")
        self.clock = Clock()
        self.r = DR.DatasetRecorder(self.dir, LAN, clock=self.clock)

    def tearDown(self):
        self.r.shutdown()                                  # close any session a test left running
        self.tmp.cleanup()

    def start(self, **kw):
        body = {"use_case": "video_call", "device": A, "alias": "Laptop A", "app": "Meet"}
        body.update(kw)
        return self.r.start(body)

    def finish(self, sid, **kw):
        self.assertEqual(self.r.stop(dict({"id": sid}, **kw))[0], 200)
        self.clock.t += DR.SETTLE_S + 0.1
        self.r.tick()

    def test_start_validates_input(self):
        for body, err in (({"use_case": "nope", "device": A}, "use_case"),
                          ({"use_case": "game", "device": "laptop"}, "device"),
                          ({"use_case": "game", "device": "8.8.8.8"}, "not on the home network"),
                          ({"use_case": "game", "device": A, "minutes": 0}, "minutes"),
                          ({"use_case": "game", "device": A, "minutes": 99}, "minutes"),
                          ({"use_case": "game", "device": A, "minutes": "x"}, "minutes"),
                          ("not a dict", "use_case")):
            code, out = self.r.start(body)
            self.assertEqual(code, 400, body)
            self.assertIn(err, out["error"])
        self.assertFalse(os.path.exists(self.dir))                    # nothing written for a bad request

    def test_unavailable_without_detector(self):
        r = DR.DatasetRecorder(self.dir, LAN, error="needs the live detector")
        self.assertEqual(r.state()["error"], "needs the live detector")
        self.assertEqual(r.start({"use_case": "game", "device": A})[0], 409)
        self.assertFalse(r.state()["available"])

    def test_one_activity_per_device_and_quiet_gap(self):
        code, s = self.start()
        self.assertEqual(code, 200)
        self.assertEqual(self.start(use_case="game")[0], 409)          # same device busy
        self.assertEqual(self.start(device=B, alias="phone b")[0], 200)  # another device is fine
        self.r.stop({"id": s["session"]["id"]})
        code, out = self.start(use_case="game")
        self.assertEqual(code, 409)                                    # quiet gap after stopping
        self.assertIn("quiet", out["error"])
        self.clock.t += DR.QUIET_GAP_S + 1
        self.assertEqual(self.start(use_case="game")[0], 200)

    def test_condition_is_busy_when_another_device_records(self):
        self.assertEqual(self.start()[1]["session"]["condition"], "quiet")
        self.assertEqual(self.start(device=B, use_case="download")[1]["session"]["condition"], "busy")

    def test_session_saves_prepare_own_compatible_files(self):
        t0 = self.clock.t
        sid = self.start(minutes=1)[1]["session"]["id"]
        self.r.feed([pkt(t0 - 1, A), pkt(t0 + 1, A), pkt(t0 + 2, A, up=False, length=90), pkt(t0 + 3, B),
                     pkt(t0 + 4, "10.42.0.99"), {"t": t0 + 5, "dir": "up", "proto": "udp", "src": "1.1.1.1", "sport": 1,
                                                 "dst": "2.2.2.2", "dport": 2, "length": 60}])
        self.clock.t = t0 + 30
        self.finish(sid, note="meet with Ravi")
        folder = os.path.join(self.dir, sid)
        self.assertTrue(os.path.basename(folder).endswith("_video_call_laptop-a_" + os.path.basename(folder)[-6:]))
        with gzip.open(os.path.join(folder, "headers.csv.gz"), "rt") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(list(rows[0]), DR.HEADER_COLS)
        self.assertEqual([(r["home"], r["dir"], r["length"]) for r in rows], [(A, "up", "1200"), (A, "down", "90")])
        self.assertTrue(rows[0]["remote"].startswith("r") and "142.250" not in rows[0]["remote"])   # keyed hash
        self.assertEqual(rows[0]["remote"], rows[1]["remote"])                                    # same server, same hash
        act = list(csv.DictReader(open(os.path.join(folder, "activities.csv"))))
        self.assertEqual(len(act), 1)
        a = act[0]
        self.assertEqual((a["device"], a["label"], a["app"], a["device_alias"], a["notes"]), (A, "call", "meet", "laptop-a", "meet with Ravi"))
        self.assertEqual((float(a["start_epoch"]), float(a["end_epoch"])), (t0, t0 + 30))
        info = json.load(open(os.path.join(folder, "session.json")))
        self.assertEqual((info["packets_written"], info["lockbox"], info["recording"]), (2, False, sid))
        idx = list(csv.DictReader(open(os.path.join(self.dir, "by_use_case", "video_call.csv"))))
        self.assertEqual([(r["recording"], r["result"], r["packets"], r["label"]) for r in idx], [(sid, "ok", "2", "call")])
        self.assertEqual((idx[0]["device_alias"], idx[0]["device_name"]), ("laptop-a", "Laptop A"))   # file-safe + as shown
        self.assertEqual(DR.DatasetRecorder(self.dir, LAN).state()["recent"][0]["name"], "Laptop A")

    def test_rows_after_stop_are_not_kept_but_late_batch_before_stop_is(self):
        t0 = self.clock.t
        sid = self.start()[1]["session"]["id"]
        self.clock.t = t0 + 60
        self.r.stop({"id": sid})
        self.r.feed([pkt(t0 + 59.5, A), pkt(t0 + 61, A)])               # the detector's last 2 s batch arrives late
        self.clock.t += DR.SETTLE_S + 0.1
        self.r.tick()
        self.assertEqual(self.r.state()["recent"][0]["packets"], 1)

    def test_time_up_stops_by_itself(self):
        t0 = self.clock.t
        self.start(minutes=0.5)
        self.clock.t = t0 + 31
        self.r.tick()
        st = self.r.state()
        self.assertEqual(st["active"][0]["state"], "closing")
        self.assertEqual(st["active"][0]["end"], t0 + 30)
        self.clock.t += DR.SETTLE_S
        self.r.tick()
        st = self.r.state()
        self.assertEqual((st["active"], st["recent"][0]["end"]), ([], t0 + 30))

    def test_stop_bad_and_mark_rewrite_labels(self):
        sid = self.start()[1]["session"]["id"]
        self.finish(sid, result="bad", note="bad - call dropped")
        folder = os.path.join(self.dir, sid)
        self.assertEqual(next(csv.DictReader(open(os.path.join(folder, "activities.csv"))))["label"], "skip")
        self.assertEqual(self.r.state()["totals"]["all"]["call"], 0)             # bad sessions don't count
        self.assertEqual(self.r.mark({"id": sid, "result": "ok", "note": "was fine"})[0], 200)
        a = next(csv.DictReader(open(os.path.join(folder, "activities.csv"))))
        self.assertEqual((a["label"], a["notes"]), ("call", "was fine"))
        idx = next(csv.DictReader(open(os.path.join(self.dir, "by_use_case", "video_call.csv"))))
        self.assertEqual((idx["result"], idx["notes"]), ("ok", "was fine"))
        self.assertEqual(self.r.state()["totals"]["all"]["call"], 1)
        self.assertEqual(self.r.mark({"id": sid, "result": "maybe"})[0], 400)
        self.assertEqual(self.r.mark({"id": "nope", "result": "bad"})[0], 404)

    def test_blank_app_is_unspecified_never_a_guess(self):
        out = self.start(use_case="music", app="")[1]["session"]
        self.assertEqual(out["app"], "unspecified")                          # not "spotify"

    def test_app_can_be_corrected_live_and_after_saving(self):
        sid = self.start(use_case="music", app="")[1]["session"]["id"]
        self.assertEqual(self.r.mark({"id": sid, "app": "Apple Music"})[0], 200)   # while recording
        self.finish(sid)
        folder = os.path.join(self.dir, sid)
        a = next(csv.DictReader(open(os.path.join(folder, "activities.csv"))))
        self.assertEqual((a["app"], a["label"], a["activity"]), ("apple-music", "streaming", "Music (apple-music)"))
        self.assertEqual(self.r.mark({"id": sid, "app": "itunes radio"})[0], 200)  # after saving
        a = next(csv.DictReader(open(os.path.join(folder, "activities.csv"))))
        idx = next(csv.DictReader(open(os.path.join(self.dir, "by_use_case", "music.csv"))))
        self.assertEqual((a["app"], idx["app"], idx["result"]), ("itunes-radio", "itunes-radio", "ok"))
        self.assertEqual(self.r.mark({"id": sid, "app": "!!"})[0], 400)
        self.assertEqual(self.r.mark({"id": sid})[0], 400)

    def test_delete_moves_the_folder_and_drops_the_index_row(self):
        keep = self.start(device=B)[1]["session"]["id"]
        self.finish(keep)
        sid = self.start()[1]["session"]["id"]
        self.assertEqual(self.r.delete({"id": sid})[0], 409)                     # still recording
        self.finish(sid)
        self.assertEqual(self.r.state()["totals"]["all"]["call"], 2)
        code, out = self.r.delete({"id": sid})
        self.assertEqual(code, 200)
        self.assertFalse(os.path.exists(os.path.join(self.dir, sid)))
        self.assertTrue(os.path.isfile(os.path.join(self.dir, "deleted", sid, "headers.csv.gz")))
        idx = list(csv.DictReader(open(os.path.join(self.dir, "by_use_case", "video_call.csv"))))
        self.assertEqual([r["recording"] for r in idx], [keep])
        st = self.r.state()
        self.assertEqual(([s["id"] for s in st["recent"]], st["totals"]["all"]["call"]), ([keep], 1))
        self.assertEqual([s["id"] for s in DR.DatasetRecorder(self.dir, LAN, clock=self.clock).state()["recent"]], [keep])
        self.assertEqual(self.r.delete({"id": sid})[0], 404)
        self.assertEqual(self.r.delete({"id": "../../etc"})[0], 404)

    def test_each_use_case_gets_its_own_csv_and_totals(self):
        for uc, dev in (("video_call", A), ("game", B)):
            sid = self.start(use_case=uc, device=dev, lockbox=(uc == "game"))[1]["session"]["id"]
            self.finish(sid)
        self.assertEqual(sorted(os.listdir(os.path.join(self.dir, "by_use_case"))), ["game.csv", "video_call.csv"])
        t = self.r.state()["totals"]
        self.assertEqual((t["all"]["call"], t["all"]["interactive"], t["lockbox"]["interactive"], t["lockbox"]["call"]), (1, 1, 1, 0))

    def test_saved_sessions_survive_a_controller_restart(self):
        sid = self.start(use_case="streaming", app="netflix")[1]["session"]["id"]
        self.finish(sid)
        r2 = DR.DatasetRecorder(self.dir, LAN, clock=self.clock)
        rec = r2.state()["recent"]
        self.assertEqual([(s["id"], s["app"], s["label"], s["result"]) for s in rec], [(sid, "netflix", "streaming", "ok")])
        self.assertEqual(r2.mark({"id": sid, "result": "bad", "note": "vpn on"})[0], 200)   # still editable

    def test_shutdown_saves_running_sessions(self):
        sid = self.start()[1]["session"]["id"]
        self.clock.t += 20
        self.r.shutdown()
        a = next(csv.DictReader(open(os.path.join(self.dir, sid, "activities.csv"))))
        self.assertIn("controller stopped", a["notes"])
        self.assertEqual(self.r.state()["active"], [])

    def test_unknown_session_stop(self):
        self.assertEqual(self.r.stop({"id": "x"})[0], 404)
        self.assertEqual(self.r.stop("junk")[0], 404)

    def test_notes_and_names_are_bounded_and_safe(self):
        code, out = self.start(alias="../../etc/passwd", app="<script>x</script>" * 5, minutes=1)
        self.assertEqual(code, 200)
        s = out["session"]
        self.assertEqual(os.path.dirname(os.path.join(self.dir, s["id"])), self.dir)   # stays inside the data folder
        self.assertNotIn("/", s["id"])
        self.assertTrue(set(s["app"]) <= set("abcdefghijklmnopqrstuvwxyz0123456789-") and len(s["app"]) <= 32)
        self.r.stop({"id": s["id"], "note": "n" * 1000})
        self.assertEqual(len(self.r.state()["active"][0]["note"]), 200)

    def test_resolve_dir_uses_the_config_owner(self):
        cfg = os.path.join(self.tmp.name, "c.json")
        open(cfg, "w").write("{}")
        folder, uid, gid = DR.resolve_dir(None, cfg)
        self.assertEqual((uid, gid), (os.getuid(), os.getgid()))
        self.assertTrue(folder.endswith("/veriqos-data"))
        self.assertEqual(DR.resolve_dir("/srv/data", cfg)[0], "/srv/data")


class RouteTests(unittest.TestCase):
    """POST /dataset/start|stop|mark and GET /dataset-state work without the controller lock."""
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()

        class Ctl:
            state_dir = cls.tmp.name
            datarec = DR.DatasetRecorder(os.path.join(cls.tmp.name, "data"), LAN)
            lan = [ipaddress.ip_network("127.0.0.0/8")]       # so the test client counts as a home device
        cls.ctl = Ctl
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), controller.make_handler(Ctl()))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.ctl.datarec.shutdown()
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def call(self, path, body=None):
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_start_state_stop(self):
        code, out = self.call("/dataset/start", {"use_case": "game", "device": A, "alias": "pc"})
        self.assertEqual(code, 200)
        code, st = self.call("/dataset-state")
        self.assertEqual(code, 200)
        self.assertEqual(st["state"], "none")                                   # no terminal recorder
        self.assertEqual([s["use_case"] for s in st["dashboard"]["active"]], ["game"])
        self.assertIn("video_call", st["dashboard"]["use_cases"])
        self.assertEqual(self.call("/dataset/stop", {"id": out["session"]["id"]})[0], 200)
        self.assertEqual(self.call("/dataset/start", {"use_case": "bad"})[0], 400)
        self.assertEqual(self.call("/dataset/mark", {"id": "x", "result": "ok"})[0], 404)
        self.assertEqual(self.call("/dataset/delete", {"id": "x"})[0], 404)

    def test_page_learns_which_device_it_is_open_on(self):
        code, st = self.call("/dataset-state")
        self.assertEqual(st["you"], "127.0.0.1")              # the page selects this device by default

    def test_two_devices_record_at_the_same_time(self):
        a = self.call("/dataset/start", {"use_case": "video_call", "device": "10.42.0.31", "skip_gap": True})
        b = self.call("/dataset/start", {"use_case": "download", "device": "10.42.0.32", "skip_gap": True})
        self.assertEqual((a[0], b[0]), (200, 200))
        self.assertEqual(b[1]["session"]["condition"], "busy")
        st = self.call("/dataset-state")[1]
        self.assertEqual(sorted(s["device"] for s in st["dashboard"]["active"] if s["state"] == "recording"),
                         ["10.42.0.31", "10.42.0.32"])
        for s in (a, b):
            self.assertEqual(self.call("/dataset/stop", {"id": s[1]["session"]["id"]})[0], 200)


if __name__ == "__main__":
    unittest.main()
