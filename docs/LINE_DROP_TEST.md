# Line drops mid-call: VeriQoS vs plain CAKE (real network, emulated line steps)

Written 9 Dec 2026, **before any line-drop data**; revised the same day after an outside review, still before any
data (fairer baselines, excess p95 RTT, windows scored from the step, queue-location evidence); revised again the
same evening, still before any data: the line steps **20 -> 3 -> 20 Mbit/s** (a bigger drop, decided by the team),
a **hotspot-dip discard rule**, a start check of VeriQoS's lowest limit, five setups (adds no router QoS and
VeriQoS + Prioritise my call, drops the compromise from the default) and a **50-minute run** (4 rounds of 2.5-minute
phases). The rule below must not change after the
data is seen.

## Why this test

Every real-network test so far ran on a fixed 10 Mbit/s line. There, plain CAKE at the right speed does almost all
the work (8 Dec: call RTT ~550 -> ~215 ms with CAKE fixed at 8.5; "Prioritise my call" added ~1 ms). A single fixed
rate has to compromise when the line changes: too high and the queue moves into the line when it slows, too low and
the line is wasted when it is fast. This test changes the line in the middle of a real Teams call and compares
VeriQoS with plain CAKE set three ways.

## Step 0: calibrate the plain-CAKE limits (about 9 min, gateway)

`tools/line_calibrate.py` (defaults: `--high 17,3 --line-high 20 --line-low 3`) with the call and the download
running (about 5 min: 7 settings x 45 s). It measures the gateway's own internet probe (it crosses the emulated
line, not the home-side CAKE queue) for: off and the typed-in limit on the 20 Mbit/s line; off, each candidate (2.7,
2.5, 2.2) and the typed-in limit on the 3 Mbit/s line. It refuses to start if a candidate is below the config's `min_down_mbit` (the gateway
would silently raise it).

- **Selection rule (fixed now):** reference = the typed-in limit's median probe RTT on the 20 line. A candidate passes
  if its p95 on the 3 line is at most reference + 30 ms. **safe-low = the highest passing candidate.**
  **compromise = the mean of typed-in and safe-low** (Test page default).
- The two "off" settings show where the bottleneck queue builds (a large p95 = the emulated line, as intended). This
  replaces an "off" arm in the A/B run.

## Arms (Test page preset **"Line drops mid-call"**, or `tools/intent_ab.py --arms off,cake,cakelow,auto,prio`)

| Arm | Gateway |
|---|---|
| off | No router QoS: no shaping at all (descriptive) |
| cake | Plain CAKE fixed at the typed-in speed (17 down = 85% of the 20 line), never adjusted, nothing self-checked |
| cakemid | Plain CAKE fixed at the compromise (mean of typed-in and safe-low); not in the default preset |
| cakelow | Plain CAKE fixed at the calibrated safe-low speed |
| auto | VeriQoS: CAKE + autorate, no priority, no automatic protection |
| prio | VeriQoS + "Prioritise my call" on the call device (descriptive: prio minus auto) |

Automatic protection is switched off live in every arm and put back at the end, so only the speed control differs.
The arms rotate every round (Latin square). Every arm starts from the same state: `POST /experiment` resets the
controller's rate history, and the line is back at 20 Mbit/s before the next phase. The controllers are not told the
step schedule.

## Line steps

In every phase (2.5 min) the gateway steps the emulated line with `tools/wan_cap.sh rate`:
**20 Mbit/s from 0 s, 3 from 60 s, 20 from 120 s**. Only the line's download speed is emulated (netem on an IFB,
500 packets: about 300 ms of queue at 20 Mbit/s and 2 s at 3, serialization estimates); everything else is the
real internet. The real hotspot must stay well above 20: run 3-5 speed tests through the gateway with VeriQoS off
first; if the lowest is under 25, use `0:10,60:3,120:10` with typed-in 8.5 instead (and `--line-high 10 --high 8.5,3`
in step 0). Packets already queued stay queued when the speed changes. Upload is not stepped; check it has
headroom (upload limit about 70% of the measured uplink, same in all plain-CAKE arms).

**Where the queue is:** during every phase the runner saves `tc -s qdisc show` to `tc_<phase>.txt` every 30 s and
just before each step (netem backlog on `ifbvq0` vs CAKE backlog on the LAN side), and the netem backlog alone once
a second to `lineq_<phase>.jsonl`. Download path:
internet -> wlo1 ingress -> ifbvq0 netem (the emulated line) -> routing -> CAKE on ap0 -> client. The controller's
probes come back through the same netem queue.

## Decision rule (fixed now, before data)

Windows per phase: **before** = after the 30 s settle until the drop (30 s); **slow** = from the drop step to the return
step; **after** = from the return step to the phase end. Slow and after are scored **from the step itself**, so a slow
reaction counts. Paired by round.

- **Excess p95 RTT** = the window's p95 call RTT (WebRTC candidate pair) minus the same phase's before-window median.
- **Primary, slow line, auto vs cake:** VeriQoS's excess p95 RTT is **at least 100 ms lower in all rounds but at most
  one** (at least 4 rounds where cake has call data), and its slow-window frozen video is **not more** (median paired
  difference at most +0.2 s). A round with no VeriQoS call data (call dropped or dump missing) counts as failed.
- **Secondary, auto vs cakelow:** bulk goodput (mean Mbit/s over the whole after window) **at least 1.5x in all
  rounds but at most one**, and slow-line excess p95 RTT **at most 30 ms worse** (median paired difference).
- **Compromise (cakemid), no router QoS (off), VeriQoS + priority (prio):** descriptive. Report prio minus auto
  and auto minus off per round.
- With 4 rounds every round must count: if the hotspot-dip rule leaves one out, the result is "too few rounds,
  describe only".
- **Recovery (descriptive, headline numbers):** seconds from the drop until the call's RTT is back within 100 ms of the
  before median for 10 s; the same for the gateway's probe; seconds from the return until all traffic uses at least
  80% of the line for 5 s. "Never" within the window is shown as such.
- **Hotspot-dip discard:** a second is "outside" when the gateway's own probe RTT is at least 100 ms above the run's
  before-drop median while the emulated line's queue and every CAKE queue each hold under 20 ms. Then the delay sat
  in the real hotspot or ISP, which no arm controls. A phase with outside seconds >= max(6, 10% of its scored
  seconds) is spoiled, and **its whole round is left out** of the rule above; the report lists every round left out
  and every phase that could not be checked (no `lineq` file).
- Without the call's WebRTC dump the report falls back to the gateway probe and says it is NOT the call's own RTT;
  that result is descriptive only.
- These are engineering acceptance targets, not established QoE thresholds. Publish every paired difference and the
  number of attempted rounds.

Expected outcome, a **hypothesis, not a result**: plain CAKE at 17 on a 3 Mbit/s line pushes the queue into the
emulated buffer, so the call's RTT should rise by up to ~2 s; VeriQoS should be back near its before level within
seconds; safe-low (~2.5) should protect the call but leave about 85% of the 20 Mbit/s line unused. At 3 Mbit/s the
call itself needs about half the line, so Teams may also lower its video quality in every arm.

## Before the run (gateway)

1. Update to the branch with this test (or `main` once merged) and **restart VeriQoS** (the Test page runs inside it).
2. **Lower VeriQoS's lowest limit** in the gateway config used for this run (e.g. `configs/laptop-router-capped.json`):
   `"plan_down_mbit": 20`, `"min_down_mbit": 1`, `"floor_of_start": 0.05`, then restart VeriQoS. Its floor is the
   higher of `min_down_mbit` and `floor_of_start` x the start limit, so the old 20% gave ~3.8 and VeriQoS could not
   go below that on a 3 Mbit/s line. The Test page and `intent_ab.py` now refuse to start if the floor is above
   90% of the slow line, or if a plain-CAKE limit is below `min_down_mbit`. Put the old values back after the test.
3. Emulated line on, and a 2-minute step check by hand (the speed change has never run on the gateway before):
   ```sh
   sudo tools/wan_cap.sh on 20
   sudo tools/wan_cap.sh rate 3 && sudo tools/wan_cap.sh show    # ifbvq0: netem ... rate 3Mbit limit 500
   sudo tools/wan_cap.sh rate 20 && sudo tools/wan_cap.sh show   # ... rate 20Mbit
   ```
   Also check the dashboard runs as root (`ps -o user,cmd -C python3 | grep controller` shows `root`), so it can
   step the line itself.
4. Step 0 calibration (above). Write the chosen safe-low and compromise into the run notes before starting.

## Devices

- **Call laptop:** join Teams (or Meet) **on an idle line**, check it runs over UDP (webrtc-internals: local candidate
  protocol udp, no relayProtocol tcp/tls). Camera on at both ends with **moving video** at the far end (the same
  source every round, e.g. a looping video in front of the camera). Keep `webrtc-internals` open **the whole run**;
  upload the dump on the Test page at the end.
- **Download laptop:** a multi-stream download for the whole run (the Test page's download button).
- **YouTube device:** optional.
- Keep the phone hotspot still, plugged in, set to 5G On, hotspot "Maximise Compatibility" off. The hotspot-dip rule
  decides which rounds are left out; do not drop rounds by hand.

## Run

Test page: preset **Line drops mid-call** (it fills in speed limit 17, safe-low 2.5, line steps `0:20,60:3,120:20`,
**4 rounds, 2.5 minutes per phase, 30 s not scored**; put in the safe-low from step 0): 4 x 5 x 2.5 = **50 min**,
plus about 5 min for step 0. Terminal equivalent:

```sh
python3 tools/intent_ab.py --network linedrop --arms off,cake,cakelow,auto,prio \
  --fixed 17,UP --fixed-low LOW,UP --line-steps 0:20,60:3,120:20 \
  --rounds 4 --phase-s 150 --settle-s 30 --line "emulated line stepping 20/3/20 (wan_cap.sh)" \
  --device call=<ip> --device bulk=<ip> --prioritise call
# needs passwordless sudo for tools/wan_cap.sh, or run as root
python3 tools/intent_ab_report.py ~/veriqos-runs/intent-ab-linedrop-*
```

The report adds `report_windows.csv` (one row per line window, plus a recovery row per phase). When the run ends the
line is put back to 20 Mbit/s; turn it off with `sudo tools/wan_cap.sh off`.

**Sensitivity run (if time allows):** repeat 2-3 rounds with a shallower line buffer, `sudo tools/wan_cap.sh on 20
--limit 100` (about 400 ms at 3 Mbit/s). A deep buffer makes a 100 ms win easier; if the result depends on it, say so.

## Limits

- The capacity change is emulated (download only, square steps). A real mobile or FWA line changes less cleanly and
  its upload changes too. Evidence label: "live Teams call over a real mobile internet path with a controlled
  access-rate change".
- Teams adapts its bitrate, so part of a bad line shows up as lower video quality instead of delay; the report keeps
  received bitrate, height and fps next to RTT.
- One home, one call app, same devices as earlier tests, 4 short rounds: describe the result, do not generalise.
- Short windows (30 s before, 60 s slow, 30 s after): enough to see the drop and the recovery, not long-term behaviour.
