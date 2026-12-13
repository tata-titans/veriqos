# Update 7 Dec 2026: `own_gw2`, calls relayed over TCP

**Why.** On 7 Dec the A/B run's Teams call could not keep UDP to Microsoft's server and fell back to a TURN relay over
**TCP 443** for the whole call. `own_gw` labelled it a call, but at 0.61 to 0.77, below its 0.90 gate, so it never
protected it. Every training call of `own_gw` carried its media over UDP (see the missed lockbox call below).

**Before (MEASURED, scored once, before any training on them).** `own_gw` replayed through FlowWatch on the 126 new
7 Dec sessions (night run + afternoon run, `ml/own_cv.py --final` with both runs' `dataset_sessions.csv` as the list):

| 7 Dec sessions | own_gw | rules |
|---|---|---|
| Teams calls over UDP 3478 (night), protected most of the call | 18 of 18 | 15 of 18 |
| Teams calls relayed over TCP 443 (afternoon), protected most of the call | **0 of 18** | 5 of 18 |
| Clash Royale battle flows (UDP 9339) protected, share of steps | 97% | 26% |
| Streaming/download flows ever protected | 0 of 85 | 12 of 85 |

**What changed.**
1. **Clean labels** (`ml/own_steps.py --clean-labels`): a recording gives every flow of the device the activity's
   label, so call sessions also taught "call" from the laptop's background QUIC, and game sessions taught "interactive"
   from the phone's ads and updates over HTTPS (some 5 Dec "game" sessions had no game at all). Now a call session
   labels only its biggest flow (the media, also when relayed over TCP) and flows to media/TURN ports; a game session
   only flows to the game's servers (port 9339). Ports decide the training label only; they are still not a feature.
2. **More data**: 3, 4, 5 and 7 Dec, 257 sessions (the 4 Dec lockbox is spent, so it is trained on). The 7 Dec night
   game sessions (Clash of Clans) stay excluded.
3. **Same recipe**: ExtraTrees `et_smooth`, every gateway second, session-weighted, **gate 0.90 unchanged**. One model:
   it already has `proto_udp` as a feature.

**Checks (MEASURED, own data: about 15 hours of labelled traffic, 257 sessions, one home, one mobile line).**

| Check | False alarms (streaming/download/web) | UDP calls | TCP calls | Games (a game-server flow protected most of the session) |
|---|---|---|---|---|
| Session-grouped CV 4 seeds x 4 folds, `own_gw2` recipe | **0 of 215 in every seed** | 56 of 56 | 18 of 19 | 40 of 41 |
| Same CV, rules | 23 of 215 | 48 of 56 | 5 of 19 | 7 of 41 |
| Held-out time split: train without afternoon phases 10-18, test on them | 0 of 22 | - | **9 of 9** | 8 of 8 |
| Held-out time split: train without afternoon phases 1-9, test on them | 0 of 19 | - | **8 of 9** | 8 of 9 |

CV keeps sessions apart, but all 18 TCP calls are one continuous call, so the CV row is optimistic for TCP. The time
split is the harder check (camera on in phases 1-9, mostly off from phase 10, so the traffic differs). The official
"main flow" game number (biggest flow of the session) is lower, 30 of 41, because the biggest game flow is now often
the lobby's TCP 9339 connection, while battles run over small UDP 9339 flows.

**Limits.** Every TCP-relayed call example comes from one laptop, one evening and one Microsoft relay. The real test is
a fresh Teams call over TCP on the gateway (rejoin until `webrtc-internals` shows `relayProtocol: tcp`), with
`own_gw2` loaded. `own_gw.json.gz` stays in the repo unchanged.

**Reproduce.**
```sh
python ml/own_steps.py --rec ~/veriqos-data/2026-12-0* --out features/own_steps_v2 --clean-labels --include-lockbox
python ml/own_cv.py --steps features/own_steps_v2 --out results/own_cv_v2 --seeds 4      # CV table (main-flow numbers)
# config: "detect": {"classifier": "ml", "ml_model": "veriqos/models/own_gw2.json.gz", ...}
```

---

# Own-data traffic model: result and how it was chosen (4 Dec 2026)

**Short version.** A model trained only on our own recordings, on every second the gateway really scores, plus a
confidence gate, removes the false alarms that held back the laptop's v1/v2 models. On the 17 held-out lockbox
sessions (scored once): **no streaming, download or browsing flow got priority (0 of 18, rules 2)**, all 3 games were
protected (rules 0), and 4 of 5 calls were protected for most of the call (rules 3). It passes "replace the ML file".
It does **not yet** pass "make ML the default": that needs 5 of 5 calls, and one Teams call that ran mostly over TCP
was missed. All numbers come from recordings in one home on one mobile line. The devices changed between recording
days, so the model was also scored on devices it had not seen in training.
It has **not yet been tested in other homes or on other ISPs**.

File: `veriqos/models/own_gw.json.gz` (100 trees, 61 features, 250 KB, about 0.1 ms per 1-second window in pure
Python). The VNAT/Purdue-trained `rf_t1.json.gz` (shipped at the time; removed from the repository on 13 Dec for
licence reasons) was unchanged; rules stay the default.

## What was wrong with v1/v2

1. **Train/serve mismatch.** The shipped recipe trains on a few windows per flow ("the first second", plus a few
   restarts). The gateway scores **every** second of a flow. YouTube spends most seconds between video chunks, and those
   seconds never appeared in training, so now and then two of them in a row looked like a call.
2. **One lucky pair is enough.** FlowWatch protects a flow after 2 call/game steps in a row with confidence >= 0.60 and
   keeps it protected. Over a 4-minute stream that is about 120 chances for a false alarm, so a small per-second error
   rate becomes a high per-flow false-alarm rate.

## What changed

| Change | Where | Why |
|---|---|---|
| Train on **every 1 s half of every 2 s step**, computed by the gateway's own code | `ml/own_steps.py` | What the model learns is exactly what the gateway sees, between chunks included |
| Each session weighs the same, each class weighs the same | `ml/own_cv.py` | A 4-minute download has 100x more seconds than a game; one session must not dominate |
| ExtraTrees, leaves >= 20 rows, depth 12 | `ml/own_cv.py` (`et_smooth`) | Smoother probabilities; fewer over-confident votes on rare seconds. Same file format, no gateway change |
| **Confidence gate**: an ML call/game vote counts only at >= 0.90 (rules keep 0.60) | model file `meta.rt_min_conf`, read by `veriqos/flowwatch.py` | Removes the remaining false alarms; calls and games are confident almost every second. Files without the field behave exactly as before |

Not changed: the features (no ports, no addresses, no payload), the 2-step streak, the sticky logic, the rules.

## How it was chosen (no lockbox involved)

`ml/own_cv.py` replays the decisions of FlowWatch step by step for held-out sessions. That copy of the logic is
checked against the real `FlowWatch` replay (`ml/tests/test_own_cv.py`; and on all 94 recorded flows: identical, gate
included). Folds: 4 folds grouped by session and stratified by label, repeated with 8 seeds. 50 training sessions
(16 calls, 9 games, 10 streaming, 9 downloads, 6 browsing), the same cleanup as the laptop (bgmi -> cr, ms-teams ->
teams, reel -> reels; two bad sessions skipped).

| Model (cross-validation, mean of 8 x 4 folds) | A: streaming/bulk/web flows ever protected | B: games protected | C: calls protected most of the call | Median s until a call is protected |
|---|---|---|---|---|
| Rules (deterministic baseline) | 5 of 46 | 0 of 9 | 15 of 16 | 11 |
| v2 recipe on our data only (first-second windows) * | 7.25 of 46 | 9 of 9 | 15 of 16 | 4 |
| Shipped forest settings, every second, no gate | 4.62 of 46 | 9 of 9 | 15.75 of 16 | 4 |
| ExtraTrees, every second, no gate | 3.12 of 46 | 9 of 9 | 15.88 of 16 | 4 |
| Shipped forest settings, every second, gate 0.90 | 0.25 of 46 | 9 of 9 | 15.75 of 16 | 4 |
| **ExtraTrees, every second, gate 0.90 (chosen)** | **0 of 46 (0 in every seed)** | **9 of 9** | **15.75 of 16** | **4** |

\* v2 itself also used VNAT and Purdue rows, which were not available here, so this row is the same recipe on our data
only (4 x 4 folds). Gate sweep for the chosen model: 0.85 gives 0.25 false alarms, 0.90 gives 0, 0.95 gives 0 but starts
losing games (8.5 of 9). 0.90 is the lowest value with no false alarm in any seed.

Leave-one-device-out was also run, but it says little here: all games are on one phone and 12 of 16 calls on the Mac,
so leaving those devices out removes almost all examples of a class.

## Lockbox (17 sessions, scored once, after every choice above was fixed)

Replayed through the real `FlowWatch` (`ml/own_cv.py --final`, which calls `eval_own.py`'s replay and report).

| Model | A: streaming/bulk/web ever protected | B: games protected | C: calls protected most of the call |
|---|---|---|---|
| **Own model + gate (this)** | **0 of 18** | **3 of 3** | **4 of 5** |
| Laptop v1 (same file the laptop scored) | 2 of 18 | 3 of 3 | 5 of 5 |
| Laptop v2 (from the laptop's report) | 3 of 18 | 3 of 3 | 5 of 5 |
| Rules | 2 of 18 | 0 of 3 | 3 of 5 |
| Shipped lab model (`rf_t1`) | 3 of 18 | 1 of 3 | 4 of 5 |

- **Replace the ML file: PASS** (no worse than the shipped file on A, B and C).
- **Make ML the default: NOT YET.** A and B pass; C needs >= 95% (5 of 5) and got 4 of 5.
- The missed call: Teams on the iPhone (`2026-12-04_video_call_iphone_193326`). The call used three connections of
  under a minute each: one UDP (protected 29 of 30 steps) and two TCP/443 ones (not protected; the biggest one counts
  as the main flow). Every training call carried its media over UDP, so a call relayed over TCP is outside what this
  model has seen. "Prioritise my call" (the user intent) covers this case.
- **Trade-off vs v1/v2:** this model gives up that one TCP-relayed call in exchange for 2-3 fewer false alarms.

Honesty notes: the lockbox has now been scored for three candidates (v1, v2, this). The failing apps of v1/v2 were
known before this work started, but nothing here was chosen with lockbox data. Any further model change needs new
recordings to be tested honestly: the demo rehearsal recordings (new sessions) are the natural next test.

## Reproduce (training laptop)

```sh
python ml/own_steps.py --rec ~/veriqos-data/2026-12-0* --lockbox-list ~/veriqos-data/lockbox_selection.csv \
    --out features/own_steps                     # about 20 s; lockbox rows go to separate files
python ml/own_cv.py --steps features/own_steps --out results/own_cv          # CV table above (about 2 min)
python ml/own_cv.py --steps features/own_steps --out results/own_cv --final \
    --rec ~/veriqos-data/2026-12-0* --lockbox-list ~/veriqos-data/lockbox_selection.csv \
    --reference shipped=<previous model file>        # only once per candidate
```

## Use it in the demo

```sh
# config: "detect": {"classifier": "ml", "ml_model": "veriqos/models/own_gw.json.gz", ...}
# or keep "rules" in the config and switch live on the dashboard (POST /classifier {"mode": "ml"})
```
The dashboard's classifier panel shows the gate as `realtime_min_conf: 0.9`, and a flow held back by it is listed as
"confidence 0.xx below 0.90".

## Limits

- One home, one gateway, one mobile network, two days. Devices changed between recordings, but the apps did not:
  games = Clash Royale on one iPhone. Not yet tested in other homes or on other ISPs.
- 5 calls, 3 games and 18 negative flows in the lockbox: report counts, not percentages.
- The old ship check on VNAT/Purdue (`docs/ML_SHIP_RULE.md`) was not run for this file (those datasets were not
  available); that is why it was added beside `rf_t1.json.gz` at the time instead of replacing it. On 13 Dec
  `rf_t1` was removed for licence reasons and `own_gw2` became the default ML file.
