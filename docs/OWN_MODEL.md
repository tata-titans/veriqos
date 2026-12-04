# Own-data traffic model: result and how it was chosen (4 Dec 2026)

**Short version.** A model trained only on our own recordings, on every second the gateway really scores, plus a
confidence gate, removes the false alarms that held back the laptop's v1/v2 models. On the 17 held-out lockbox
sessions (scored once): **no streaming, download or browsing flow got priority (0 of 18, rules 2)**, all 3 games were
protected (rules 0), and 4 of 5 calls were protected for most of the call (rules 3). It passes "replace the ML file".
It does **not yet** pass "make ML the default": that needs 5 of 5 calls, and one Teams call that ran mostly over TCP
was missed. All numbers come from the **same devices** we will demo on. They are not evidence for other homes.

File: `veriqos/models/own_gw.json.gz` (100 trees, 61 features, 250 KB, about 0.1 ms per 1-second window in pure
Python). The shipped `rf_t1.json.gz` is unchanged; rules stay the default.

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
recordings to be tested honestly: the demo rehearsal recordings (same devices, new sessions) are the natural next test.

## Reproduce (training laptop)

```sh
python ml/own_steps.py --rec ~/veriqos-data/2026-12-0* --lockbox-list ~/veriqos-data/lockbox_selection.csv \
    --out features/own_steps                     # about 20 s; lockbox rows go to separate files
python ml/own_cv.py --steps features/own_steps --out results/own_cv          # CV table above (about 2 min)
python ml/own_cv.py --steps features/own_steps --out results/own_cv --final \
    --rec ~/veriqos-data/2026-12-0* --lockbox-list ~/veriqos-data/lockbox_selection.csv \
    --reference shipped=veriqos/models/rf_t1.json.gz # only once per candidate
```

## Use it in the demo

```sh
# config: "detect": {"classifier": "ml", "ml_model": "/home/vanx/veriqos/veriqos/models/own_gw.json.gz", ...}
# or keep "rules" in the config and switch live on the dashboard (POST /classifier {"mode": "ml"})
```
The dashboard's classifier panel shows the gate as `realtime_min_conf: 0.9`, and a flow held back by it is listed as
"confidence 0.xx below 0.90".

## Limits

- Same devices, same apps, one gateway, one mobile network, two days. Games = Clash Royale on one iPhone.
- 5 calls, 3 games and 18 negative flows in the lockbox: report counts, not percentages.
- The old ship check on VNAT/Purdue (`docs/ML_SHIP_RULE.md`) was not run for this file (those datasets were not
  available); that is why it is added beside `rf_t1.json.gz` instead of replacing it.
