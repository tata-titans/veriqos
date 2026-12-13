# Evaluator page: the brief's three tests, run from a browser

The Evaluator page (`/evaluate`) turns the three illustrative scenarios of Case Study 3 into named tests. Anyone can
start them, watch them round by round, and read the results back afterwards. Every test compares the **normal
router** (left column) with **VeriQoS** (right column). Plain CAKE can be added as an optional extra column.

| Test | Case brief scenario | LAB version (emulated) | REAL version (our gateway) |
|---|---|---|---|
| 1 | A large download starts during a video conference | `call_dl`: steady 100/20 Mbit/s line, call + 2.5 Mbit/s video, 8-stream download from 10 s (60 s per run) | call laptop (Meet/Teams) + download device, line capped at 10 Mbit/s with `wan_cap.sh` (or the real line) |
| 2 | WAN drops from 100 to 20 Mbit/s | `drop`: 100 → 20 Mbit/s at 30 s, back at 60 s, call + 8-stream download (80 s) | ONE call laptop that also runs the download (it starts 30 s into each phase), emulated line 50 → 10 → 50 Mbit/s: the brief's 5× drop at a speed the phone line can carry (see below) |
| 3 | Three TVs stream while a game needs low lag | `household`: call, game, 3 TVs (3 Mbit/s chunks), PC download, 100 → 20 → 100 (80 s) | cloud game laptop (scored on its own WebRTC lag) + up to 3 4K YouTube TVs, a download and a Clash Royale phone (recommended; each scored when present), line capped at 50 Mbit/s; normal router, plain CAKE and VeriQoS |

**LAB** = emulated line and scripted traffic in Linux network namespaces (`lab.sh`, `run_experiment.py`). Every LAB
number is labelled EMULATED: the ISP line is netem (10 ms each way, 1000-packet modem buffer).
**REAL** = real devices on the gateway's Wi-Fi and the real internet. Where the line is capped, the cap is labelled
"EMULATED with tools/wan_cap.sh".

## For evaluators: run it on your own machine (LAB)

You need Linux with root. On a Mac or Windows PC, a Linux VM is fine. With [Multipass](https://multipass.run):

```bash
multipass launch 24.04 --name veriqos --cpus 4 --memory 4G --disk 20G
multipass shell veriqos
git clone https://github.com/tata-titans/veriqos.git && cd veriqos   # or copy the release zip in
sudo ./setup.sh            # once: iproute2, iperf3, CAKE + netem kernel modules, matplotlib
sudo ./evaluate.sh         # prints the page address
```

Open `http://<VM address>:8080/evaluate` in your browser (`multipass info veriqos` shows the address; on the Linux machine
itself use `http://localhost:8080/evaluate`). Then:

1. Pick a test and keep **LAB** selected. The card shows the brief's sentence, what happens second by second, how the
   data is recorded, and the **pass rule**. The rule is fixed in the code before any test runs.
2. Optional: tick plain CAKE to add a column, and set the number of rounds (default 3). Test 1 takes about
   5 minutes at the default; tests 2 and 3 take about 7 minutes.
3. Press **Start test**. Each round runs the normal router first, then VeriQoS. Every setup runs on a freshly
   built network with exactly the same timeline.
4. **While it runs**, the page shows "Round 2 of 3 · VeriQoS · 0:42 / 1:20" and three live charts: call delay,
   download speed, and the queue in the line's buffer (solid) and in the router (dashed). The setups that already
   ran are drawn faintly behind, for comparison.
5. **Round cards** appear one under the other: "Round 1 result", then Round 2, and so on. Each card has one column
   per setup. A column shows "Test in progress…" while that setup runs and "Crunching the numbers…" for the
   second after. Then its numbers appear, with the change against the normal router.
6. **Overall** merges the rounds: the median of every complete round. The pass rule shows PASS or NOT MET and how
   many rounds held.
7. When the test ends, the page shows the lab report (`summary.md`) and its figure, the software versions, and
   **Download everything (.zip)**. The zip holds every raw per-packet file, the line settings (`meta.json`) and
   the exact command. Every run is listed under **Saved results** and can be opened again later.

The same tests without the page:
`sudo python3 run_experiment.py call_dl --repeats 3 --modes fifo veriqos` (or `drop` / `household`), then
`python3 make_report.py results/<folder>`.

## For our team: REAL tests on the gateway

Open `http://10.42.0.1:8080/evaluate` (it is in the dashboard's menu), pick the test, and switch to **REAL**.
The card lists the devices it needs. Each device opens `/test` and taps its role (Call, Download, YouTube,
YouTube 2, YouTube 3, Game).

1. Turn the emulated line on first, as the card says: `sudo tools/wan_cap.sh on 10`, or `on 50` for test 2.
   Turn it off with `sudo tools/wan_cap.sh off` when you are done. Tests 1 and 3 can also use "Real line, no cap".
   Those results are noisier: the queue may sit in the phone, where no router setting reaches it.
2. Start the call, videos, game and download **before** pressing Start, and keep them running until the end.
3. Each phase runs one setup (default 2 to 3 minutes; the first 30 s after a switch are not scored). The order of
   setups rotates each round. The live charts show the call device's delay, the download speed (seen by the
   gateway), and the emulated line's queue.
4. At the end, upload the call laptop's `chrome://webrtc-internals` dump on `/test` (Results). The call's own
   round trip, video bitrate and freezes then appear in the round cards.

### Test 2 REAL: one laptop, line 50 → 10 → 50 (changed 13 Dec 2026)

The brief's line drop happens while a download runs in the background and the call must stay protected. So by default
the call laptop runs the download itself ("Download device: Same laptop as the call"); a separate download device can
still be picked. Every phase lasts 3.5 minutes:

| Time in the phase | What happens |
|---|---|
| 0:00 to 0:30 | call alone on a 50 Mbit/s line (the "before" picture) |
| 0:30 | the call laptop's `/test` page starts the download by itself |
| 1:30 | the emulated line drops to 10 Mbit/s |
| 2:30 | the line returns to 50 Mbit/s; the download stops at the phase's end |

Why 50 → 10 → 50: it is the brief's 100 → 20 drop (5× slower) scaled to our phone line, which measured 188 to
254 Mbit/s down through the gateway, so 50 is a line the phone can always fill. 100 would need `plan_down_mbit 100`
and leaves little headroom on a phone line that varies. Gateway config: `plan_down_mbit 50`, `min_down_mbit` about 1,
`floor_of_start` 0.05. With "VeriQoS + Prioritise my call" turn QUIC off in Chrome on that laptop
(`chrome://flags/#enable-quic` = Disabled), because Prioritise covers all of the laptop's UDP.

Each round card then shows **"Before and after the download started"** for every setup, part by part: the call's
typical delay and the download speed (normal router and VeriQoS alike), and for VeriQoS the download limit at the
start and end of the part, its lowest value, the number of changes, the cuts for a slower line, the jumps back, and
every priority change (kept, rolled back, switched off). Read from the run's `metrics_NN_arm.json`,
`priority_NN_arm.json` and the probes.

### Test 3 REAL: three TVs and a cloud game on a 50 Mbit/s line (changed 13 Dec 2026)

* Line: `sudo tools/wan_cap.sh on 50`. Three 4K YouTube streams, a cloud game and a download really compete at
  50, and the phone line can always carry it. Gateway config `plan_down_mbit 50`; plain CAKE uses 42.5/5.
* Setups: normal router, plain CAKE (fixed 42.5/5) and VeriQoS; "VeriQoS + Prioritise my call" is optional.
* Devices: the **cloud game laptop** is required (Xbox Cloud or GeForce NOW in Chrome, `chrome://webrtc-internals`
  open before the game, `/test` in a second visible window, tapped Call), plus at least one other device. TV 1-3, the
  download and the game phone are recommended. Every device that takes part is scored; the result card lists them,
  and a missing device's numbers show "–" and are left out of the rule.
* Numbers: the game's lag (typical and worst moments) and frozen picture from the WebRTC dump; the game phone's lag
  as the player felt it (1 none to 5 unplayable, tapped in the live box during each phase; not blind) and its
  traffic; each TV's speed, TV fairness and the slowest TV; the download's average and its slowest moment.
* During the test the live box shows every device's numbers right now (last ~10 s) next to the charts, and each
  finished phase fills its column in the round card, so the setups can be compared as the test runs.
* After the test, upload the game laptop's dump on the result card itself ("Upload the cloud game laptop's WebRTC
  dump"). Only that laptop has one: YouTube, a phone game app and downloads do not use WebRTC.
* Rule: in n − 1 of n rounds, VeriQoS's cloud game lag is lower than the normal router's and the game phone's
  rating is no worse; the slowest TV keeps 75% and the download never stops.

The REAL runs use the Test page's runner (`veriqos/abtest.py`, `tools/intent_ab.py`). Each run folder
(`~/veriqos-runs/test-eval-t…`) holds `eval.json` next to the usual files, and the Test page's report
(`report.md`) is built as well. One test runs at a time: the Evaluator refuses to start while a `/test` run is going,
and the other way round. LAB tests can also run on the gateway laptop, but not during a REAL test. The lab uses its own
namespaces and leaves the gateway's queues alone.

## What each number is

All numbers are measured. Nothing is estimated.

* LAB numbers come from `run_experiment.py`'s per-packet files, through `make_report.py`'s own functions
  (`python3 veriqos/evaluator.py lab-metrics TEST RUN_DIR` prints them). "Call delay added" is the call's round
  trip minus the line's normal round trip (the lowest 1% in that run, about 20 ms).
* Queue numbers (LAB) are sampled once a second. The line's buffer is the netem backlog × 8 / line speed. The
  router figure is CAKE's own average delay for its worst class; a normal router has no such queue, so it shows "–".
* REAL numbers come from `tools/intent_ab_report.py`. The call device's delay is a browser probe: small HTTPS
  requests to the internet twice a second, which go over TCP and are therefore not in the priority lane. The call's
  own numbers come from the WebRTC dump. Download speeds are as seen by the gateway.

Pass rules (in `veriqos/evaluator.py`, shown on every card):

* LAB: VeriQoS's primary number is better than the normal router's in **every** round, and the guardrail holds.
  The guardrail is that the download keeps at least 80% of the normal router's speed (tests 1 and 2), or that the
  PC's download never stops (test 3).
* REAL: VeriQoS's primary number is better in at least **n − 1 of n** rounds (n ≥ 2, because a real line is noisy),
  and the guardrail holds: download or slowest TV at least 75% of the normal router's. With one round the result
  shows INDICATIVE. Test 3 REAL scores the game's own WebRTC lag, so it shows WAITING FOR THE DUMP until the game
  laptop's dump is uploaded; its guardrails are the slowest TV (75%) and the download never stopping, and a device
  that was not in the test is left out of the rule. Plain CAKE is shown beside both for comparison.

## Limitations

* LAB runs everything on one machine. The line, the devices and the traffic are emulated, so the numbers show
  behaviour, not a home's exact figures. A VM's timers add a few ms of noise: compare setups within a run, not
  against another machine.
* REAL tests ran on our devices, our gateway and one phone line. Another home will give other numbers.
* In REAL test 3 the game phone (e.g. Clash Royale) cannot report its own lag, so its lag is the player's own
  rating (subjective, not blind); the cloud game laptop's lag is measured. Cloud games adapt their picture to the line, so a bad setup can show as lower
  bitrate or frozen picture rather than only as lag.
* The Evaluator's own server (`evaluate.sh`) has no login and runs as root to build the namespaces. Use it on a
  test machine or VM.
