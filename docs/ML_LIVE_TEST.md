# Live test: rules vs ML on our own traffic (plan, not yet run)

**Goal:** about 30 minutes of real traffic through the laptop gateway, to answer the two questions the lab datasets cannot:
1. Does the ML recognise **our** Meet, Zoom and Teams calls?
2. Does it leave **non-call UDP** (YouTube over QUIC, games) and big downloads *out* of the priority lane?

Both classifiers run on every flow and both answers go to `flows.jsonl`, so one session scores both.

## Before you start
- Gateway: the Ubuntu laptop router (`docs/LAPTOP_ROUTER.md`), with `detect.enabled: true` in `configs/laptop-router.json`.
- **Keep the switch on Rules** (`detect.classifier: "rules"`, and the dashboard's *Traffic classifier* on Rules). Rules decide the priority lane during the test. The ML answer is still computed and logged for every flow.
- Check the ML model loaded. The dashboard's control card shows the model file and `trained_on`. Write down which model it is (the commit, or `trained_on`).
- Synchronise clocks: note the gateway's time (`date +%T` on the laptop) and use it for the activity log.
- Give each client a fixed address if you can, and write down which device has which IP (dashboard → devices).
- Start: `sudo ./router/veriqos-router.sh start configs/laptop-router.json`. `flows.jsonl` is written to the controller's log directory (`--logdir`; the router script prints it).

## The session (about 30 minutes)
Do **one activity at a time per device**, and write each one's start and end time (gateway clock, to the second) into `activities.csv` as you go:

```
start,end,device,activity,label
14:02:00,14:06:00,10.42.0.23,meet call camera on,call
```

| # | Activity | Device | Time | `label` |
|---|---|---|---|---|
| 1 | Google Meet call, camera **on** (talk to a second person/device) | laptop A | 4 min | call |
| 2 | Zoom call, camera **off** (audio only) | laptop A | 3 min | call |
| 3 | Teams call with **screen sharing** | laptop A | 3 min | call |
| 4 | YouTube in **Chrome** (QUIC/UDP), 1080p | laptop B | 4 min | streaming |
| 5 | Netflix (browser or app) | laptop B or phone | 3 min | streaming |
| 6 | An online game (any real-time multiplayer) | phone or laptop B | 5 min | interactive |
| 7 | Large download (e.g. an Ubuntu ISO), **with a Meet call running at the same time** on laptop A | laptop B + laptop A | 5 min | download: bulk; call: call (two rows, two devices) |

Notes:
- Leave about 30 s of quiet between activities on the same device, so flows don't mix.
- If something odd happens (the call drops, the video is frozen, a VPN is on), write it down and label that row `skip`.
- Don't use the intent button or `vq correct` during the test: they would override both classifiers.

## Scoring (after the session)
Copy `flows.jsonl` and `activities.csv` to the training laptop, then run:

```sh
python ml/score_live.py --flows flows.jsonl --activities activities.csv --out results/live
```

For each flow and each classifier, `score_live.py` replays the gateway's protection rule from the logged answers. The rule is: `interactive` or `video_call` at confidence ≥ 0.60 in 2 steps in a row, then kept until 5 confident bulk steps in a row. It then reports the same checks as the ship rule (`docs/ML_SHIP_RULE.md`):

- **A.** Streaming + download flows ever protected. Lower is better; any is a false alarm.
- **B.** Call + game flows ever protected. Higher is better.
- **C.** Call media flows protected in at least 50% of their steps.

Each flow gets the label of the activity whose device and time window hold most of its steps. Only the biggest flow of each call is counted as its media flow. A call's other flows (signalling, DNS) are listed as "call device, minor flow" and left out of B and C.

**How to read it.** The ML is ready to become the default only if it beats the rules on C and does no worse on A. Even one YouTube or game flow in the priority lane is worth looking at (`flows.jsonl` shows the per-step probabilities).

## Turning the recording into training data
The live test also gives us labelled data of our own:
1. Also record packet headers during the session: `sudo python3 veriqos/classifier.py capture --dev <wan dev> --duration 1800 --out live_headers.csv`. Headers only, no payload. This uses the same fields the detector uses.
2. Label flows by device and time from `activities.csv`, convert them with `features.segment_rows()` (session id = `live:<date>:<activity>`), and add them to the VNAT and Purdue rows (see `ml/README.md`).
3. Rerun `ml/eval_purdue.py` and `ml/replay_gateway.py`. Live sessions are few, so report them per session, never pooled with lab windows only.

Keep the recordings out of Git, like all other data.
