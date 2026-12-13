# Our dataset and ML model: how we recorded, labelled, trained and tested

**Short version.** Public traffic datasets are either not licensed for commercial use or not recorded on a gateway
like ours, and none has cloud gaming or YouTube over QUIC from Indian homes. So we recorded our own: **about 15 hours
of labelled traffic in 257 sessions (3-7 Dec 2026)** on our gateway, header fields only. A model trained only on that
data (`veriqos/models/own_gw2.json.gz`), with a 0.90 confidence gate, gave **0 false alarms in 215 streaming, download
and browsing sessions** in session-grouped cross-validation, against 23 for the rules. It is an option beside the
rules, switchable live on the dashboard. All of it was recorded in one home on one mobile line: it has not been tested
in other homes or on other ISPs.

Detailed write-ups: [OWN_DATASET.md](OWN_DATASET.md) (the plan and rules, fixed before any recording) and
[OWN_MODEL.md](OWN_MODEL.md) (every model, every check, every number).

## 1. Why our own data

| Option | Problem |
|---|---|
| VNAT, ISCX VPN 2016, Purdue VCA, UC Davis QUIC, MIRAGE | Non-commercial or no licence stated: fine to read, not to ship a model trained on them to a company |
| CESNET QUIC/TLS sets, VLC Data (CC BY 4.0) | Licence is fine, but recorded at a different vantage point; no gateway view, no cloud gaming |
| **Our own recordings** | Exactly what our detector sees, the apps our homes use, and we own them |

Our early models trained on VNAT + Purdue gave false alarms on our own traffic (YouTube put in the priority lane), and
were removed from the repository for licence reasons. The audit of 20+ public datasets is summarised in
[ml/DATASETS.md](../ml/DATASETS.md).

## 2. How we chose the devices

- **Clients:** the team's own laptops and phones, each used by its owner, who agreed to be recorded: MacBook, a
  Windows laptop, iPhones and an Android phone. Two laptops and three phones at minimum, so no app is learned from one
  device only.
- **Not clients:** the gateway laptop itself and the phone that provides the internet. Their traffic never crosses
  the gateway's home side, so the recorder cannot see it.
- **Devices changed between recording days** (different phones and laptops joined on different days), so the model
  was also scored on devices it had not seen in training.
- **The other end of every call is outside the home network** (on mobile data). If both ends are on the same Wi-Fi,
  the call can go peer to peer locally and never cross the internet side.
- **Only team devices on the network while recording.** The recorder ignores any device that is not in the session.
- For the tests (not the dataset), each device got the role it plays in a real home: a laptop in Chrome or Edge for
  calls and cloud gaming (because Chrome's `webrtc-internals` gives the app's own lag, freezes and bitrate), phones for
  the mobile game, laptops or phones playing 4K YouTube as "TVs", and a laptop or phone for the download.

## 3. How a session is recorded

One device does **one known thing at a time** (a Teams call, a Clash Royale match, a YouTube video, a download), and
we press the button only when it is really running. Because we know which device did what and when, every packet
gets its label from the schedule. Nothing is guessed from content.

Two ways to record, same file format:

1. **Dashboard** (`http://10.42.0.1:8080/dataset`, what we used most): pick the device, start the app, tap the use
   case. It counts down and stops by itself; "Mark bad" or "Delete" fix mistakes.
   ([DASHBOARD_GUIDE.md](DASHBOARD_GUIDE.md#2-dataset-recording-dataset))
2. **Terminal, a planned day** (`ml/record_session.py`, plans in `ml/plans/day*.csv`):

   ```bash
   cp ml/plans/devices.example.csv ~/veriqos-data/devices.csv          # edit: today's device addresses
   sudo python3 ml/record_session.py --config configs/laptop-router.json --plan ml/plans/day1.csv \
        --devices ~/veriqos-data/devices.csv --out ~/veriqos-data/<date>_day1 --wan-note "phone tether"
   ```

**Rules for clean labels:** one activity per device; heavy background apps stopped (photo backup, cloud sync,
updates); no VPN; mobile data off on client phones; a 30 s quiet gap between sessions on a device; anything odd is
marked bad (a missing session is better than a wrong label).

**What we recorded:** video and voice calls (mostly Microsoft Teams, camera on and off, over UDP and, when the network
forced it, relayed over TCP 443), online gaming (Clash Royale on a phone), video and music streaming
(YouTube in Chrome and the app, Reels), downloads and uploads, and browsing (used only to test false alarms, never to
train).

## 4. Privacy

- The capture copies at most **80 bytes per packet** and keeps only time, size, direction, protocol and ports.
  Payload is never read or stored. No DNS names, no SNI.
- The **remote address is replaced by a keyed hash**. The key is random per session and never written down, so the
  files do not say which servers anyone used.
- Feature rows have no addresses at all. Device and app names are only used to keep sessions apart in the splits.
- **Raw recordings never go to GitHub** (`.gitignore` blocks `veriqos-data/`, `*.pcap`, `headers.csv.gz`). They stay
  on the team's laptops. Only the trained model files are in this repository; a model file holds decision trees, no
  traffic.

## 5. From recordings to training rows

```bash
python ml/own_steps.py --rec ~/veriqos-data/2026-12-0* --out features/own_steps_v2 --clean-labels --include-lockbox
```

- The gateway scores **every second** of every flow, so training does too: each 2 s detector step is split into two
  1 s windows, exactly as the live detector sees them (an earlier recipe trained only on "the first second" of a flow
  and caused false alarms between YouTube's video chunks).
- **Clean labels:** a call session labels only its biggest flow (the media) and flows to media/relay ports; a game
  session labels only flows to the game's servers. Background flows of the same device (ads, updates, telemetry) are
  left out. Ports decide the *training label* only; they are never a model input.
- 61 features per window: packet counts and rates each way, size statistics, gaps between packets, burst counts,
  direction changes, idle time, UDP or TCP ([ml/features.py](../ml/features.py)).

## 6. Training

```bash
python ml/own_cv.py --steps features/own_steps_v2 --out results/own_cv_v2 --seeds 4     # CV table
```

- **ExtraTrees**, 100 trees, depth 12, minimum 20 samples per leaf, session-weighted (a long session does not count
  more than a short one). Exported as plain JSON trees and walked in pure Python on the gateway (no scikit-learn on
  the router, about 0.1 ms per window).
- **0.90 confidence gate**: a flow goes to the priority lane only if the model is at least 90% sure, twice in a row.
  Chosen in cross-validation to remove false alarms; stored in the model file.
- We compared several random-forest and ExtraTrees settings, with and without smoothing over time, against the
  rules. The deterministic rules are always the baseline: ML is only an option because it beat them on the checks
  below.

## 7. How we tested it

**Never split windows at random.** All windows of one call look alike, so a random split puts the same call in
training and test and gives a fake high score. Every split here is **by session**.

| Check | How | Result (`own_gw2`) | Rules |
|---|---|---|---|
| A. False alarms: streaming, download or browsing flows ever put in the priority lane | Session-grouped CV, 4 folds × 4 seeds, 257 sessions | **0 of 215, every seed** | 23 of 215 |
| B. Calls over UDP protected for most of the call | same | 56 of 56 | 48 of 56 |
| C. Calls relayed over TCP 443 protected | same | 18 of 19 | 5 of 19 |
| D. Game sessions with a game-server flow protected | same | 40 of 41 | 7 of 41 |
| Held-out time split (TCP call): train on one half of the afternoon, test on the other | 2 splits | 9 of 9 and 8 of 9 calls, 0 false alarms | - |

Before each new model, the sessions it would add were first **scored once as fresh data** by the previous model,
before any training on them (for example, `own_gw` caught 18 of 18 UDP Teams calls but 0 of 18 TCP-relayed ones on
7 Dec; that is why `own_gw2` exists). The earlier model `own_gw` was also scored once on a **lockbox** of 17 sessions
held back from all training: 0 of 18 false alarms, 3 of 3 games, 4 of 5 calls (rules: 2, 0, 3). That lockbox is now
spent and is part of the `own_gw2` training data.

**The ship rule was fixed before recording** ([OWN_DATASET.md](OWN_DATASET.md#training-and-the-ship-rule)):
replace the model file only if it is no worse on A, B and C; make ML the default instead of the rules only if it has
no more false alarms than the rules (and at most 5%), protects at least as many games, and protects at least 95% of
calls, more than the rules. `own_gw2` passes "replace the file". The rules remain the default in the config because
the live gateway checks of a TCP-relayed call are still too few; the dashboard switches to ML in one click.

## 8. On the live network

The detector's job is to decide which flows get the priority lane. Whether that priority **helps** the call or game
is measured separately, in A/B tests on the gateway with the app's own WebRTC statistics as ground truth (call or game
lag, freezes, bitrate). Those tests and their results are in [TESTING.md](TESTING.md) and on the dashboard's "Tests so
far" table.

**Try the model on your own traffic:** `python3 tools/classify_pcap.py capture.pcap` replays a `tcpdump` capture
through the gateway's detector with the rules and with this model ([HOW_TO_USE.md](HOW_TO_USE.md#4-run-our-ml-model-on-your-own-traffic)).

## 9. Limits

- One home, one gateway, one mobile network, four recording days (3-7 Dec 2026). Not yet tested in other homes, on other ISPs or on fixed
  broadband.
- Games = Clash Royale on phones, plus cloud gaming in the live tests. Other games may look different.
- Around 20-60 sessions per class: report counts, not percentages.
- Labels come from the schedule; the clean-label rule reduces but cannot remove mislabelled background flows.
- The 0.90 gate trades speed for safety: a real call can take a few seconds longer to be protected than with a lower
  gate. "Prioritise my call" covers anything the detector misses.
