# 4-arm test: off / CAKE only / ML detection / Prioritise my call (+ stress setup)

Written 9 Dec 2026, **before any 4-arm data**. The rule below must not change after the data is seen.

## What it answers

One run, four arms, rotated every round (Test page preset **"4-arm"**, or
`tools/intent_ab.py --arms off,auto,ml,prio`):

| Arm | Gateway |
|---|---|
| off | VeriQoS off: CAKE removed, normal queues |
| auto | CAKE at the fixed limit, **no** automatic protection, no priority ("CAKE only") |
| ml | CAKE + automatic protection by the ML classifier (the product's default path) |
| prio | CAKE + "Prioritise my call" for the call device, automatic protection off |

Automatic protection is switched **live** per arm (`POST /classifier {"auto_protect": true|false}`), so the config's
`detect.auto_protect` no longer matters for this test; it is put back as it was when the run ends. The ML model must be
loaded (preflight checks it).

## Decision rule (fixed now, before data)

Same thresholds as docs/IMPACT_TEST_PLAN.md and docs/INTENT_AB_TEST.md: an arm is **better** than another when the
call's own WebRTC RTT is at least 10 ms lower **or** its received video bitrate at least 15% higher, paired by round,
better in at least n-1 rounds, sign-flip p <= 0.10, the other metric not worse; at least 5 rounds with call data.

- **Primary:** ml vs off (VeriQoS as shipped vs a normal router).
- **Secondary, reported with the same rule:** ml vs auto (does detection add over CAKE alone?), prio vs auto (does the
  button add over CAKE alone?), prio vs ml.
- **Detection (ml arm):** call in the priority lane >= 50% of the scored time in >= 5 of 6 ml phases; game likewise;
  0 YouTube / download flows protected (false alarms).
- **Guardrail:** bulk download in ml keeps >= 75% of auto.
- Descriptive only (not part of the rule): freezes, received frame height and fps, the sender's
  `qualityLimitationReason`, blind ratings.

## Stress setup (where priority can matter)

On 8 Dec the call used ~0.3 Mbit/s, far below its fair share, so CAKE alone already served it first. The stress setup
makes the call compete for its own share:

1. **Line:** `sudo tools/wan_cap.sh on 10` (or `on 4` for a crowded line). Test page limits: down = 85% of the cap
   (8.5 or 3.4), up = about 70% of the upload speed a client measures (not 3 by habit).
2. **Call laptop:** Teams in Chrome/Edge, **HD camera on both ends, speaker view** (so the call needs > its share).
   Check the call runs over UDP (webrtc-internals: local candidate protocol udp, no relayProtocol tcp/tls); rejoin on an
   idle line if it is TCP. On the Test page tap **Call**, then **Start download** (the stress button): the call laptop
   itself also downloads all test. Optional upload contention: upload a big file to OneDrive/Drive from the same laptop.
3. **Other devices:** YouTube 4K playing in the foreground; the Download device's 4-stream download; Clash Royale in
   continuous battles (real-time, UDP 9339), not Clash of Clans.
4. Open `chrome://webrtc-internals` **before** joining and keep the tab open the whole run; download the dump before
   hanging up and upload it on the Test page.
5. Blind ratings every phase. (Until 13 Dec 2026 "Also record as dataset" was on here; tests no longer record dataset sessions.)
6. 6 rounds x 4 arms x 3 min = 72 min + 30 s warm-up.

## Very slow line (1 Mbit/s) notes

- The Test page's fixed limit is never set below the config's `min_down_mbit` / `min_up_mbit`: lower them (e.g. 0.5 /
  0.25) in the gateway config before a 0.85 Mbit/s test, and put them back afterwards.
- Lab (docs/SLOWLINE_TEST.md, 9 Dec): a 1 Mbit/s **upload** stays smooth under VeriQoS (call 30 ms, 0% loss vs 5.6 s);
  a 1 Mbit/s **download** with an 8-stream download does not (3.2-3.7 s vs 5.4 s), because download shaping sits
  after the line's own buffer. `wan_cap.sh` caps only the download today.
