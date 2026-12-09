# Line drops mid-call: VeriQoS vs plain CAKE (real network, emulated line steps)

Written 9 Dec 2026, **before any line-drop data**; revised the same day after an outside review, still before any
data (fairer baselines, excess p95 RTT, windows scored from the step, queue-location evidence). The rule below must
not change after the data is seen.

## Why this test

Every real-network test so far ran on a fixed 10 Mbit/s line. There, plain CAKE at the right speed does almost all
the work (8 Dec: call RTT ~550 -> ~215 ms with CAKE fixed at 8.5; "Prioritise my call" added ~1 ms). A single fixed
rate has to compromise when the line changes: too high and the queue moves into the line when it slows, too low and
the line is wasted when it is fast. This test changes the line in the middle of a real Teams call and compares
VeriQoS with plain CAKE set three ways.

## Step 0: calibrate the plain-CAKE limits (about 9 min, gateway)

`tools/line_calibrate.py --high 8.5,UP` with the call and the download running. It measures the gateway's own
internet probe (it crosses the emulated line, not the home-side CAKE queue) for: off and the typed-in limit on the
10 Mbit/s line; off, each candidate (4.8, 4.5, 4.2, 4.0, 3.5) and the typed-in limit on the 5 Mbit/s line.

- **Selection rule (fixed now):** reference = the typed-in limit's median probe RTT on the 10 line. A candidate passes
  if its p95 on the 5 line is at most reference + 30 ms. **safe-low = the highest passing candidate.**
  **compromise = the mean of typed-in and safe-low** (Test page default).
- The two "off" settings show where the bottleneck queue builds (a large p95 = the emulated line, as intended). This
  replaces an "off" arm in the A/B run.

## Arms (Test page preset **"Line drops mid-call"**, or `tools/intent_ab.py --arms cake,cakemid,cakelow,auto`)

| Arm | Gateway |
|---|---|
| cake | Plain CAKE fixed at the typed-in speed (8.5 down), never adjusted, nothing self-checked |
| cakemid | Plain CAKE fixed at the compromise (mean of typed-in and safe-low) |
| cakelow | Plain CAKE fixed at the calibrated safe-low speed |
| auto | VeriQoS: CAKE + autorate, no priority, no automatic protection |

Automatic protection is switched off live in every arm and put back at the end, so only the speed control differs.
The arms rotate every round (Latin square). Every arm starts from the same state: `POST /experiment` resets the
controller's rate history, and the line is back at 10 Mbit/s before the next phase. The controllers are not told the
step schedule.

## Line steps

In every phase (6 min) the gateway steps the emulated line with `tools/wan_cap.sh rate`:
**10 Mbit/s from 0 s, 5 from 120 s, 10 from 240 s**. Only the line's download speed is emulated (netem on an IFB,
500 packets: about 600 ms of queue at 10 Mbit/s and 1.2 s at 5, serialization estimates); everything else is the
real internet. Packets already queued stay queued when the speed changes. Upload is not stepped; check it has
headroom (upload limit about 70% of the measured uplink, same in all plain-CAKE arms).

**Where the queue is:** during every phase the runner saves `tc -s qdisc show` to `tc_<phase>.txt` every 30 s and
just before each step (netem backlog on `ifbvq0` vs CAKE backlog on the LAN side). Download path:
internet -> wlo1 ingress -> ifbvq0 netem (the emulated line) -> routing -> CAKE on ap0 -> client. The controller's
probes come back through the same netem queue.

## Decision rule (fixed now, before data)

Windows per phase: **before** = after the 45 s settle until the drop; **slow** = from the drop step to the return
step; **after** = from the return step to the phase end. Slow and after are scored **from the step itself**, so a slow
reaction counts. Paired by round.

- **Excess p95 RTT** = the window's p95 call RTT (WebRTC candidate pair) minus the same phase's before-window median.
- **Primary, slow line, auto vs cake:** VeriQoS's excess p95 RTT is **at least 100 ms lower in all rounds but at most
  one** (at least 4 rounds where cake has call data), and its slow-window frozen video is **not more** (median paired
  difference at most +0.2 s). A round with no VeriQoS call data (call dropped or dump missing) counts as failed.
- **Secondary, auto vs cakelow:** bulk goodput (mean Mbit/s over the whole after window) **at least 1.5x in all
  rounds but at most one**, and slow-line excess p95 RTT **at most 30 ms worse** (median paired difference).
- **Compromise (cakemid):** descriptive. If it meets the same targets as VeriQoS, say so.
- **Recovery (descriptive, headline numbers):** seconds from the drop until the call's RTT is back within 100 ms of the
  before median for 10 s; the same for the gateway's probe; seconds from the return until all traffic uses at least
  80% of the line for 5 s. "Never" within the window is shown as such.
- Without the call's WebRTC dump the report falls back to the gateway probe and says it is NOT the call's own RTT;
  that result is descriptive only.
- These are engineering acceptance targets, not established QoE thresholds. Publish every paired difference and the
  number of attempted rounds.

Expected outcome, a **hypothesis, not a result**: plain CAKE at 8.5 on a 5 Mbit/s line pushes the queue into the
emulated buffer, so the call's RTT should rise by hundreds of ms; VeriQoS should be back near its before level within
seconds; safe-low should protect the call but leave about half of the 10 Mbit/s line unused.

## Before the run (gateway)

1. Update to the branch with this test (or `main` once merged) and **restart VeriQoS** (the Test page runs inside it).
2. Check the floor: `effective_min_down_mbit` (run's `config_used.json`, or the "start" line in `decisions.jsonl`)
   must be **below 4**, and `min_down_mbit` at most the safe-low limit, or the Test page clamps that arm.
3. Emulated line on, and a step check:
   ```sh
   sudo tools/wan_cap.sh on 10
   sudo tools/wan_cap.sh rate 5 && sudo tools/wan_cap.sh show    # ifbvq0: netem ... rate 5Mbit limit 500
   sudo tools/wan_cap.sh rate 10
   ```
4. Step 0 calibration (above). Write the chosen safe-low and compromise into the run notes before starting.

## Devices

- **Call laptop:** join Teams (or Meet) **on an idle line**, check it runs over UDP (webrtc-internals: local candidate
  protocol udp, no relayProtocol tcp/tls). Camera on at both ends with **moving video** at the far end (the same
  source every round, e.g. a looping video in front of the camera). Keep `webrtc-internals` open **the whole run**;
  upload the dump on the Test page at the end.
- **Download laptop:** a multi-stream download for the whole run (the Test page's download button).
- **YouTube device:** optional.
- Keep the phone hotspot still. Note any natural dip of the real line; do not drop those rounds silently.

## Run

Test page: preset **Line drops mid-call**, speed limit 8.5 / UP, safe-low from step 0, line steps
`0:10,120:5,240:10`, **5 rounds, 6 minutes per phase, 45 s not scored**: about 2 h. Terminal equivalent:

```sh
python3 tools/intent_ab.py --network linedrop --arms cake,cakemid,cakelow,auto \
  --fixed 8.5,UP --fixed-low LOW,UP --line-steps 0:10,120:5,240:10 \
  --rounds 5 --phase-s 360 --settle-s 45 --line "emulated line stepping 10/5/10 (wan_cap.sh)" \
  --device call=<ip> --device bulk=<ip>
# needs passwordless sudo for tools/wan_cap.sh, or run as root
python3 tools/intent_ab_report.py ~/veriqos-runs/intent-ab-linedrop-*
```

The report adds `report_windows.csv` (one row per line window, plus a recovery row per phase). When the run ends the
line is put back to 10 Mbit/s; turn it off with `sudo tools/wan_cap.sh off`.

**Sensitivity run (if time allows):** repeat 2-3 rounds with a shallower line buffer, `sudo tools/wan_cap.sh on 10
--limit 100` (about 240 ms at 5 Mbit/s). A deep buffer makes a 100 ms win easier; if the result depends on it, say so.

## Limits

- The capacity change is emulated (download only, square steps). A real mobile or FWA line changes less cleanly and
  its upload changes too. Evidence label: "live Teams call over a real mobile internet path with a controlled
  access-rate change".
- Teams adapts its bitrate, so part of a bad line shows up as lower video quality instead of delay; the report keeps
  received bitrate, height and fps next to RTT.
- One home, one call app, same devices as earlier tests, 5 rounds: describe the result, do not generalise.
