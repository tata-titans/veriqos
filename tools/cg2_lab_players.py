#!/usr/bin/env python3
"""Lab stand-in for the two players of the cloud game test (docs/CLOUD_GAME_2P_TEST.md), run in the lab's vq-home
namespace by tools/cg2_lab_check.sh. EMULATED: no real game. Each "player" (10.0.1.10, 10.0.1.20) does what the
/cloudgame page does: joins, and while the test runs, keeps a 4-stream download going and posts its readings (download
Mbit/s every second, Wi-Fi hop, whether the page is hidden). A UDP "game" flow (veriqos/probe.py call: 50 small
packets a second, echoed by the lab server) runs per player; its measured round trips become that player's
WebRTC-style dump (only the RTT series), so the report's rule runs on real lab numbers. Player 2 "hides" its page for
12 s and stops its download for 12 s, to show the live checks. Usage: cg2_lab_players.py OUT_DIR
"""
import csv, http.client, json, os, statistics, subprocess, sys, threading, time

API, PORT = "10.0.1.1", 8080
PLAYERS = {"p1": "10.0.1.10", "p2": "10.0.1.20"}
SRV = ("198.51.100.10", 8000)
STEPS = "0:50,10:10,20:50"
OUT = sys.argv[1]
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def req(src, method, path, body=None, raw=None, timeout=5):
    c = http.client.HTTPConnection(API, PORT, timeout=timeout, source_address=(src, 0))
    data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
    c.request(method, path, body=data, headers={"Content-Type": "application/json"})
    r = c.getresponse()
    js = json.loads(r.read() or b"{}")
    c.close()
    return r.status, js


class Player:
    def __init__(self, role, ip):
        self.role, self.ip, self.bytes, self.dl_on, self.stop = role, ip, 0, False, False
        self.rows, self.lock, self.hidden, self.pause_dl = [], threading.Lock(), False, False

    def stream(self):
        while not self.stop:
            if not self.dl_on or self.pause_dl:
                time.sleep(0.2)
                continue
            try:
                c = http.client.HTTPConnection(*SRV, timeout=5, source_address=(self.ip, 0))
                c.request("GET", "/x")
                r = c.getresponse()
                while self.dl_on and not self.pause_dl and not self.stop:
                    b = r.read(65536)
                    if not b:
                        break
                    self.bytes += len(b)
                c.close()
            except OSError:
                time.sleep(0.5)

    def report(self):
        last = 0
        while not self.stop:
            time.sleep(1)
            now = time.time()
            mbit = (self.bytes - last) * 8 / 1e6
            last = self.bytes
            t0 = time.time()
            try:
                req(self.ip, "GET", "/abtest/ping")
                hop = (time.time() - t0) * 1000
            except OSError:
                hop = None
            rows = [[now, "hop", "gateway", hop, int(hop is None), ""], [now, "hidden", "page", int(self.hidden), 0, ""]]
            if self.dl_on and not self.pause_dl:
                rows.append([now, "dl", "browser x4", mbit, 0, ""])
            if self.dl_on:
                try:
                    req(self.ip, "POST", "/abtest/probe", {"role": self.role, "rows": rows, "sent_t": time.time()})
                except OSError:
                    pass


def dump_from_call(path, t0, t1):
    """veriqos/probe.py call CSV -> a webrtc-internals-style dump with the game's RTT once a second."""
    per = {}
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            if r["t_recv"]:
                ts = float(r["t_send"])
                per.setdefault(int(ts), []).append(float(r["t_recv"]) - ts)
    secs = list(range(int(t0), int(t1)))
    rtt, prev = [], 0.05
    for s in secs:
        prev = statistics.median(per[s]) if s in per else prev
        rtt.append(round(prev, 4))
    n = len(secs)

    def stat(kind, vals):
        return {"startTime": secs[0] * 1000, "endTime": secs[-1] * 1000, "statsType": kind, "values": json.dumps(vals)}
    st = {"CP1-currentRoundTripTime": stat("candidate-pair", rtt),
          "CP1-bytesReceived": stat("candidate-pair", [i * 1000 for i in range(n)])}
    return json.dumps({"PeerConnections": {"1-1": {"stats": st}}}).encode()


def main():
    ps = {r: Player(r, ip) for r, ip in PLAYERS.items()}
    for p in ps.values():
        print(p.role, "join:", req(p.ip, "POST", "/abtest/join", {"role": p.role, "activities": ["download"]}))
        for _ in range(4):
            threading.Thread(target=p.stream, daemon=True).start()
        threading.Thread(target=p.report, daemon=True).start()
    body = {"preset": "cloudgame2", "rounds": 1, "phase_s": 30, "settle_s": 5, "warmup_s": 5, "line_steps": STEPS,
            "network": "labcg2", "record": False, "line": "EMULATED lab line 100/3 + wan_cap.sh stepping " + STEPS}
    code, rep = req(PLAYERS["p1"], "POST", "/abtest/start", body)
    print("start:", code, rep)
    if code != 200:
        return 1
    dur = 5 + 4 * 30 + 3
    calls = {r: subprocess.Popen([sys.executable, os.path.join(HERE, "veriqos", "probe.py"), "call", "--dst", SRV[0],
                                  "--src", ip, "--duration", str(dur), "--out", os.path.join(OUT, f"game-{r}.csv")],
                                 stderr=subprocess.DEVNULL) for r, ip in PLAYERS.items()}
    t_start, seen = time.time(), set()
    while True:
        code, st = req(PLAYERS["p1"], "GET", "/abtest-state")
        run = st.get("run") or {}
        for r, p in ps.items():
            _, mine = req(p.ip, "GET", "/abtest-state")
            p.dl_on = (mine.get("run") or {}).get("your_role") == r and run.get("state") in ("starting", "running")
        el = time.time() - t_start
        ps["p2"].hidden = 45 <= el < 57
        ps["p2"].pause_dl = 70 <= el < 82
        ph = run.get("phase") or {}
        key = (ph.get("phase"), bool(run.get("problems")))
        if key not in seen:
            seen.add(key)
            print(f"{el:5.0f} s phase {ph.get('phase')} line {run.get('line_mbit')} problems {run.get('problems')} "
                  f"players {[(k, v['dl_mbit']) for k, v in (run.get('players') or {}).items()]}")
        if run.get("state") in ("done", "stopped", "failed"):
            print("run ended:", run.get("state"), run.get("error"))
            break
        if el > 160:
            print("TIMEOUT: stopping")
            req(PLAYERS["p1"], "POST", "/abtest/stop", {})
        time.sleep(1)
    for p in ps.values():
        p.stop = True
    for c in calls.values():
        c.wait(timeout=10)
    t1 = time.time()
    for r, ip in PLAYERS.items():
        code, rep = req(ip, "POST", f"/abtest/upload?role={r}&tag=final", raw=dump_from_call(
            os.path.join(OUT, f"game-{r}.csv"), t_start, t1), timeout=20)
        print(r, "dump upload:", code, rep)
    time.sleep(1)
    _, st = req(PLAYERS["p1"], "GET", "/abtest-state")
    run = st.get("run") or {}
    print("checks at phase starts:", json.dumps(run.get("checks")))
    print("REPORT LINES:")
    for ln in (run.get("report") or {}).get("lines") or [(run.get("report") or {}).get("error")]:
        print("  ", ln)
    print("RUN", run.get("name"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
