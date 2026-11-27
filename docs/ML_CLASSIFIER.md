# ML traffic classifier (experimental)

VeriQoS has two traffic classifiers. Both read header metadata only: packet time, direction, protocol and IP length. Neither reads payload, and neither uses ports or addresses as features.

| | Rules (default) | ML (experimental) |
|---|---|---|
| Code | `veriqos/classifier.py` `rules_classify()` | `veriqos/ml_classifier.py` |
| Window | 2 s | two 1 s halves of each 2 s step, probabilities averaged |
| Output | interactive / video_call / bulk / unknown | same labels (see mapping below) |
| Needs | Python standard library | Python standard library + `veriqos/models/rf_t1.json.gz` (176 kB) |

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
- **Training data:** trained by `ml/export_model.py` on every 1-second window of the public [VNAT](https://www.ll.mit.edu/r-d/datasets/vpnnonvpn-network-application-traffic-dataset-vnat) dataset (MIT Lincoln Laboratory), both non-VPN and VPN windows (5,622 rows).
- **Storage:** saved as JSON trees, so the gateway walks them in plain Python. There's no pickle and no scikit-learn on the gateway.
- **Parity test:** `tests/test_ml_classifier.py` checks that the plain-Python features and forest reproduce numpy and scikit-learn on 60 stored windows: 40 real VNAT flows and 20 synthetic edge cases. On those windows the largest probability difference was 4e-8 and no label differed.
- **Speed:** about 0.2 ms per 1 s window, features included.

How the same setting scored offline (ml/train.py, 27 Nov 2026, macro-F1; sessions never split between train and test):

| Test | Rules-style hand baseline | Port baseline | This forest |
|---|---|---|---|
| VNAT non-VPN, held-out sessions | 0.600 | 0.699 | 0.923 |
| VNAT non-VPN, 5-fold grouped CV | 0.326 | 0.634 | 0.887 |
| Train non-VPN → test VPN traffic | 0.390 | 0.046 | 0.817 |

The "hand baseline" is the rule baseline in `ml/train.py`, not `rules_classify()`. The two rule sets differ, so these numbers do not compare the ML model with the gateway's rules. The live switch and `make classify` exist for that comparison.

## Limits

- **Calls are barely covered.** VNAT's `call` class has 5 flows from 3 VoIP *audio* sessions (Zoiper). There are **no video calls**, so the model has not been shown to recognise Zoom, Meet or Teams. Of all the classes, `video_call` matters most for VeriQoS, and it is the weakest one in the model.
- **The data is old.** VNAT's apps and protocols are older than current ones. Streaming in VNAT ran over TCP through a proxy, while current YouTube often uses QUIC (UDP).
- **Directions only roughly match.** In VNAT, "up" means the direction of a flow's first packet. On the gateway it means from the home device. These usually agree, because home devices open the connection.
- **Not validated on our traffic.** Keep Rules as the default until the live comparison (and `make classify`) shows ML doing at least as well.

## Retraining with our own data

See `ml/README.md`. In short: record labelled sessions, convert them to feature rows, run `ml/train.py` to compare models, then run `ml/export_model.py` to write a new `veriqos/models/rf_t1.json.gz` and `tests/data/ml_parity.json`. Commit both files together, because the parity test checks that they match.
