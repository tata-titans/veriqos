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
  -- added for Round 2 --
  sudo python3 run_experiment.py detect     intent test, plus VeriQoS finding the call BY ITSELF (auto-protect)
  sudo python3 run_experiment.py crash      the controller is killed mid-test: with vs without the fail-safe watchdog
  sudo python3 run_experiment.py drop6      the speed-drop test with the call and download over IPv6
  sudo python3 run_experiment.py h2h        busy evening: cake-autorate (open-source rival) vs VeriQoS
  sudo python3 run_experiment.py call_dl    a big download starts during a video call, steady line (Evaluator Test 1)
  sudo python3 run_experiment.py realmode   speed drop, VeriQoS in REAL-ROUTER mode (ICMP reflector + nftables)
  -- live mode: REAL INTERNET (see LIVE.md) --
  sudo python3 run_experiment.py live_drop  real download + call; the line cap (EMULATED) drops 20 -> 8 -> 20
  sudo python3 run_experiment.py live_drop --line http://10.42.0.1:8090   same, cap on the line laptop (hotspot)
  sudo python3 run_experiment.py live_real  real download + call on the real line, nothing emulated
Every scenario runs 10 times by default (--repeats N to change).

Every run starts from a clean, freshly built lab (reset), sets the fake
internet line, starts the traffic, makes the change at a fixed second,
collects the data, and tears everything down. A report is written at the end.
"""
import argparse, json, os, platform, random, shutil, signal, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
LAB = os.path.join(HERE, "lab.sh")
PROBE = os.path.join(HERE, "veriqos", "probe.py")
CTRL = os.path.join(HERE, "veriqos", "controller.py")
CLASSIFIER = os.path.join(HERE, "veriqos", "classifier.py")
WATCHDOG = os.path.join(HERE, "veriqos", "watchdog.py")
CONFIGS = os.path.join(HERE, "configs")
AUTORATE_DIR = os.environ.get("CAKE_AUTORATE_DIR", os.path.join(HERE, "third_party", "cake-autorate"))
IPERF3 = os.environ.get("IPERF3", "iperf3")
# controller config per VeriQoS mode (all modes not listed use configs/lab.json)
MODE_CONFIG = {"veriqos_icmp": "lab-realmode.json", "veriqos_icmp_low": "lab-realmode-lowfloor.json",
               "veriqos_low": "lab-lowfloor.json", "veriqos_intent_low": "lab-lowfloor.json"}
# Ground truth for the classifier test: server port -> what the traffic really is.
# (Ports are only used to grade the classifier; the classifier itself never looks at them.)
TRUTH = {9000: "interactive", 9001: "interactive", 9100: "video_call",
         5201: "bulk", 5202: "bulk", 5203: "bulk"}
SRV4, CALL4, DL4 = "198.51.100.10", "10.0.1.10", "10.0.1.20"
SRV6, CALL6, DL6 = "2001:db8::10", "fd00:1::10", "fd00:1::20"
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
    "call_dl": {   # the brief's first illustrative scenario (Evaluator page, Test 1)
        "about": ("Video call running (voice + 2.5 Mbit/s video); a big download (8 streams, like an ISO image) starts "
                  "at 10 s on a steady 100/20 Mbit/s line. Does the call's delay stay low?"),
        "plan": (100, 20), "duration": 60,
        "modes": ["fifo", "cake_static", "veriqos"],
        "events": [(10, "download")],
        "video": True,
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
    "guard": {
        "about": ("Same traffic as the intent test, but the priority is deliberately put in the WRONG CAKE lane "
                  "(the low-priority Bulk lane). The intent guard must notice the loss and switch it off"),
        "plan": (20, 20), "duration": 45,
        "modes": ["veriqos_intent_bad"],
        "events": [(10, "download"), (10, "sync")],
        "video": True,
    },
    # ---------------- Round 2 additions ----------------
    "detect": {
        "about": ("Same traffic as the intent test (20 Mbit/s line; laptop on a 2.5 Mbit/s video call while it syncs "
                  "files and a PC downloads). Third setting: nobody presses anything - VeriQoS's detector (packet "
                  "sizes and timing only) finds the call and protects it, through the self-checker"),
        "plan": (20, 20), "duration": 60,
        "modes": ["veriqos", "veriqos_intent", "veriqos_auto"],
        "events": [(10, "download"), (10, "sync")],
        "video": True,
    },
    "detect_late": {
        "about": ("Harder detection test: the PC download and the laptop's file sync start FIRST (line already congested); "
                  "the video call starts at 15 s. Can the detector still recognise the call when its packets already "
                  "arrive late and in clumps?"),
        "plan": (20, 20), "duration": 60,
        "modes": ["veriqos", "veriqos_auto"],
        "events": [(2, "download"), (2, "sync"), (15, "video")],
        # analysis only: add  --events-extra capture capture:wan0  to also record headers on both router sides
        "video": True, "video_at": 15,
    },
    "crash": {
        "about": ("Call + big download; at 20 s the VeriQoS controller is killed (kill -9); the internet drops "
                  "100->20 Mbit/s at 30 s and comes back at 60 s. Without vs with the fail-safe watchdog"),
        "plan": (100, 20), "duration": 80,
        "modes": ["veriqos_nowatchdog", "veriqos"],
        "events": [(10, "download"), (20, "kill-controller"), (30, "wan 20 20"), (60, "wan 100 20")],
    },
    "drop6": {
        "about": ("IPv6: call and big download both over IPv6; internet drops 100->20 Mbit/s at 30 s; back to 100 at 60 s"),
        "plan": (100, 20), "duration": 80,
        "modes": ["fifo", "cake_static", "cake_low", "veriqos"],
        "events": [(10, "download"), (30, "wan 20 20"), (60, "wan 100 20")],
        "ipv6": True,
    },
    "h2h": {
        "about": ("Head-to-head on the busy-evening test (call + game + 3 TVs + 8-stream download, 100->20->100 Mbit/s): "
                  "cake-autorate (open-source adaptive CAKE, default settings, same start/ceiling/minimum) vs VeriQoS"),
        "plan": (100, 20), "duration": 80,
        "modes": ["cake_static", "cake_autorate", "veriqos"],
        "events": [(0, "game"), (5, "tvs"), (10, "download"), (30, "wan 20 20"), (60, "wan 100 20")],
        "household": True,
    },
    "realmode": {
        "about": ("Speed-drop test with VeriQoS in REAL-ROUTER mode: the speed checker uses plain ICMP timestamp "
                  "requests (what it would send to public servers) and priorities go through nftables. "
                  "Compared with lab mode (own echo server + speed bursts)"),
        "plan": (100, 20), "duration": 80,
        "modes": ["cake_static", "veriqos", "veriqos_icmp"],
        "events": [(10, "download"), (30, "wan 20 20"), (60, "wan 100 20")],
    },
    "slowline": {
        "about": ("Very slow line: 10/3 Mbit/s plan (like the gateway's capped line). Video call (360 kbit/s down) "
                  "on the laptop + online game on a console from 0 s; a PC starts a big download (8 streams) at 5 s; "
                  "the line drops to 1 / 0.5 Mbit/s at 25 s and comes back to 10 / 3 at 55 s. Checks whether VeriQoS "
                  "can follow a line slower than its floor (veriqos = lab floor 5/2 Mbit/s; *_low = floor 0.5/0.25) "
                  "and whether 'prioritise my call' matters once the call needs more than its fair share"),
        "plan": (10, 3), "duration": 75,
        "modes": ["fifo", "veriqos", "veriqos_low", "veriqos_intent_low"],
        "events": [(0, "game"), (5, "download"), (25, "wan 1 0.5"), (55, "wan 10 3")],
        "household": True, "video": True, "video_kbit": 360, "video_fps": 15, "video_size": 1000,
    },
    "cloudgame": {
        "about": ("Cloud game + download on ONE laptop (12 Dec gateway test cg20-5a, emulated): 20/3 Mbit/s plan; an "
                  "8 Mbit/s UDP video stream to the laptop that does NOT slow down (worst case: a real cloud game adapts "
                  "somewhat) from 0 s; the same laptop downloads (4 TCP streams) from 3 s; the line drops to 5 Mbit/s at "
                  "20 s and comes back to 20 at 40 s. VeriQoS as on the gateway: ICMP speed checker (no burst server), "
                  "floor 1 Mbit/s. Question: does the limit get back up after the line returns?"),
        "plan": (20, 3), "duration": 70,
        "modes": ["cake_static", "veriqos_icmp_low"],
        "events": [(0, "cloudgame"), (3, "sync"), (20, "wan 5 3"), (40, "wan 20 3")],
    },
    "cloudgame_short": {
        "about": ("Same as cloudgame, squeezed for sandboxes that stop every process after ~45 s: game stream from 0 s, "
                  "laptop download from 1 s, line 20 -> 5 at 8 s, back to 20 at 16 s, end at 32 s"),
        "plan": (20, 3), "duration": 32,
        "modes": ["cake_static", "veriqos_icmp_low"],
        "events": [(0, "cloudgame"), (1, "sync"), (8, "wan 5 3"), (16, "wan 20 3")],
    },
    "line1": {
        "about": ("Steady 1 Mbit/s line (the planned gateway demo): VeriQoS fixed at 0.85 / 2.5 Mbit/s like the Test "
                  "page's fixed limit. Video call (360 kbit/s down) + game from 0 s; a PC starts a big download "
                  "(8 streams) at 5 s. With vs without 'prioritise my call'"),
        "plan": (1, 3), "duration": 60,
        "modes": ["fifo", "veriqos_low", "veriqos_intent_low"],
        "events": [(0, "fixed 0.85 2.5"), (0, "game"), (1, "intent"), (5, "download")],
        "household": True, "video": True, "video_kbit": 360, "video_fps": 15, "video_size": 1000,
    },
    "line1_up": {
        "about": ("Steady 1 Mbit/s UPLOAD (10 Mbit/s down): VeriQoS fixed at 8.5 / 0.85 Mbit/s. Call (voice probe) + game "
                  "from 0 s; a PC starts a big upload (8 streams, e.g. a cloud backup) at 5 s. With vs without "
                  "'prioritise my call'"),
        "plan": (10, 1), "duration": 60,
        "modes": ["fifo", "veriqos_low", "veriqos_intent_low"],
        "events": [(0, "fixed 8.5 0.85"), (0, "game"), (1, "intent"), (5, "upload_bulk")],
        "household": True,
    },
    # ---- LIVE: real internet (lab.sh live-up). Real HTTPS download from Cloudflare, call = ICMP echo to 1.1.1.1
    # ---- every 20 ms. Only the line cap is EMULATED (line/line.py: in the VM, or on the line laptop with --line URL).
    "live_drop": {
        "about": ("REAL INTERNET: work call (ping to 1.1.1.1 every 20 ms) during a real 8-stream HTTPS download from 10 s; "
                  "the line cap (EMULATED with netem) drops 20 -> 8 Mbit/s at 30 s and returns to 20 at 60 s"),
        "plan": (20, 4), "duration": 80, "live": True, "drop_to": 8,
        "modes": ["fifo", "cake_static", "veriqos"],
        "events": [(10, "download"), (30, "line 8 4"), (60, "line 20 4")],
    },
    "live_real": {
        "about": ("REAL INTERNET, NOTHING EMULATED: work call (ping to 1.1.1.1 every 20 ms) during a real 8-stream HTTPS "
                  "download from 10 s, on the real line as it is (no cap). Plan speed = a speed test just before each run"),
        "plan": None, "duration": 60, "live": True,
        "modes": ["fifo", "veriqos"],
        "events": [(10, "download")],
    },
}
LIVE_CALL_DST = "1.1.1.1"           # not a VeriQoS reflector (configs/live.json), so the call probe is independent
LINE = os.path.join(HERE, "line", "line.py")
LIVE_LINE = "vm"                    # --line: "vm" (cap in vq-wan), a line laptop URL, or "none"


KEEP_AWAKE = False


def lab(*args, env=None):
    subprocess.run(["bash", LAB, *args], check=True, env=env, stdout=subprocess.DEVNULL)


def bg(ns, args, out=None, env=None):
    f = open(out, "w") if out else subprocess.DEVNULL
    if args and args[0] == "iperf3":
        args = [IPERF3, *args[1:]]
    return subprocess.Popen(["ip", "netns", "exec", ns, *args], stdout=f, stderr=subprocess.STDOUT, env=env)


def autorate_config(rundir, plan):
    """cake-autorate config for the lab: its own defaults, except the interfaces, the one reflector we
    have (the lab's server), and the same start / ceiling / minimum speeds VeriQoS uses (95% / 99% / 5-2 Mbit/s)."""
    d, u = plan
    rundir = os.path.abspath(rundir)
    path = os.path.join(rundir, "config.lab.sh")
    with open(path, "w") as f:
        f.write(f"""dl_if=lan0
ul_if=wan0
adjust_dl_shaper_rate=1
adjust_ul_shaper_rate=1
min_dl_shaper_rate_kbps=5000
base_dl_shaper_rate_kbps={int(d * 950)}
max_dl_shaper_rate_kbps={int(d * 990)}
min_ul_shaper_rate_kbps=2000
base_ul_shaper_rate_kbps={int(u * 950)}
max_ul_shaper_rate_kbps={int(u * 990)}
pinger_method=fping
reflectors=("{SRV4}")
no_pingers=1
randomize_reflectors=0
reflector_ping_interval_s=0.05
output_processing_stats=1
output_summary_stats=1
log_file_path_override="{rundir}"
""")
    return path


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
    lab("mode", "veriqos" if mode.startswith("veriqos") or mode == "cake_autorate" else mode, env=env)
    procs = [bg("vq-srv", ["python3", PROBE, "echo"]),
             bg("vq-srv", ["python3", PROBE, "vserver"]),
             bg("vq-srv", ["iperf3", "-s", "-B", SRV4]),
             bg("vq-srv", ["iperf3", "-s", "-B", SRV4, "-p", "5202"]),
             bg("vq-srv", ["iperf3", "-s", "-B", SRV4, "-p", "5203"]),
             bg("vq-srv", ["python3", PROBE, "echo", "--port", "9001"]),
             bg("vq-srv", ["python3", PROBE, "chunks"])]
    if sc.get("ipv6"):
        procs.append(bg("vq-srv", ["iperf3", "-s", "-B", SRV6, "-p", "5210"]))
    # Optional (--keepawake): keep the VM's CPUs busy at lowest priority. An idle VM wakes its
    # timers late (adds 15-70 ms to the emulated line when idle), but in our tests the busy
    # loops also delayed packets under load, so this is OFF by default.
    awake = []
    if KEEP_AWAKE:
        for _ in range(os.cpu_count() or 1):
            awake.append(subprocess.Popen(["chrt", "-i", "0", "python3", "-c", "while True: pass"],
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    ctrl, wdog = None, None
    if mode.startswith("veriqos"):
        cenv = dict(env, VQ_LANE="1:1") if mode == "veriqos_intent_bad" else env
        cfg = os.path.join(CONFIGS, MODE_CONFIG.get(mode, "lab.json"))
        cmd = ["python3", CTRL, "--config", cfg, "--plan-down", str(sc["plan"][0]), "--plan-up",
               str(sc["plan"][1]), "--logdir", rundir, "--state-dir", rundir]
        if mode == "veriqos_auto":
            cmd.append("--auto-protect")
        ctrl = bg("vq-rtr", cmd, out=os.path.join(rundir, "controller.out"), env=cenv)
        if mode != "veriqos_nowatchdog":
            wdog = bg("vq-rtr", ["python3", WATCHDOG, "--config", cfg, "--state-dir", rundir, "--logdir", rundir],
                      out=os.path.join(rundir, "watchdog.out"), env=env)
    elif mode == "cake_autorate":
        script = os.path.join(AUTORATE_DIR, "cake-autorate.sh")
        if not os.path.exists(script):
            sys.exit(f"cake-autorate not found at {script}. Run:  ./tools/get_cake_autorate.sh")
        aenv = dict(env, CAKE_AUTORATE_SCRIPT_PREFIX=AUTORATE_DIR, CAKE_AUTORATE_CONFIG_PREFIX=os.path.abspath(rundir))
        ctrl = bg("vq-rtr", ["bash", script, autorate_config(rundir, sc["plan"])],
                  out=os.path.join(rundir, "autorate.out"), env=aenv)
    time.sleep(3)                                   # let things settle, controller learns normal delay
    if mode.startswith("veriqos_intent"):
        r = api("POST", "/intent", {"hosts": [CALL4, "fd00:1::10"], "minutes": 60, "who": "user"})
        print("      intent:", r.strip().replace("\n", " ")[:120])
        time.sleep(6)                               # self-checker confirms the intent
    D = sc["duration"]
    rnd = random.Random(f"{sc_name}-{rundir}")
    prm = {"video_at": sc.get("video_at", 0),
           "voice_interval": 0.02, "voice_size": 172, "video_kbit": sc.get("video_kbit", 2500),
           "video_fps": sc.get("video_fps", 30), "video_size": sc.get("video_size", 1200)}
    if sc.get("randomise"):
        prm.update({"voice_interval": rnd.choice([0.02, 0.03]), "voice_size": rnd.randint(120, 200),
                    "video_kbit": rnd.randint(1000, 4000), "video_fps": rnd.choice([15, 24, 30]),
                    "video_size": rnd.randint(1000, 1200), "game_hz": rnd.randint(30, 64),
                    "game_size": rnd.randint(60, 150), "bulk_streams": rnd.randint(1, 4),
                    "capped_mbit": rnd.randint(2, 4), "udp_bulk_mbit": rnd.randint(5, 12)})
    t0 = time.time()
    meas = [bg("vq-home", ["python3", PROBE, "counter", "--dev", "eth0", "--duration", str(D),
                           "--out", os.path.join(rundir, "download_counter.csv")]),
            bg("vq-home", ["python3", PROBE, "call", "--dst", SRV6 if sc.get("ipv6") else SRV4,
                           "--src", CALL6 if sc.get("ipv6") else CALL4, "--duration", str(D),
                           "--interval", str(prm["voice_interval"]), "--size", str(prm["voice_size"]),
                           "--out", os.path.join(rundir, "call.csv"), "--live", os.path.join(rundir, "call_live.csv")])]
    if sc.get("video") and not sc.get("video_at"):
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
        if what == "download" and sc.get("ipv6"):
            dl = bg("vq-home", ["iperf3", "-c", SRV6, "-B", DL6, "-p", "5210", "-R", "-P", "8", "-t", str(D - t - 1),
                                "-J"], out=os.path.join(rundir, "iperf3.json"))
        elif what == "download":
            dl = bg("vq-home", ["iperf3", "-c", SRV4, "-B", DL4, "-R", "-P", "8", "-t", str(D - t - 1), "-J"],
                    out=os.path.join(rundir, "iperf3.json"))
        elif what == "video":              # video call starting later in the run
            meas.append(bg("vq-home", ["python3", PROBE, "video", "--dst", SRV4, "--src", CALL4,
                                       "--kbit", str(prm["video_kbit"]), "--fps", str(prm["video_fps"]),
                                       "--size", str(prm["video_size"]), "--duration", str(D - t - 1),
                                       "--out", os.path.join(rundir, "video.csv")]))
        elif what == "cloudgame":          # cloud-game stand-in: unresponsive 8 Mbit/s UDP video down to the laptop
            extra.append(bg("vq-home", ["iperf3", "-c", SRV4, "-B", CALL4, "-p", "5203", "-u", "-R", "-b", "8M",
                                        "-l", "1200", "-t", str(D - t - 1), "-i", "1", "-J"],
                            out=os.path.join(rundir, "iperf3_game.json")))
        elif what == "kill-controller":    # simulate a crash: no clean shutdown, no goodbye
            if ctrl and ctrl.poll() is None:
                subprocess.run(["pkill", "-9", "-f", CTRL])
                ctrl.wait()
        elif what == "sync":           # the call laptop itself also syncs files (TCP)
            sync = bg("vq-home", ["iperf3", "-c", SRV4, "-B", CALL4, "-p", "5202", "-R", "-P", "4",
                                  "-t", str(D - t - 1), "-J"], out=os.path.join(rundir, "iperf3_sync.json"))
        elif what.startswith("capture"):   # classifier: record packet headers ("capture" = home side, "capture:wan0")
            dev = what.split(":")[1] if ":" in what else "lan0"
            name = "packets.csv" if dev == "lan0" else f"packets_{dev}.csv"
            extra.append(bg("vq-rtr", ["python3", CLASSIFIER, "capture", "--dev", dev, "--duration",
                                       str(D - t - 3), "--out", os.path.join(rundir, name)],
                            out=os.path.join(rundir, f"capture_{dev}.out")))
        elif what == "upload_bulk":    # PC uploads files (TCP, 8 streams)
            dl = bg("vq-home", ["iperf3", "-c", SRV4, "-B", DL4, "-P", "8", "-t", str(D - t - 1), "-J"],
                    out=os.path.join(rundir, "iperf3.json"))
        elif what == "upload_greedy":  # prioritised laptop floods the upload with UDP
            sync = bg("vq-home", ["iperf3", "-c", SRV4, "-B", CALL4, "-p", "5203", "-u", "-b", "16M", "-l", "1200",
                                  "-t", str(D - t - 1), "-J"], out=os.path.join(rundir, "iperf3_greedy.json"))
        elif what == "game" and sc.get("household"):   # games console: 60 small packets a second, both ways
            extra.append(bg("vq-home", ["python3", PROBE, "call", "--dst", SRV4, "--src", GAME4, "--port", "9001",
                                        "--interval", f"{1 / GAME_HZ:.4f}", "--size", str(GAME_SIZE),
                                        "--duration", str(D - t), "--out", os.path.join(rundir, "game.csv"),
                                        "--live", os.path.join(rundir, "game_live.csv")]))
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
        elif what.startswith("fixed"):     # fixed limit, as the Test page sets it (VeriQoS modes only)
            if mode.startswith("veriqos"):
                _, d, u = what.split()
                events[-1]["response"] = api("POST", "/experiment", {"mode": "fixed", "down_mbit": float(d),
                                                                     "up_mbit": float(u), "who": "lab"}).strip()[:200]
        elif what == "intent":            # (re)apply the call's priority: starting a fixed experiment cancels it
            if mode.startswith("veriqos_intent"):
                events[-1]["response"] = api("POST", "/intent", {"hosts": [CALL4, "fd00:1::10"], "minutes": 60,
                                                                 "who": "user"}).strip()[:200]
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
    stop(wdog)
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


# ------------------------------------------------------------------ live mode (real internet)
def set_line(down, up, rundir):
    """Change the EMULATED line cap. 'vm' = line.py inside vq-wan; a URL = the line laptop's API (line.py serve).
    Any failure stops the run: a run whose line did not change cannot be reported as a speed-drop test."""
    if LIVE_LINE == "none":
        raise RuntimeError("this scenario changes the line speed, but --line none was given")
    if LIVE_LINE == "vm":
        env = dict(os.environ, VQ_LINE_STATE=os.path.join(rundir, "line_state.json"))
        r = subprocess.run(["python3", LINE, "--netns", "vq-wan", "--down-dev", "w-in", "--up-dev", "w-out",
                            "set", str(down), str(up)], capture_output=True, text=True, env=env)
        if r.returncode:
            raise RuntimeError(f"line cap failed: {r.stderr.strip() or r.stdout.strip()}")
        return json.loads(r.stdout)
    import urllib.request
    req = urllib.request.Request(LIVE_LINE.rstrip("/") + "/line", method="POST",
                                 data=json.dumps({"down_mbit": down, "up_mbit": up}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=6) as r:
        st = json.load(r)
    if st.get("down_mbit") != float(down):
        raise RuntimeError(f"line laptop did not apply {down} Mbit/s: {st}")
    return st


def speed_test(rundir):
    """Real line speed right now (no shaping anywhere): 8 s download + 6 s upload from the home side."""
    res = {}
    for name, extra, dur in (("down", [], 8), ("up", ["--upload", "--upload-mb", "1", "--streams", "4"], 6)):
        out = os.path.join(rundir, f"speedtest_{name}.csv")
        subprocess.run(["ip", "netns", "exec", "vq-home", "python3", PROBE, "web", "--src", DL4, "--duration", str(dur),
                        "--out", out, *extra], capture_output=True)
        try:
            s = json.load(open(out + ".summary.json"))
        except (OSError, ValueError):
            s = {"ok": False, "bytes": 0}
        if not s.get("ok"):
            raise RuntimeError(f"speed test ({name}) failed: {s.get('first_errors')}")
        res[name] = round(s["bytes"] * 8 / 1e6 / dur, 1)
    return res


def one_run_live(sc_name, sc, mode, rundir):
    os.makedirs(rundir, exist_ok=True)
    lab("live-down")                                   # journaled: removes only an earlier live lab, nothing else
    lab("live-up")
    failed, procs, ctrl, wdog, dl = None, [], None, None, None
    t0, D, capacity, events = time.time(), sc["duration"], [], []
    plan, emulation = sc["plan"] or (0, 0), "n/a (run failed before the line was set)"
    try:
        r = subprocess.run(["bash", LAB, "live-selftest"], capture_output=True, text=True)
        open(os.path.join(rundir, "selftest.txt"), "w").write(r.stdout + r.stderr)
        if r.returncode:
            raise RuntimeError("live-selftest failed (no internet from the home side?)")
        if sc["plan"]:
            plan = sc["plan"]
            set_line(*plan, rundir)
            line_where = "line laptop " + LIVE_LINE if LIVE_LINE.startswith("http") else "vq-wan in this VM"
            emulation = (f"Real internet (Cloudflare HTTPS, ICMP to {LIVE_CALL_DST}); line cap EMULATED with netem "
                         f"(line/line.py, {line_where}, 1000-packet buffer, no extra delay)")
        else:
            st = speed_test(rundir)
            plan = (st["down"], st["up"])
            emulation = (f"Real internet, real line, nothing emulated (except that the router is a VM namespace). "
                         f"Plan = speed test before the run: {st['down']} down / {st['up']} up Mbit/s")
        env = dict(os.environ, PLAN_DOWN_MBIT=str(plan[0]), PLAN_UP_MBIT=str(plan[1]), CAKE_EXTRA="nat")
        lab("mode", "veriqos" if mode.startswith("veriqos") else mode, env=env)
        if mode.startswith("veriqos"):
            cfg = os.path.join(CONFIGS, "live.json")
            ctrl = bg("vq-rtr", ["python3", CTRL, "--config", cfg, "--plan-down", str(plan[0]), "--plan-up", str(plan[1]),
                                 "--logdir", rundir, "--state-dir", rundir], out=os.path.join(rundir, "controller.out"))
            wdog = bg("vq-rtr", ["python3", WATCHDOG, "--config", cfg, "--state-dir", rundir, "--logdir", rundir],
                      out=os.path.join(rundir, "watchdog.out"))
        time.sleep(4)                                  # controller learns the normal delay
        t0 = time.time()
        procs = [bg("vq-home", ["python3", PROBE, "counter", "--dev", "eth0", "--duration", str(D),
                                "--out", os.path.join(rundir, "download_counter.csv")]),
                 bg("vq-home", ["python3", PROBE, "pingcall", "--dst", LIVE_CALL_DST, "--src", CALL4, "--duration", str(D),
                                "--out", os.path.join(rundir, "call.csv")], out=os.path.join(rundir, "call.out"))]
        capacity.append((0.0, plan[0]))
        for t, what in sc["events"]:
            time.sleep(max(0, t0 + t - time.time()))
            events.append({"t": round(time.time() - t0, 3), "what": what})
            if what == "download":
                dl = bg("vq-home", ["python3", PROBE, "web", "--src", DL4, "--streams", "8", "--duration", str(D - t - 1),
                                    "--out", os.path.join(rundir, "web.csv")], out=os.path.join(rundir, "web.out"))
            elif what.startswith("line"):
                _, d, u = what.split()
                events[-1]["line"] = set_line(float(d), float(u), rundir)
                capacity.append((round(time.time() - t0, 3), float(d)))
        for p in procs:
            p.wait()
        if dl:
            dl.wait(timeout=30)
            try:
                s = json.load(open(os.path.join(rundir, "web.csv.summary.json")))
                if not s.get("ok"):
                    failed = f"download traffic failed: {s.get('first_errors')}"
            except (OSError, ValueError):
                failed = "download traffic wrote no summary"
        with open(os.path.join(rundir, "qdisc_end.txt"), "w") as f:
            f.write(subprocess.run(["ip", "netns", "exec", "vq-rtr", "tc", "-s", "qdisc"], capture_output=True,
                                   text=True).stdout)
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as e:
        failed = str(e)
    finally:
        for p in [ctrl, wdog, dl] + procs:
            stop(p)
        if sc["plan"] and LIVE_LINE.startswith("http"):
            try:
                set_line(*sc["plan"], rundir)          # leave the line laptop at the plan speed
            except Exception:
                pass
        lab("live-down")
    json.dump({"scenario": sc_name, "about": sc["about"], "mode": mode, "t0": t0, "duration": D,
               "plan_mbit": list(plan), "events": events, "capacity_down_mbit": capacity, "params": {},
               "live": True, "line": LIVE_LINE, "failed": failed, "emulation": emulation, "keep_awake": False},
              open(os.path.join(rundir, "meta.json"), "w"), indent=2)
    if failed:
        print(f"      RUN FAILED (kept, excluded from the report): {failed}")


def versions(path):
    def out(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True).stdout.strip().splitlines()[0]
        except Exception:
            return "n/a"
    with open(path, "w") as f:
        f.write(f"date: {time.strftime('%Y-%m-%d %H:%M:%S %Z')}\n")
        f.write(f"kernel: {platform.release()} ({platform.machine()})\n")
        f.write(f"tc: {out(['tc', '-V'])}\niperf3: {out([IPERF3, '-v'])}\n")
        try:
            git = subprocess.run(["git", "-C", HERE, "describe", "--always", "--dirty"], capture_output=True,
                                 text=True).stdout.strip()
        except OSError:
            git = "n/a"
        f.write(f"veriqos code version (git): {git or 'n/a'}\n")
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
    p.add_argument("--events-extra", nargs="*", default=[], help="extra events at 2 s, e.g. capture capture:wan0")
    p.add_argument("--line", default="vm", help="live tests: who caps the line - 'vm' (vq-wan in this VM), "
                   "a line laptop URL like http://10.42.0.1:8090 (line/line.py serve), or 'none'")
    a = p.parse_args()
    global KEEP_AWAKE, LIVE_LINE
    KEEP_AWAKE = a.keepawake
    LIVE_LINE = a.line
    if os.geteuid() != 0:
        sys.exit("Please run with sudo")
    sc = dict(SCENARIOS[a.scenario])
    if a.events_extra:
        sc["events"] = sorted(sc["events"] + [(2, e) for e in a.events_extra], key=lambda x: x[0])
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
            (one_run_live if sc.get("live") else one_run)(a.scenario, sc, m, os.path.join(root, m, f"run{r}"))
    if a.no_report:
        return
    print("Making the report...")
    subprocess.run([sys.executable, os.path.join(HERE, "make_report.py"), root], check=True)


if __name__ == "__main__":
    main()
