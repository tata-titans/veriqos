# Line-recovery fix (12 Dec 2026)

## What went wrong (measured on the gateway, run `test-cg20-5a-20261212-013354`)
Cloud game (Xbox Cloud in Chrome) + 4-stream download on one laptop, emulated line 20 -> 5 -> 20 Mbit/s, VeriQoS
in gateway mode (ICMP speed checker, so no burst server; floor 1 Mbit/s).

- In all 4 VeriQoS phases where the game ran through the drop, the download limit walked down to the
  1 Mbit/s floor in the slow minute and stayed at 1-2 Mbit/s for the whole minute after the line returned to 20.
  Plain CAKE at 17 recovered at once. The game lost 40-70% of its packets in our queue in that minute
  (under 1% with plain CAKE); the download got ~1 Mbit/s instead of ~12.
- Why it walked down: the game kept the line's own buffer full, so no cut lowered the delay. The "useless cuts"
  rule restored only the limit from just before the last few cuts (already low) and cutting resumed 10 s later.
- Why it did not climb back: with no burst server, the only way up was +2-5% probes, and each short delay bump from
  a video burst ("small queue", "probe too fast") undid them. From 1 Mbit/s that cannot reach 20 in a minute.
- What CAKE's counters showed at the same time: 13-15 Mbit/s **arriving** at our queue while we let 1.0-1.2 through,
  and a normal line delay. (CAKE's per-class `sent_bytes` are counted at enqueue, dropped packets included; the
  gateway's `tc` snapshots show 15 Mbit/s of them at a 1.2 Mbit/s limit.)

## What changed (veriqos/controller.py, download only)
1. **Climb back on evidence.** Once a second VeriQoS reads how fast traffic arrives at its download queue. Everything
   arriving there came through the internet line, so it is a lower bound of the line speed. If, two seconds in a row,
   at least 1.3x our limit arrives while the line delay is normal (median rise over 2 s below 6 ms), our limit is the
   bottleneck: jump to 90% of what arrived. The jump is checked like the burst-check jump (a wrong one is cut back by
   the "line slower" rule). Upload is unchanged: there, arrivals are the home's own demand, not line evidence.
2. **Don't strangle when cutting doesn't help.** When the existing rule proves cuts useless (3 cuts in 6 s did not
   lower the delay), the limit is restored to at least 90% of what the line still delivers, and until 30 s after the
   line queue is gone no cut goes below that. The hold follows the arrival rate, so if the line gets slower still, the
   hold falls with it.

Constants: `ARRIVAL_JUMP_RATIO 1.3`, `ARRIVAL_JUMP_TO 0.90`, `ARRIVAL_CLEAR_S 2`, `STUCK_HOLD 0.90`,
`STUCK_MEMORY_S 30`. Cost: one extra `tc -s qdisc` read per second.

## Evidence
- Offline: `tests/test_recovery.py` (7 tests: climbs back from 1 to >= 11 Mbit/s within 3 s despite burst bumps;
  no jump while the line is queued; a normal download is not jumped; the slow phase holds >= 90% of the line instead
  of the floor; the hold expires; the hold follows a slower line; upload unchanged). All 225 tests in the repo pass.
- Lab (`run_experiment.py cloudgame_short`, sandbox VM, 1 run per line; it stops every process after ~45 s, so the
  slow phase is only 8 s): 8 Mbit/s UDP stream that never slows down + 4-stream download on one host,
  line 20 -> 5 -> 20, VeriQoS in gateway mode (`configs/lab-realmode-lowfloor.json`).

| First 6 s after the line came back | Limit (Mbit/s) | Game stream (Mbit/s, loss) | Download (Mbit/s) |
|---|---|---|---|
| Old code, run 1 | 5.2-6.0 | 2.3, 71% | 3.1 |
| Old code, run 2 | 4.0-4.6 | 1.7, 78% | 2.4 |
| Fix, run 1 | 4.5 -> 19.8 | 5.5, 46% | 4.6 |
| Fix, run 2 | 5.6 -> 19.8 | 3.5, 58% | 6.5 |

  In the slow phase every setup had the same ~1.9 s call delay (the line's own buffer, filled by the stream that
  never slows down). The old code's long walk to 1 Mbit/s seen on the gateway needs a long slow minute and is not
  reproduced in 8 s.

## Limits (say these in the deck)
- **During** a line drop, a heavy stream that does not slow down keeps the line's own buffer full. No router-side
  download shaping can fix that delay; this fix only stops VeriQoS making it worse and gets it back up after.
- The arrival rate counts everything leaving through the download queue's interface. On a router where home devices
  talk to each other through that same interface, local traffic would count as "arrived from the line".
- `cake_drop_pct` on the dashboard divides drops by (enqueued + drops), so it under-reports drops (45% shown where ~90%
  were dropped on 12 Dec). Not changed here.
- 2 lab runs per arm and one gateway run: a direction, not a measured win. The gateway rerun decides.
