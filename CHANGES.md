# Changes

## Purdue VCA video calls: converter and evaluation, shipped model unchanged (27 Nov 2026)

1. **`ml/prepare_purdue.py`** converts the Purdue VCA dataset (PAM 2026; Zoom, Meet, Teams, Webex) into the same
   feature rows as VNAT. It reads the CSV release in place from the zip, converts Ethernet frame length to IP length,
   sets direction relative to the call client, labels media flows `call` and background TCP downloads `bulk`, and
   skips and counts broken sessions (64 calls have no uplink capture). 26 pytest tests in `ml/tests/test_prepare_purdue.py`.
2. **`ml/eval_purdue.py`** + **`ml/gateway_windows.py`**: combined VNAT + Purdue evaluation (repeated grouped CV,
   leave one app out, false alarms, dataset-shortcut check, calibration, class balance) and a gateway-view
   comparison that replays every labelled flow through `rules_classify()` and the ML switch on the same 2-second steps.
3. **Result: not exported.** Adding Purdue lifts call recall on Purdue from 0.019 to about 1.0 (also on a held-out app),
   but on VNAT the forest's call precision falls from 1.000 to 0.817 (0.863 with equal dataset weights), which fails
   the export rule. `veriqos/models/rf_t1.json.gz` is unchanged. Numbers and limits: `docs/ML_CLASSIFIER.md`.

## Experimental ML classifier (27 Nov 2026)

1. **Second classifier** (`veriqos/ml_classifier.py`): a 100-tree random forest trained on 1-second windows of
   the VNAT dataset, stored as JSON (`veriqos/models/rf_t1.json.gz`, 176 kB) and walked in plain Python. There is
   no scikit-learn or pickle on the gateway. A parity test shows it reproduces scikit-learn on 60 stored windows.
2. **Live switch**: the dashboard's *Traffic classifier* control, or `POST /classifier {"mode": "rules"|"ml"}`,
   or `detect.classifier` in the config. Rules stay the default. When the model loads, both classifiers run on
   every flow; the device view shows both answers, the control card shows how often they agree, and
   `flows.jsonl` logs both. Missing model, too few packets or a model error all fall back to the rules.
3. **Training scripts** in `ml/` (feature extraction, VNAT preparation, model comparison, export).
4. **Limit**: the model's call class has only 3 VoIP audio sessions and no video calls. It is not validated on
   our traffic. Details: `docs/ML_CLASSIFIER.md`.

## Round 2 build (25 Nov 2026), on top of lab v6

The speed-control logic (jobs 1, 2, 4) is unchanged from v6, which produced the measured
household_v7 results. Everything below is new.

1. **One config file per site** (`veriqos/config.py`, `configs/`): interfaces, home address ranges,
   speed checker, marking method, safe limits. The same code runs in the lab, on a laptop router and on
   OpenWrt. `--plan-down/--plan-up` still work.
2. **Real-router speed checker**: ICMP timestamp requests to public servers; per-server "normal" delay
   so clock differences cancel; plain ping fallback. Lab test `realmode`.
3. **nftables marking** (`veriqos/marker.py`): sees home addresses before NAT, both directions, IPv4 + IPv6.
   tc marking kept for the lab (same filters as v6).
4. **Live detector wired into the controller** (`veriqos/flowwatch.py`): labels + confidence + reasons per
   flow every 2 s; `vq flows`; `vq correct` (saved, always wins); optional auto-protect through the
   self-checker; flows log `flows.jsonl`.
   - Found in testing: a call that starts on a busy line was not recognised when listening on the home
     side (0/21 windows), but was on the internet side (21/21), because our own fair queue spreads out
     the video frames. The detector now listens on the internet side and maps NAT'd flows back to home
     devices with conntrack.
   - Verdicts are "sticky": a flow seen as a call stays a call unless 5 confident bulk windows in a row.
5. **Bulk floor guard**: with any priority on, everyone else must keep >= 25% of the limit while they
   have data waiting, measured from CAKE's per-lane counters; otherwise priority off + receipt.
6. **Fail-safe watchdog** (`veriqos/watchdog.py`): heartbeat 5x/s; silent > 2 s -> safe fixed limit
   (lower of last limit and 18% of plan) and priorities removed; receipt when the controller is back.
7. **New tests**: `detect`, `detect_late`, `crash`, `drop6` (IPv6), `h2h` (cake-autorate), `realmode`.
8. **Real router script** `router/veriqos-router.sh` (start / stop / status / check-reflectors).
9. `Makefile`, unit tests (`tests/`), `SETUP_VM.md`, `PORTING.md`, `LIMITATIONS.md`, `LICENSES.md`.
10. Removed the `spike` test (it needed a copy of the v5 controller).
