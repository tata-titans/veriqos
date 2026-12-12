# Two players: cloud game + download on each device (the /cloudgame page)

Written 12 Dec 2026, **rule fixed before any data**. Page: `http://10.42.0.1:8080/cloudgame` (also in the sidebar).

## What the test does
Two devices on VeriQoS-Lab, each doing the same thing: a cloud game in Chrome (Xbox Cloud, WebRTC over UDP) and a
background download that the page starts and stops by itself. YouTube on either device is optional (the player plays
it; the page only notes it). Nothing else on the network.

Every phase the gateway steps the **emulated line 50 → 10 → 50 Mbit/s** (`0:50,60:10,120:50`, 3-minute phases, the
first 45 s not scored). The real line behind it is the phone (measured 241–300 down, 2–3.5 up), so the emulated line
is the bottleneck.

Four setups, hidden from the players, order rotated each round:

| Setup | What the router does |
|---|---|
| No router QoS | CAKE removed (normal queues) |
| Plain CAKE, fixed | CAKE at **42.5 down / 1.5 up**, never adjusted |
| VeriQoS, no priority | CAKE, VeriQoS follows the line (autorate), automatic protection off |
| VeriQoS + automatic protection (ML) | the same + the ML detector puts the games in the priority lane |

"Prioritise my call" is left out: its intent guard switches it off on game traffic (open bug).

**Why these limits.** 42.5 = 85% of the 50 line, the same share as 17 for the 20 line in earlier tests (what a user
would type in). Upload 1.5 = 75% of the phone's lowest measured upload (2.0), so the upload queue forms in CAKE and
not in the phone; the lab check showed two 4-stream downloads still reach ~44 Mbit/s together at 1.5 up. VeriQoS must
match: gateway config `plan_down_mbit` **50** (it starts at 95% = 47.5 and never goes above 49.5), `plan_up_mbit`
**1.6** (starts at 1.52), `min_down_mbit` 1, `min_up_mbit` 0.5, `floor_of_start` 0.05. The page refuses to start if
the plan download speed is not about 50.

**Length.** Xbox ends a session after ~30 min, so one run = 2 rounds x 4 setups x 3 min = 24 min (+30 s warm-up). Do
two runs with a fresh Xbox session each; the report joins runs given together
(`python3 tools/intent_ab_report.py RUN1 RUN2`, section "All 2 runs together").

## What the page checks live
- Each device joins as Player 1 or Player 2; Start works only when both have joined.
- The download runs in a background worker, so it keeps going if the page's window is hidden, and starts/stops with
  the test on its own.
- Every phase start, the gateway checks both players' downloads and pages and logs problems
  (`phase_checks.jsonl`); the page shows them in red on every device as they happen: download not running, page
  hidden, page not sending.
- The page reports every 5 s whether its window is hidden (Chrome slows hidden windows; on 12 Dec the
  webrtc-internals recording stopped while hidden). The report warns about phases with the page hidden >= 10%.
- WebRTC dumps: Chrome keeps only ~16 minutes of stats, so each player saves a dump in the first minute of round 2
  and one at the end. Each upload is kept (`webrtc-p1-<tag>.txt`); the report merges a player's dumps and, per phase,
  uses the stream with the most packets, so overlapping dumps never count twice.

## The rule (fixed 12 Dec 2026, before any data)
- **Primary.** For each VeriQoS setup vs plain CAKE, every (round, player) is one comparison, on that player's game
  WebRTC stats. Better if the game's **RTT while the line is slow** (median from the step down to the step back up) is
  >= 10 ms lower, OR the received video bitrate (scored part of the phase) is >= 15% higher, OR frozen video is >= 1 s
  less, and none of the three is worse by the same margin. **WINS** = better in all player-rounds but at most one,
  with >= 4 player-rounds (one run = 2 rounds x 2 players = 4). LOSES = the mirror. Otherwise NO CLEAR EFFECT.
  (Why the slow window for RTT: over the whole phase the normal-line minutes hide the drop; the lab check below showed
  plain CAKE 394 ms vs VeriQoS 26 ms in the slow minute, but ~22 vs ~24 ms over the whole phase.)
- **Left out:** a player-round where that player's download ran < 80% of the scored time. A disconnect blamed on the
  network is NOT left out. A menu/pause the player noted ("Note a problem" on the page) is left out by hand, with the
  note quoted.
- **Guardrail:** each player's download keeps >= 50% of its plain-CAKE speed (median over rounds).
- **Watch items (not scored):** VeriQoS's limit back to >= 30 Mbit/s within 10 s of the line returning to 50;
  whether the intent guard switches the games' automatic protection off in the slow minute (lane loss); the
  phase-7 "not our queue" autorate stall after a probe coincides with a drop (seen 12 Dec, not fixed here).

## Lab check (EMULATED, 12 Dec 2026)
`sudo tools/cg2_lab_check.sh /tmp/cg2out` (or `tools/userns.sh tools/cg2_lab_check.sh ...`): namespace lab, the
real controller with CAKE, the emulated line on the router's WAN (`wan_cap.sh`), two lab "players"
(`tools/cg2_lab_players.py`) that join, download for real and report like the page, a UDP game-like flow each, one
round of 30 s phases (`0:50,10:10,20:50`). One run, arm64 VM, no real game: plumbing check, not evidence.

| Setup | limit, slow minute | game RTT normal / slow / back |
|---|---|---|
| No router QoS | – | 86 / 527 / 121 ms |
| Plain CAKE 42.5 | 42.5 | 22 / 394 / 22 ms |
| VeriQoS, no priority | 9.1 | 24 / 26 / 22 ms |
| VeriQoS + ML | 8.8 | 23 / 26 / 22 ms |

VeriQoS's limit was back at ~46 after the line returned. The live checks flagged Player 2's hidden page and its
stopped download, and the report left that player-round out. Browser check: three Chrome pages (two players + the
gateway laptop) through a full 8-phase run with a hidden window, a closed and reopened page, dumps and the report,
no page errors.
