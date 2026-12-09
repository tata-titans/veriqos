# Slow-line test: can VeriQoS follow a line that drops to 1 Mbit/s? (8 Dec 2026)

**Status:** lab only. One run per setting, in the network-namespace lab (real Linux CAKE, EMULATED ISP line: netem, 10 ms
one-way, 1000-packet buffer), in the Ubuntu 22.04 VM on Abhi's Mac. Not evidence for the deck until repeated.

Scenario `slowline` (`run_experiment.py slowline`): plan 10/3 Mbit/s (like the gateway's capped line). Laptop on a
video call (constant 360 kbit/s video down + 20 ms voice probe) and a console playing a game from 0 s; a PC starts an
8-stream download at 5 s; the line drops to **1 / 0.5 Mbit/s at 25 s** and comes back to 10/3 at 55 s.

## Why we ran it

The controller never shapes below `max(min_*_mbit, 20% of the start limit)`: 5 Mbit/s in the lab config, about 3.8 on
the gateway. On a line slower than that, the queue moves back into the ISP box and VeriQoS behaves like a normal router.

## Results (median during the 1 Mbit/s period, 30-55 s)

| Setting | VeriQoS limit | Voice delay | Voice loss | Video loss | Game delay | Download |
|---|---|---|---|---|---|---|
| Normal router (FIFO) | none | 5568 ms | 30% | 35% | 5552 ms | 0.43 |
| VeriQoS, lab floor 5 Mbit/s (old code) | stuck at 5.0 | 5019 ms | 9% | 21% | 4998 ms | 0.40 |
| VeriQoS, floor 0.5 (old code) | **stuck at 4.4** | 4958 ms | 8% | 17% | 4952 ms | 0.38 |
| VeriQoS, floor 0.5 + fix | 0.8 (0.6-0.8) | 4131 ms | 3% | 27% | 4098 ms | 0.33 |
| VeriQoS, floor 0.5 + fix + Prioritise my call | 0.8 (0.6-0.8) | 3607 ms | **0%** | **4%** | 3620 ms | 0.29 |

Before the drop every VeriQoS setting kept the call at ~25 ms (normal router ~1040 ms); after the line came back,
~25 ms again within a few seconds (normal router ~900 ms).

## Findings

1. **The floor catch is real:** with the floor above the line speed, VeriQoS sits at the floor and the call gets ~5 s of
   delay, like the normal router.
2. **Lowering the floor alone does not help (bug, fixed here):** the first "line slower" cut is capped at half
   (8.9 -> 4.4). The follow-up rules then compare traffic with the NEW limit; 1 Mbit/s can never fill 4.4, so nothing
   cut again and the limit stuck at 4.4 for the whole drop. Fix: the burst measured after a cut (already requested to
   check every big cut) keeps cutting toward 80% of the measured line while the queue is still big, at most half per
   step, each step checked again. Lab: 8.6 -> 4.3 -> 2.2 -> 1.1 -> 0.8 in about 4 s. Unit tests: tests/test_slowline.py.
3. **Even with the right limit, download delay stays in seconds on a 1 Mbit/s line.** Download shaping sits AFTER the
   bottleneck: by the time the limit was right (~4 s), the ISP buffer held ~1.5 s of packets, and the 8-stream download
   plus the constant-rate video kept it from draining (delay kept rising ~100 ms/s). This is a known limit of
   download-side shaping, not specific to VeriQoS.
4. **Prioritise my call matters here:** the call wanted more than its fair share (0.43 Mbit/s of a 0.8 limit split
   3 ways), so without priority CAKE dropped its video (27% loss); with priority video loss fell to 4% and voice loss
   to 0. Delay did not improve, because the delay is in the ISP buffer, before VeriQoS.
5. CAKE `ingress` keyword (tried once): worse (video loss 99%, slow recovery). Not adopted.

## Limits of this test

- The lab video is constant-rate UDP. Real Teams / YouTube reduce their bitrate when the line slows, so they would let
  the ISP buffer drain; this test is the worst case. Next: the same drop on the gateway with real apps.
- One run per setting; numbers are descriptive.
- Upload was not stressed (call + game upload ~0.2 Mbit/s on a 0.5 line).

## Gateway advice

The fix is safe to merge (it only acts on a burst measurement that confirms a slower line while the queue is still
big). Lowering the gateway floor (e.g. `min_down_mbit` 0.5, `floor_of_start` 0.05) is needed for lines below ~4 Mbit/s,
but it also lets a wrong reading cut lower; keep the current floor for the demo unless the demo includes a drop
below ~4 Mbit/s, and test it on the gateway first.

Reproduce: `sudo python3 run_experiment.py slowline --quick` (modes fifo, veriqos, veriqos_low, veriqos_intent_low).

## Update 9 Dec: steady 1 Mbit/s line (scenarios `line1`, `line1_up`; 1 run each)

VeriQoS fixed at 0.85 (down) or 0.85 (up) below a 1 Mbit/s emulated line, call + game + 8-stream transfer from 5 s:

| Line | FIFO | VeriQoS | VeriQoS + priority |
|---|---|---|---|
| 1 Mbit/s upload, 8-stream upload | 5594 ms, 16% loss | 30 ms, 0% loss | 30 ms, 0% loss |
| 1 Mbit/s download, 8-stream download | 5376 ms, 12% loss | 3721 ms, 5% loss | 3151 ms, 2.5% loss |

Upload shaping sits before the bottleneck, so VeriQoS fully controls it. Download: same ingress limit as above. In the
download run with priority the bulk-floor guard switched the priority off at 4 s (the call wanted ~half the limit);
the log then shows a "commit" at 6 s, so whether priority was active for the rest of the run is not certain.
