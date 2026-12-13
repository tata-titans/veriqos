# ML traffic classifier (experimental)

> **History note (13 Dec 2026).** The VNAT/Purdue-trained model this page talks about (`rf_t1.json.gz`) was removed
> from the repository because those datasets' licences do not allow shipping a model trained on them. The ML
> option now uses `veriqos/models/own_gw2.json.gz`, trained only on our own recordings: see
> [DATASET_AND_MODEL.md](DATASET_AND_MODEL.md). This page is kept as the record of the earlier experiment.

VeriQoS has two traffic classifiers. Both read header metadata only: packet time, direction, protocol and IP length. Neither reads payload, and neither uses ports or addresses as features.

| | Rules (default) | ML (experimental) |
|---|---|---|
| Code | `veriqos/classifier.py` `rules_classify()` | `veriqos/ml_classifier.py` |
| Window | 2 s | two 1 s halves of each 2 s step, probabilities averaged |
| Output | interactive / video_call / bulk / unknown | same labels (see mapping below) |
| Needs | Python standard library | Python standard library + `veriqos/models/own_gw2.json.gz` (410 kB) |

## Switching live

The dashboard's **Traffic classifier** switch (in the control card) selects which classifier decides. You can also use the API:

```sh
curl -s -X POST localhost:8080/classifier -d '{"mode": "ml"}'
curl -s -X POST localhost:8080/classifier -d '{"mode": "rules"}'
```

To start in ML mode, set `"detect": {"classifier": "ml"}` in the site config. The switch is saved in `state_dir/classifier.json`, so it survives a controller restart until the next reboot.

What the switch does:
- **Both classifiers run on every flow** whenever the model file loads. Only the selected one feeds the sticky logic and auto-protect. Each flow in the device view shows `Rules: … · ML: …`, and `◀` marks the one that decides. The control card shows how often the two agreed. Every 2 s window, both answers are also written to `flows.jsonl`, which you can use to compare the two classifiers after a test session.
- **Switching restarts each flow's decision state** (streak, sticky), so the new classifier earns protection on its own. Flows already in the priority lane stay there until they end; the controller only releases flows it no longer sees.
- **Fallback.** A missing or broken model file leaves the detector on Rules and the dashboard shows why. A flow with too few packets in each 1 s half (fewer than 5) uses the Rules answer for that window. If the model raises an error on a flow, that flow uses Rules and the error appears in the status. User corrections still beat both classifiers.

## Label mapping

The model was trained on four classes. They map to the controller's labels as follows:

| Model | Controller | Priority lane? |
|---|---|---|
| call | video_call | yes |
| interactive | interactive | yes |
| streaming | bulk | no (streaming buffers, so it does not need the lane) |
| bulk | bulk | no |

The answer is `unknown` when the merged probability is below 0.60 (`ml_classifier.UNKNOWN_BELOW`), the same as the detector's `RT_MIN_CONF`.

## The model

- **Model:** a random forest with 100 trees, `max_depth` 12, `min_samples_leaf` 2 and `class_weight="balanced_subsample"`, using 61 timing, size and direction features.
- **Training data (since 28 Nov 2026):** trained by `ml/export_model.py` on every 1-second window of two public datasets, with **equal total weight per dataset**:
  - [VNAT](https://www.ll.mit.edu/r-d/datasets/vpnnonvpn-network-application-traffic-dataset-vnat) (MIT Lincoln Laboratory), non-VPN and VPN windows (5,622 rows);
  - [Purdue VCA](https://www.cs.purdue.edu/homes/fahmy/datasets/VCAPurdue/) (PAM 2026): Zoom, Meet, Teams and Webex call media flows plus background TCP downloads (27,117 rows; see below).

  The model's `meta.warning` reads: *"lab-trained (VNAT + Purdue); not yet tested on our gateway; no QUIC video or game traffic in training"*. The previous VNAT-only model is in Git history (commit `f31d616`).
- **Storage:** saved as JSON trees, so the gateway walks them in plain Python. There's no pickle and no scikit-learn on the gateway.
- **Parity test:** `tests/test_ml_classifier.py` checks that the plain-Python features and forest reproduce numpy and scikit-learn on 80 stored windows: 40 real VNAT flows, 20 real Purdue call windows (5 per app) and 20 synthetic edge cases. On those windows the largest probability difference was 3.5e-8 and no label differed.
- **Speed:** median 0.089 ms per 1 s window, features included (p95 0.197 ms; `ml_classifier.Forest` on the training Mac, 28 Nov 2026).

How the earlier VNAT-only setting scored offline (ml/train.py, 27 Nov 2026, macro-F1; sessions never split between train and test):

| Test | Rules-style hand baseline | Port baseline | This forest |
|---|---|---|---|
| VNAT non-VPN, held-out sessions | 0.600 | 0.699 | 0.923 |
| VNAT non-VPN, 5-fold grouped CV | 0.326 | 0.634 | 0.887 |
| Train non-VPN → test VPN traffic | 0.390 | 0.046 | 0.817 |

The "hand baseline" is the rule baseline in `ml/train.py`, not `rules_classify()`. The two rule sets differ, so these numbers do not compare the ML model with the gateway's rules. The live switch and `make classify` exist for that comparison.

## Ship check with the gateway's own logic (28 Nov 2026): all five conditions pass

The 27 Nov rule below ("window-level call precision must not drop") measured the wrong thing. The gateway puts both `video_call` **and** `interactive` in the priority lane, and protects a flow only after 2 confident steps in a row. So the harm to measure is **streaming or download flows ending up protected**. A new rule (`docs/ML_SHIP_RULE.md`) was fixed and published before this check ran. `ml/replay_gateway.py` replays every flow alone through the real `FlowWatch.update`. Both forests are exported to the gateway format and retrained without the test sessions.

| Condition | Current (VNAT only) | Candidate (VNAT + Purdue, equal weight) | Result |
|---|---|---|---|
| **A.** VNAT streaming + download flows ever protected (of 2,123) | 0 (0.0%) | 0 (0.0%) | PASS |
| **B.** VNAT call + interactive flows ever protected (of 829) | 244 (29.4%) | 252 (30.4%) | PASS |
| **C.** Purdue call flows protected ≥ 50% of the call, app held out (of 4,180) | 3,040 (72.7%) | 4,180 (100%) | PASS (≥ 95%) |
| **D.** VNAT macro-F1 per t1 window (3 × 5 grouped CV) | 0.943 | 0.927 (−0.016) | PASS (≤ 0.02) |
| **E.** Parity / file size / time per window | – | 0 label differences on 80 windows (20 Purdue calls) / 287 kB / 0.089 ms median | PASS |

For reference, the gateway rules (`rules_classify`) in the same replay protect 15 VNAT streaming/download flows (0.7%), 61 VNAT call/interactive flows, and 2,551 of 4,180 Purdue calls (61.0%).

- **The 12 wrong "call" windows from 27 Nov:** 9 are RDP-over-VPN windows (interactive, from 3 flows) and 3 are streaming windows (Netflix and Vimeo over VPN, YouTube). In the replay, the 3 RDP flows are protected, which is correct because they are interactive. The 3 streaming flows are **not** protected.
- **Without the UDP shortcut** (`no_proto_strict`: no `proto_udp`, no minimum sizes): A 0 vs 0, B 246 vs 243, C 4,180 of 4,180 (100%), D 0.932 vs 0.947. All still pass, so the candidate does not rely on "UDP = call". The VNAT-only model drops to 2,004 of 4,180 (47.9%) Purdue calls without that shortcut.

## Purdue video calls: first evaluation (27 Nov 2026)

We added the Purdue VCA dataset (Cherian, Prasad, Fahmy, PAM 2026; [page](https://www.cs.purdue.edu/homes/fahmy/datasets/VCAPurdue/); no licence stated, used for research and testing only) to fix the model's weakest class. It has 2,519 lab calls on Zoom, Meet, Teams and Webex under four network conditions. `ml/prepare_purdue.py` converts it:

- **Packets:** the uplink as the client sent it and the downlink before the emulated bottleneck. The after-queue downlink file has timestamp batching that differs by app, so it is not used. `size` in the release is the Ethernet frame length; we use `size − 14` (60-byte padded frames: TCP 40, UDP 46).
- **Labels:** `call` = the client's media flows (UDP, at least 5 packets each way, at least half the call long, at least 20 packets/s). Keepalives, STUN probes, the client's TCP/HTTPS and ICMP are dropped. `bulk` = the background TCP file downloads (at least 500 kB). The constant-rate UDP background matches none of our classes and is dropped.
- **Kept:** 4,180 call flows from 2,420 calls and 417 download flows, giving 26,590 call and 527 bulk one-second windows. 64 calls (Teams, Webex) are skipped because their uplink file is a copy of the downlink file.

Results from `ml/eval_purdue.py` (t1, 61 features, sessions never split, 3 repeats × 5 folds, seed 42):

| | Forest, VNAT only (shipped setting) | Forest, VNAT + Purdue | Same, equal weight per dataset |
|---|---|---|---|
| Purdue call recall (CV) | 0.036 | 1.000 | 1.000 |
| Leave one app out, call recall (Meet / Teams / Webex / Zoom) | – | 0.998 / 1.000 / 1.000 / 0.986 | 0.998 / 0.998 / 1.000 / 0.981 |
| VNAT macro-F1 (CV) | 0.943 | 0.917 | 0.927 |
| VNAT call precision (CV) | 1.000 | 0.817 | 0.863 |
| VNAT non-call windows labelled call (repeat 0) | 0 | 20 | 12 |

Gateway view: the same 2-second steps, with the ML trained only on other sessions. Unknown or too few packets count as wrong.

| On Purdue steps (129,616) | video_call recall | video_call precision |
|---|---|---|
| `rules_classify()` (gateway rules) | 0.428 | 0.986 |
| ML, VNAT only | 0.001 | 0.880 |
| ML, VNAT + Purdue (equal weight) | 0.983 | 1.000 |

**Why it was not shipped on 27 Nov** (superseded by the ship check above). The export rule then was: call recall improves on Purdue and on held-out apps, call precision does not get worse, and VNAT macro-F1 drops by no more than about 0.02. Recall improves a lot, but VNAT call precision gets worse (1.000 → 0.817, or 0.863 with equal weights), so `rf_t1.json.gz` was not replaced.

**Why the Purdue scores are optimistic.** A forest tells VNAT windows from Purdue windows perfectly (AUC 1.000), even within the call class alone (top features: size statistics). Inside Purdue, call vs bulk is also UDP vs TCP. So part of what the combined model learns is "looks like this lab", not only "looks like a video call". Neither dataset has non-call UDP (QUIC video, games), so false alarms on that traffic are untested.

## Limits

- **Calls are barely covered.** VNAT's `call` class has 5 flows from 3 VoIP *audio* sessions (Zoiper). There are **no video calls**, so the shipped model has not been shown to recognise Zoom, Meet or Teams. On Purdue's video calls it finds almost none (call recall 0.019, see above). Of all the classes, `video_call` matters most for VeriQoS, and it is the weakest one in the model.
- **The data is old.** VNAT's apps and protocols are older than current ones. Streaming in VNAT ran over TCP through a proxy, while current YouTube often uses QUIC (UDP).
- **Directions only roughly match.** In VNAT, "up" means the direction of a flow's first packet. On the gateway it means from the home device. These usually agree, because home devices open the connection.
- **Next data needed:** our own recorded calls *and* non-call UDP (YouTube over QUIC, games) from the gateway. Those would test the lab shortcut found above.
- **Lab only.** Every number above is offline, on lab datasets. The model has not run on our gateway yet; `docs/ML_LIVE_TEST.md` is the plan for that.
- **Not validated on our traffic.** Keep Rules as the default until the live comparison (and `make classify`) shows ML doing at least as well.

## Retraining with our own data

See `ml/README.md` and [DATASET_AND_MODEL.md](DATASET_AND_MODEL.md): record labelled sessions on the gateway, build per-second rows with `ml/own_steps.py`, compare candidates with `ml/own_cv.py`, and write the model file with `ml/own_cv.py --final`. After changing features or the exporter, rebuild the parity fixture with `ml/make_parity.py`.
