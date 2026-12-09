# Line drops mid-call: VeriQoS vs plain CAKE (real network, emulated line steps)

Written 9 Dec 2026, **before any line-drop data**. The rule below must not change after the data is seen.

## Why this test

Every real-network test so far ran on a fixed 10 Mbit/s line. There, plain CAKE at the right speed does almost all
the work (8 Dec: call RTT ~550 -> ~215 ms with CAKE; "Prioritise my call" added ~1 ms). What plain CAKE cannot do is
notice that the line changed. This test makes the line change in the middle of a real Teams call and compares VeriQoS
with the two ways a user would set plain CAKE: the speed they measured once, or a safe low speed.

## Arms (Test page preset **"Line drops mid-call"**, or `tools/intent_ab.py --arms off,cake,cakelow,auto`)

| Arm | Gateway |
|---|---|
| off | No shaping: the emulated line's own 500-packet buffer (normal router) |
| cake | Plain CAKE fixed at the typed-in speed (default 8.5 down), never adjusted, nothing self-checked |
| cakelow | Plain CAKE fixed at a safe low speed (default 4 down), below the slow line |
| auto | VeriQoS: CAKE + autorate, no priority, no automatic protection |

Automatic protection is switched off live in every arm and put back as it was at the end, so only the speed control
differs. The arms rotate every round (Latin square).

## Line steps

In every phase (6 min) the gateway itself steps the emulated line with `tools/wan_cap.sh rate`:
**10 Mbit/s from 0 s, 5 from 120 s, 10 from 240 s** (`--line-steps 0:10,120:5,240:10`). Only the line's download
speed is emulated (netem on an IFB, 500-packet buffer, about 1.2 s when full at 5 Mbit/s); everything else is the
real internet. Packets already queued stay queued when the speed changes, like a real line that slows down.

## Decision rule (fixed now, before data)

Each line window is scored from 15 s after its step ("before" = 15-120 s but never inside the 45 s settle, "slow" =
135-240 s, "after" = 255-360 s). Paired by round.

- **Primary, slow line, auto vs cake:** VeriQoS beats plain CAKE at the typed-in speed if the call's own WebRTC RTT
  (median of the window) is **at least 100 ms lower in all rounds but at most one** (at least 4 rounds with call
  data) **and** frozen video is not worse by more than 0.5 s (median paired difference).
- **Secondary, normal line, auto vs cakelow:** VeriQoS beats safe-low CAKE if the download (bulk device, else all
  traffic) in the before + after windows is **at least 1.5x in all rounds but at most one**, with the call's RTT at
  most 30 ms worse (median paired difference).
- **Recovery (descriptive, headline numbers):** seconds from the drop until the call's RTT is back within 100 ms of
  that phase's before-drop median for 10 s; the same for the gateway's own probe; seconds from the return until all
  traffic uses at least 80% of the line for 5 s. "Never" within the window is shown as such.
- If the call's WebRTC dump is missing, the report falls back to a probe and says it is NOT the call's own RTT; that
  result is descriptive only.

Expected outcome, a **hypothesis, not a result**: plain CAKE at 8.5 on a 5 Mbit/s line pushes the queue into the
emulated buffer, so the call should look like `off`; VeriQoS should be back near its normal RTT within seconds;
safe-low CAKE should protect the call but cap downloads near 4 Mbit/s when the line is 10.

## Before the run (gateway)

1. Update to the branch with this test (or `main` once merged) and **restart VeriQoS** (the Test page runs inside it).
2. Check the floor: `effective_min_down_mbit` in the run's `config_used.json` (or the "start" line in
   `decisions.jsonl`) must be **below 4** so autorate can follow a 5 Mbit/s line, and `min_down_mbit` must be **at most
   4**, or the Test page clamps the safe-low arm to it.
3. Emulated line on, and a step check:
   ```sh
   sudo tools/wan_cap.sh on 10
   sudo tools/wan_cap.sh rate 5 && sudo tools/wan_cap.sh show    # ifbvq0: netem ... rate 5Mbit limit 500
   sudo tools/wan_cap.sh rate 10
   ```
4. Measure the upload once from a client; set the "up" limits to about 70% of it (same value in both plain-CAKE arms).

## Devices

- **Call laptop:** join the Teams (or Meet) call **on an idle line**, check it runs over UDP (webrtc-internals: local
  candidate protocol udp, no relayProtocol tcp/tls), camera on at both ends. Keep `chrome://webrtc-internals` (or
  `edge://webrtc-internals`) open **the whole run**; upload the dump on the Test page at the end.
- **Download laptop:** a multi-stream download for the whole run (the Test page's download button).
- **YouTube device:** a video playing in the foreground (optional but realistic).

## Run

Test page: preset **Line drops mid-call**, speed limit 8.5 / UP, safe-low 4 / UP, line steps `0:10,120:5,240:10`,
**5 rounds, 6 minutes per phase, 45 s not scored**: about 2 h. Terminal equivalent:

```sh
python3 tools/intent_ab.py --network linedrop --arms off,cake,cakelow,auto \
  --fixed 8.5,UP --fixed-low 4,UP --line-steps 0:10,120:5,240:10 \
  --rounds 5 --phase-s 360 --settle-s 45 --line "emulated line stepping 10/5/10 (wan_cap.sh)" \
  --device call=<ip> --device bulk=<ip> --device stream=<ip>
# needs passwordless sudo for tools/wan_cap.sh, or run as root
python3 tools/intent_ab_report.py ~/veriqos-runs/intent-ab-linedrop-*
```

The report adds `report_windows.csv` (one row per line window, plus a recovery row per phase). When the run ends the
line is put back to 10 Mbit/s; turn it off with `sudo tools/wan_cap.sh off`.

## Limits

- The capacity change is emulated (download only, square steps); a real mobile or FWA line changes less cleanly and
  its upload changes too.
- Teams adapts its bitrate, so part of a bad line shows up as lower video quality instead of delay; the report keeps
  received bitrate, height and fps next to RTT.
- One home, one call app, same devices as earlier tests: describe the result, do not generalise.
