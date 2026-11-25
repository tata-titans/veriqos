#!/usr/bin/env python3
"""VeriQoS Lab - runs a test story automatically and saves all the evidence.

  sudo python3 run_experiment.py drop       main test (about 25 min with 4 modes x 4 repeats)
  sudo python3 run_experiment.py drop --quick           1 repeat each (about 6 min)
  sudo python3 run_experiment.py household  busy evening: call + game + 3 TVs + big download + speed drop
  sudo python3 run_experiment.py rollback   self-checker demo (bad setting gets undone)
  sudo python3 run_experiment.py intent     "prioritise my call" test
  sudo python3 run_experiment.py guard      a wrong priority gets switched off automatically
  sudo python3 run_experiment.py greedy_up  a misbehaving prioritised device (upload): bulk keeps its minimum share
  sudo python3 run_experiment.py greedy     same, download direction (shows the limit of shaping at home)
  sudo python3 run_experiment.py classify   classifier accuracy on labelled, randomised traffic
  sudo python3 run_experiment.py idle       idle-line delay check (add --keepawake to compare)
Every scenario runs 10 times by default (--repeats N to change).

Every run starts from a clean, freshly built lab (reset), sets the fake
internet line, starts the traffic, makes the change at a fixed second,
collects the data, and tears everything down. A report is written at the end.
"""
import argparse, json, os, platform, random, signal, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
LAB = os.path.join(HERE, "lab.sh")
PROBE = os.path.join(HERE, "veriqos", "probe.py")
CTRL = os.path.join(HERE, "veriqos", "controller.py")
CLASSIFIER = os.path.join(HERE, "veriqos", "classifier.py")
CTRL_V5 = os.path.join(HERE, "tools", "v5_controller.py")   # previous controller, only for the 'spike' comparison
# Ground truth for the classifier test: server port -> what the traffic really is.
# (Ports are only used to grade the classifier; the classifier itself never looks at them.)
TRUTH = {9000: "interactive", 9001: "interactive", 9100: "video_call",
         5201: "bulk", 5202: "bulk", 5203: "bulk"}
SRV4, CALL4, DL4 = "198.51.100.10", "10.0.1.10", "10.0.1.20"
GAME4 = "10.0.1.30"                                   # games console (household test)
TV4 = ["10.0.1.41", "10.0.1.42", "10.0.1.43"]         # three TVs (household test)
TV_KBIT, TV_CHUNK_S = 3000, 4.0   # our test choice: HD-like 3 Mbit/s video, 4-second chunks
GAME_HZ, GAME_SIZE = 60, 100      # game-like: 60 small packets a second, each way

# Each story: plan speed, timeline of events (second -> what happens), length.
SCENARIOS = {
    "drop": {
        "about": "Call running; big download starts at 10 s; internet drops 100->20 Mbit/s at 30 s; back to 100 at 60 s",
        "plan": (100, 20), "duration": 80,
        "modes": ["fifo", "cake_static", "cake_low", "veriqos"],
        "events": [(10, "download"), (30, "wan 20 20"), (60, "wan 100 20")],
    },
    "household": {
        "about": ("Busy evening at home: work call + online game from 0 s; 3 TVs stream 3 Mbit/s video from 5 s; "
                  "a PC starts a big download (8 streams) at 10 s; internet drops 100->20 Mbit/s at 30 s; "
                  "back to 100 at 60 s. Every device has its own address"),
        "plan": (100, 20), "duration": 80,
        "modes": ["fifo", "cake_static", "cake_low", "veriqos"],
        "events": [(0, "game"), (5, "tvs"), (10, "download"), (30, "wan 20 20"), (60, "wan 100 20")],
        "household": True,
    },
    "rollback": {
        "about": "VeriQoS running; at 25 s someone pushes a bad setting (limit 120 Mbit/s on a 100 Mbit/s line, auto-adjust off)",
        "plan": (100, 20), "duration": 50,
        "modes": ["veriqos"],
        "events": [(5, "download"), (25, "bad-change")],
    },
    "intent": {
        "about": ("20 Mbit/s line; laptop on a 2.5 Mbit/s video call while the SAME laptop syncs files "
                  "(4 streams) and a second PC downloads (8 streams); with vs without 'prioritise my call'"),
        "plan": (20, 20), "duration": 60,
        "modes": ["veriqos", "veriqos_intent"],
        "events": [(10, "download"), (10, "sync")],
        "video": True,
    },
    "idle": {
        "about": "No traffic at all: the call's delay on an idle line, per router setting (checks the VM's timer accuracy)",
        "plan": (100, 20), "duration": 12,
        "modes": ["fifo", "cake_static", "cake_low", "veriqos"],
        "events": [],
    },
    "greedy": {
        "about": ("20 Mbit/s line; the prioritised laptop misbehaves and sends a 16 Mbit/s UDP stream, while a PC "
                  "downloads (8 streams). Does the bulk download keep a guaranteed share?"),
        "plan": (20, 20), "duration": 45,
        "modes": ["veriqos", "veriqos_intent"],
        "events": [(10, "download")],
        "video": True, "video_kbit": 16000, "video_fps": 200,
    },
    "greedy_up": {
        "about": ("20 Mbit/s upload; the prioritised laptop misbehaves and uploads a 16 Mbit/s UDP stream while a PC "
                  "uploads files (8 streams). Here VeriQoS sits in front of the bottleneck: does the PC keep its minimum?"),
        "plan": (100, 20), "duration": 45,
        "modes": ["veriqos", "veriqos_intent"],
        "events": [(10, "upload_bulk"), (10, "upload_greedy")],
    },
    "classify": {
        "about": ("Classifier test: a labelled mix of voice, game-like, video-call, TCP bulk, rate-capped TCP bulk and "
                  "UDP bulk flows, with settings randomised per run, on a 50 Mbit/s line under VeriQoS"),
        "plan": (50, 20), "duration": 40,
        "modes": ["veriqos"],
        "events": [(2, "capture"), (3, "game"), (3, "bulk_mix")],
        "video": True, "randomise": True,
    },
    "spike": {
        "about": ("False-alarm test: call + PC download (8 streams) on a 100 Mbit/s line. At 15, 25 and 35 s the ISP "
                  "line's delay jumps by 35 ms for 0.3 s (a short hiccup); its SPEED never changes. A good controller "
                  "may cut for safety but must give the speed back at once"),
        "plan": (100, 20), "duration": 45,
        "modes": ["veriqos_v5", "veriqos"],
        "events": [(5, "download"), (15, "spike"), (25, "spike"), (35, "spike")],
    },
    "guard": {
        "about": ("Same traffic as the intent test, but the priority is deliberately put in the WRONG CAKE lane "
                  "(the low-priority Bulk lane). The intent guard must notice the loss and switch it off"),
        "plan": (20, 20), "duration": 45,
        "modes": ["veriqos_intent_bad"],
        "events": [(10, "download"), (10, "sync")],
        "video": True,
    },
}


KEEP_AWAKE = False


def lab(*args, env=None):
    subprocess.run(["bash", LAB, *args], check=True, env=env, stdout=subprocess.DEVNULL)


def bg(ns, args, out=None, env=None):
    f = open(out, "w") if out else subprocess.DEVNULL
    return subprocess.Popen(["ip", "netns", "exec", ns, *args], stdout=f, stderr=subprocess.STDOUT, env=env)


def api(method, path, body=None):
    cmd = ["ip", "netns", "exec", "vq-rtr", "curl", "-s", "-X", method, f"http://127.0.0.1:8080{path}",
           "-H", "Content-Type: application/json"]
    if body is not None:
        cmd += ["-d", json.dumps(body)]
    return subprocess.run(cmd, capture_output=True, text=True).stdout


def stop(p, sig=signal.SIGTERM):
    if p and p.poll() is None:
        p.send_signal(sig)
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()


def one_run(sc_name, sc, mode, rundir):
    os.makedirs(rundir, exist_ok=True)
    env = dict(os.environ, PLAN_DOWN_MBIT=str(sc["plan"][0]), PLAN_UP_MBIT=str(sc["plan"][1]))
    lab("down", env=env); lab("up", env=env)
    lab("selftest", env=env)
    if sc.get("household"):        # one address per device, so CAKE can share the line per device
        for ip in [GAME4] + TV4:
            subprocess.run(["ip", "-n", "vq-home", "addr", "add", f"{ip}/24", "dev", "eth0"], check=True)
    lab("mode", "veriqos" if mode.startswith("veriqos") else mode, env=env)
    procs = [bg("vq-srv", ["python3", PROBE, "echo"]),
             bg("vq-srv", ["python3", PROBE, "vserver"]),
             bg("vq-srv", ["iperf3", "-s", "-B", SRV4]),
             bg("vq-srv", ["iperf3", "-s", "-B", SRV4, "-p", "5202"]),
             bg("vq-srv", ["iperf3", "-s", "-B", SRV4, "-p", "5203"]),
             bg("vq-srv", ["python3", PROBE, "echo", "--port", "9001"]),
             bg("vq-srv", ["python3", PROBE, "chunks"])]
    # Optional (--keepawake): keep the VM's CPUs busy at lowest priority. An idle VM wakes its
    # timers late (adds 15-70 ms to the emulated line when idle), but in our tests the busy
    # loops also delayed packets under load, so this is OFF by default.
    awake = []
    if KEEP_AWAKE:
        for _ in range(os.cpu_count() or 1):
            awake.append(subprocess.Popen(["chrt", "-i", "0", "python3", "-c", "while True: pass"],
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    ctrl = None
    if mode.startswith("veriqos"):
        cenv = dict(env, VQ_LANE="1:1") if mode == "veriqos_intent_bad" else env
        ctrl_path = CTRL_V5 if mode == "veriqos_v5" else CTRL
        ctrl = bg("vq-rtr", ["python3", ctrl_path, "--plan-down", str(sc["plan"][0]), "--plan-up",
                             str(sc["plan"][1]), "--logdir", rundir], out=os.path.join(rundir, "controller.out"),
                  env=cenv)
    time.sleep(3)                                   # let things settle, controller learns normal delay
    if mode.startswith("veriqos_intent"):
        r = api("POST", "/intent", {"hosts": [CALL4, "fd00:1::10"], "minutes": 60, "who": "user"})
        print("      intent:", r.strip().replace("\n", " ")[:120])
        time.sleep(6)                               # self-checker confirms the intent
    D = sc["duration"]
    rnd = random.Random(f"{sc_name}-{rundir}")
    prm = {"voice_interval": 0.02, "voice_size": 172, "video_kbit": sc.get("video_kbit", 2500),
           "video_fps": sc.get("video_fps", 30), "video_size": 1200}
    if sc.get("randomise"):
        prm.update({"voice_interval": rnd.choice([0.02, 0.03]), "voice_size": rnd.randint(120, 200),
                    "video_kbit": rnd.randint(1000, 4000), "video_fps": rnd.choice([15, 24, 30]),
                    "video_size": rnd.randint(1000, 1200), "game_hz": rnd.randint(30, 64),
                    "game_size": rnd.randint(60, 150), "bulk_streams": rnd.randint(1, 4),
                    "capped_mbit": rnd.randint(2, 4), "udp_bulk_mbit": rnd.randint(5, 12)})
    t0 = time.time()
    meas = [bg("vq-home", ["python3", PROBE, "counter", "--dev", "eth0", "--duration", str(D),
                           "--out", os.path.join(rundir, "download_counter.csv")]),
            bg("vq-home", ["python3", PROBE, "call", "--dst", SRV4, "--src", CALL4, "--duration", str(D),
                           "--interval", str(prm["voice_interval"]), "--size", str(prm["voice_size"]),
                           "--out", os.path.join(rundir, "call.csv")])]
    if sc.get("video"):
        meas.append(bg("vq-home", ["python3", PROBE, "video", "--dst", SRV4, "--src", CALL4,
                                   "--kbit", str(prm["video_kbit"]), "--fps", str(prm["video_fps"]),
                                   "--size", str(prm["video_size"]),
                                   "--duration", str(D), "--out", os.path.join(rundir, "video.csv")]))
    capacity = [(0.0, sc["plan"][0])]
    events = []
    dl, sync, extra = None, None, []
    for t, what in sc["events"]:
        time.sleep(max(0, t0 + t - time.time()))
        events.append({"t": round(time.time() - t0, 3), "what": what})
        if what == "download":
            dl = bg("vq-home", ["iperf3", "-c", SRV4, "-B", DL4, "-R", "-P", "8", "-t", str(D - t - 1), "-J"],
                    out=os.path.join(rundir, "iperf3.json"))
        elif what == "sync":           # the call laptop itself also syncs files (TCP)
            sync = bg("vq-home", ["iperf3", "-c", SRV4, "-B", CALL4, "-p", "5202", "-R", "-P", "4",
                                  "-t", str(D - t - 1), "-J"], out=os.path.join(rundir, "iperf3_sync.json"))
        elif what == "capture":        # classifier: record packet headers on the router's home side
            extra.append(bg("vq-rtr", ["python3", CLASSIFIER, "capture", "--dev", "lan0", "--duration",
                                       str(D - t - 3), "--out", os.path.join(rundir, "packets.csv")],
                            out=os.path.join(rundir, "capture.out")))
        elif what == "upload_bulk":    # PC uploads files (TCP, 8 streams)
            dl = bg("vq-home", ["iperf3", "-c", SRV4, "-B", DL4, "-P", "8", "-t", str(D - t - 1), "-J"],
                    out=os.path.join(rundir, "iperf3.json"))
        elif what == "upload_greedy":  # prioritised laptop floods the upload with UDP
            sync = bg("vq-home", ["iperf3", "-c", SRV4, "-B", CALL4, "-p", "5203", "-u", "-b", "16M", "-l", "1200",
                                  "-t", str(D - t - 1), "-J"], out=os.path.join(rundir, "iperf3_greedy.json"))
        elif what == "game" and sc.get("household"):   # games console: 60 small packets a second, both ways
            extra.append(bg("vq-home", ["python3", PROBE, "call", "--dst", SRV4, "--src", GAME4, "--port", "9001",
                                        "--interval", f"{1 / GAME_HZ:.4f}", "--size", str(GAME_SIZE),
                                        "--duration", str(D - t), "--out", os.path.join(rundir, "game.csv")]))
        elif what == "tvs":            # three TVs, each fetching a 4 s video chunk every 4 s
            for i, ip in enumerate(TV4, 1):
                extra.append(bg("vq-home", ["python3", PROBE, "tv", "--dst", SRV4, "--src", ip,
                                            "--kbit", str(TV_KBIT), "--chunk-s", str(TV_CHUNK_S),
                                            "--duration", str(D - t - 1 - TV_CHUNK_S),
                                            "--out", os.path.join(rundir, f"tv{i}.csv")]))
        elif what == "game":           # game-like: small packets 30-64 times a second, both ways
            extra.append(bg("vq-home", ["python3", PROBE, "call", "--dst", SRV4, "--src", DL4, "--port", "9001",
                                        "--interval", f"{1 / prm['game_hz']:.4f}", "--size", str(prm["game_size"]),
                                        "--duration", str(D - t - 3), "--out", os.path.join(rundir, "game.csv")]))
        elif what == "bulk_mix":       # TCP bulk, rate-capped TCP bulk (e.g. throttled backup), UDP bulk (QUIC-like)
            T = str(D - t - 4)
            extra.append(bg("vq-home", ["iperf3", "-c", SRV4, "-B", DL4, "-R", "-P", str(prm["bulk_streams"]),
                                        "-t", T, "-J"], out=os.path.join(rundir, "iperf3.json")))
            extra.append(bg("vq-home", ["iperf3", "-c", SRV4, "-B", DL4, "-p", "5202", "-R",
                                        "-b", f"{prm['capped_mbit']}M", "-t", T, "-J"],
                            out=os.path.join(rundir, "iperf3_capped.json")))
            extra.append(bg("vq-home", ["iperf3", "-c", SRV4, "-B", CALL4, "-p", "5203", "-u", "-R",
                                        "-b", f"{prm['udp_bulk_mbit']}M", "-l", "1200", "-t", T, "-J"],
                            out=os.path.join(rundir, "iperf3_udp.json")))
        elif what.startswith("wan"):
            _, d, u = what.split()
            lab("wan", d, u, env=env)
            capacity.append((round(time.time() - t0, 3), float(d)))
        elif what == "spike":          # short delay hiccup on the ISP line, speed unchanged
            q = ["rate", f"{sc['plan'][0]}mbit", "limit", "1000"]
            wtc = ["ip", "netns", "exec", "vq-wan", "tc", "qdisc", "change", "dev", "w-in", "root", "netem"]
            subprocess.run(wtc + ["delay", "45ms"] + q, check=True)
            time.sleep(0.3)
            subprocess.run(wtc + ["delay", "10ms"] + q, check=True)
        elif what == "bad-change":
            r = api("POST", "/policy", {"autorate": False, "down_mbit": 120, "who": "demo-operator"})
            events[-1]["response"] = r.strip()
    for p in meas:
        p.wait()
    for p in [dl, sync] + extra:
        if p:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
    with open(os.path.join(rundir, "qdisc_end.txt"), "w") as f:
        f.write(subprocess.run(["ip", "netns", "exec", "vq-rtr", "tc", "-s", "qdisc"], capture_output=True,
                               text=True).stdout)
    stop(ctrl)
    for p in procs + awake:
        stop(p)
    json.dump({"scenario": sc_name, "about": sc["about"], "mode": mode, "t0": t0, "duration": D,
               "plan_mbit": sc["plan"], "events": events, "capacity_down_mbit": capacity,
               "params": prm, "truth_ports": TRUTH,
               "devices": ({"call laptop": CALL4, "games console": GAME4, "download PC": DL4, "TVs": TV4,
                            "tv_kbit": TV_KBIT, "tv_chunk_s": TV_CHUNK_S, "game_hz": GAME_HZ}
                           if sc.get("household") else None), "keep_awake": KEEP_AWAKE,
               "emulation": "ISP line emulated with Linux netem: 10 ms one-way delay, 1000-packet buffer"},
              open(os.path.join(rundir, "meta.json"), "w"), indent=2)
    lab("down", env=env)


def versions(path):
    def out(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True).stdout.strip().splitlines()[0]
        except Exception:
            return "n/a"
    with open(path, "w") as f:
        f.write(f"date: {time.strftime('%Y-%m-%d %H:%M:%S %Z')}\n")
        f.write(f"kernel: {platform.release()} ({platform.machine()})\n")
        f.write(f"tc: {out(['tc', '-V'])}\niperf3: {out(['iperf3', '-v'])}\n")
        f.write(f"python: {platform.python_version()}\n")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("scenario", choices=SCENARIOS)
    p.add_argument("--repeats", type=int, default=10)
    p.add_argument("--keepawake", action="store_true", help="keep the VM's CPUs busy at lowest priority (timer test)")
    p.add_argument("--quick", action="store_true", help="1 repeat per mode")
    p.add_argument("--modes", nargs="*")
    p.add_argument("--root", help="add runs to an existing results folder (one run at a time on slow machines)")
    p.add_argument("--start", type=int, default=1, help="number of the first run (with --root)")
    p.add_argument("--no-report", action="store_true")
    a = p.parse_args()
    global KEEP_AWAKE
    KEEP_AWAKE = a.keepawake
    if os.geteuid() != 0:
        sys.exit("Please run with sudo")
    sc = SCENARIOS[a.scenario]
    modes = a.modes or sc["modes"]
    reps = 1 if a.quick else a.repeats
    tag = "_keepawake" if a.keepawake else ""
    root = a.root or os.path.join(HERE, "results", f"{a.scenario}{tag}_{time.strftime('%Y%m%d_%H%M%S')}")
    os.makedirs(root, exist_ok=True)
    if not os.path.exists(os.path.join(root, "versions.txt")):
        versions(os.path.join(root, "versions.txt"))
    print(f"Scenario '{a.scenario}': {sc['about']}")
    print(f"Saving to {root}")
    for r in range(a.start, a.start + reps):   # interleave modes so slow drift affects all equally
        for m in modes:
            print(f"  run {r}  mode={m}  ({sc['duration']} s)")
            one_run(a.scenario, sc, m, os.path.join(root, m, f"run{r}"))
    if a.no_report:
        return
    print("Making the report...")
    subprocess.run([sys.executable, os.path.join(HERE, "make_report.py"), root], check=True)


if __name__ == "__main__":
    main()
