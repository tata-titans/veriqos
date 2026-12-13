# Changes

## Repository clean-up for the judges (13 Dec 2026)

1. **New docs**: `docs/HOW_TO_USE.md`, `docs/MODULES.md` (module contracts, controller rules and states),
   `docs/DASHBOARD_GUIDE.md`, `docs/DATASET_AND_MODEL.md`, `docs/TESTING.md`; README rewritten; `LIMITATIONS.md`,
   `LICENSES.md`, `SETUP_VM.md` (clone from GitHub), `docs/LAPTOP_ROUTER.md` and `ml/README.md` brought up to date.
2. **Licence**: `veriqos/models/rf_t1.json.gz` (trained on VNAT + Purdue VCA, research-use datasets) and the parity
   fixture made of real VNAT packet timings were removed. The default ML file is now `own_gw2.json.gz` (trained only on
   our own recordings; the gateway already used it). The parity test now uses synthetic traffic and a small fixture
   forest (`ml/make_parity.py`) and still checks the pure-Python walker against scikit-learn.
3. **Removed** (not used by code, tests, dashboard or deck): Round 1 lab guide and change note, `slide_graph.py`,
   `tools/ns_forward.py`, `tools/publisher/`, `AGENTS.md`, `NEXT.md`, `docs/TEAM_WORKFLOW.md`.
4. Wording: the dataset was recorded in one home on one mobile line with devices changing between recordings
   (not "same devices"); not yet tested in other homes or ISPs. Personal paths and device names removed from docs.
5. `.gitignore` also blocks `configs/laptop-router-capped.json` (host-specific).
6. **Tester guide** (`docs/HOW_TO_USE.md`): what a tester can reproduce right after cloning, what each part needs,
   and what needs hardware or data. **`docs/ARCHITECTURE_AND_SETUP.md`**: the architecture in plain words, our test
   bench (Linux laptop gateway, phone tether, access point) and how to build one from any hardware. Docs say Linux,
   not Ubuntu, where the distribution does not matter.
7. **`tools/classify_pcap.py`**: runs the rules and the shipped ML model on any pcap/pcapng capture through the
   gateway's own detector code (standard library only); `tests/test_classify_pcap.py`.
8. **README redesigned** as the judges' front page: the Test 2 line-drop result first, every result with its
   label (LIVE/LAB/CODE), comparator and round count, the costs next to the wins, a "What we haven't shown yet"
   list, and charts and photos from our deck in `docs/img/`. `docs/TESTING.md` lists the 13 Dec Test 1 and 2 runs.

## CTRL-02: no stacked cuts, idle recovery, higher floor (5 Dec 2026; offline-tested only)

Why: CTRL-01 run A on the gateway (main 15a2bea, 5 Dec) collapsed at ~1:10 after a few seconds of traffic from one
Wi-Fi client: upload 8.3 -> 4.1 -> 2.1 -> 1.0 -> 0.9 (the minimum) in under 2 s, download 19 -> ~4. It stayed at the
minimum for ~4 minutes and only came back when a large download proved the line was fast.

1. **Pause after a cut** (`SLOWER_HOLD_S` = 1 s): no "line slower" cut within 1 s of any big cut, so the delay can
   show whether the last cut worked. Before, cuts 0.2 s apart stacked.
2. **Busy for a while, not one spike** (`SLOWER_BUSY_TICKS` = 3): the first "line slower" cut needs >= 0.6 s of the
   last 2 s at >= 75% of the limit (was: one 0.2 s tick). A **follow-up** cut within 5 s needs the queue still there
   (delay >= 80% of what it was) with traffic flowing steadily (every tick >= 70% of the best one, all > 1 Mbit/s):
   a slower line carries a steady rate and keeps a queue; a fading burst does neither.
3. **Ping fallback can't cut the wrong direction**: when most speed-checker replies are pings (one round-trip delay
   for both directions), only the busier direction (traffic / limit over the last 1 s) may cut. Echo and timestamp
   baselines are kept apart per reflector, and an echo-only reflector is asked for timestamps again every 60 s.
   Both switches are logged (`probe_fallback`, `probe_timestamps`); `controller_ticks.jsonl` marks `"shared": true`.
4. **Idle recovery**: after 2 s quiet (traffic < 75% of the limit, delay rise < 15 ms) and >= 5 s after the last
   cut, the limit climbs 10% per second back to the start limit (never above it), skipping any second where the
   delay rise is >= 6 ms (an idle mobile line jitters by a few ms; that is not our queue). From the old 0.9 floor
   to 8.55 Mbit/s: ~20 s. Same idea as cake-autorate's decay toward the base rate on low load (1%/s there).
5. **Floor**: the limit never goes below 20% of the start limit, or `min_*_mbit` if that is higher (config key
   `floor_of_start`). Plan 20/9: 3.8 / 1.71 Mbit/s instead of 2.0 / 0.9. Fixed experiments (`/experiment fixed`)
   may still go down to `min_*_mbit`. The controller writes `effective_min_*_mbit` into `config_used.json`.
6. **Live checker**: I1/I2 are judged against the limit at controller start even with `--last-s` (on 5 Dec the
   window began after the crash and I1/I2 wrongly passed); I3 uses `effective_min_*_mbit` when present.
7. Tests: `tests/test_ctrl02.py` replays a reconstruction of the 5 Dec burst (the raw ticks were not available) and
   the stuck-at-minimum state; `tests/test_ctrl01*.py` unchanged and passing.

Trade-off: if the line really got slower and then goes quiet, the limit still climbs back to the start limit, so
the next burst of traffic sees a short queue (about one cut cycle, ~1-2 s) before it is cut again.

## Tools and plan for our own labelled dataset (28 Nov 2026; nothing recorded yet)

1. **`docs/OWN_DATASET.md`**: what to record (calls, games, QUIC video, downloads, browsing, mixed), how much (sessions,
   not hours), clean-label rules, privacy, splits by session/day/device, a lockbox day, and the ship rule for our data,
   fixed before any recording. Four day plans in `ml/plans/`.
2. **`ml/record_session.py`** (gateway): guides a timed plan, writes `activities.csv` (works with `score_live.py`), and
   records header-only packets on the detector's interface, mapped to home devices with the detector's own conntrack
   code. Remote addresses are replaced by a keyed hash; only the plan's devices are kept.
3. **`ml/prepare_own.py`**: recordings to feature rows (same columns as VNAT/Purdue), a separate lockbox file, and a
   label check report. **`ml/eval_own.py`**: replays lockbox flows through `FlowWatch` for rules, shipped file, candidate.
4. `docs/ML_LIVE_TEST.md` no longer suggests `classifier.py capture` on the internet side (no device identity there,
   and home-side directions). `score_live.py` counts `web` flows as false alarms in check A.
5. **Dashboard: Dataset recording page** (`/dataset`, linked from the header next to Queues): live view of
   `record_session.py` (what to start, countdown, quiet gap, next block, packets per device with silent devices
   flagged, finished blocks, progress against the targets). Read-only; the recorder writes
   `<state_dir>/recording.json`, served by `GET /dataset-state` (`veriqos/recordingview.py`), "not responding" after 15 s.
6. **Record from the dashboard** (`veriqos/datarec.py`): pick a device on `/dataset` and click a use case to record a
   session; it stops by itself after the set minutes or on Stop, and can be marked bad later. Packets come from the live
   detector (`FlowWatch.tap`), header fields only, remote addresses keyed-hashed per session. Each session is a
   `prepare_own.py`-compatible folder in `dataset_dir` (new config key; default `~/veriqos-data` of the config's
   owner, files owned by that user), plus one CSV per use case in `by_use_case/`. One session per device at a time,
   30 s quiet gap per device. API: `POST /dataset/start|stop|mark`; `GET /dataset-state` adds `dashboard`.

## Flow labels on screen update every 5 s by majority vote (28 Nov 2026)

1. **Display only.** The detector still classifies every flow every 2 s, and auto-protection, the sticky rule,
   fairness and `flows.jsonl` still use that per-step answer, unchanged.
2. **What changed on screen.** Each flow's label, detected class, score and Rules/ML answers now change once per
   5-second block, aligned to the clock. The answer covering the most seconds of the block wins: each 2-second step
   votes with the seconds it overlaps the block. "unknown" only wins when nothing else was seen. Ties go to the
   higher confidence, then the latest. A user correction shows at once. Until the first block closes, the live
   answer is shown.
3. **Why 5 s and not 3 s.** A 3 s block holds only 1.5 detector steps, so there is almost nothing to vote on. A
   5 s block holds 2.5 steps, and it spans a video player's download-then-pause cycle, so streaming stops
   flickering to download.
4. **New snapshot fields:** `shown_label`, `shown_detected`, `shown_confidence`, `shown_share`, `shown_rules`,
   `shown_ml`, `shown_at`, `display_s`. **New config key:** `detect.display_s` (default 5, allowed 2-60).

## ML option now trained on VNAT + Purdue video calls; Rules stay the default (28 Nov 2026)

1. **New `veriqos/models/rf_t1.json.gz`** (287 kB): the same forest recipe, trained on VNAT + Purdue VCA t1 windows with
   equal weight per dataset. It is only used when the classifier switch is on "ML"; `detect.classifier` still defaults
   to `"rules"`. `meta.warning`: "lab-trained (VNAT + Purdue); not yet tested on our gateway; no QUIC video or game
   traffic in training". The parity file now includes 20 real Purdue call windows.
2. **Ship check** (`docs/ML_SHIP_RULE.md`, fixed before running; `ml/replay_gateway.py`): every flow is replayed through
   `FlowWatch`. VNAT streaming/download flows protected: 0 (was 0). VNAT call/interactive flows protected: 252 (was 244).
   Purdue calls protected for most of the call, with the app held out: 100% (VNAT-only model: 72.7%). VNAT macro-F1 0.927
   (was 0.943). Parity: 0 label differences. 0.089 ms per window.
3. **`docs/ML_LIVE_TEST.md`** + **`ml/score_live.py`**: a 30-minute live test plan, scored from `flows.jsonl` with the same rule.
4. `ml/export_model.py` accepts several `--data` files, `--equal-weight`, `--purdue-zip` (Purdue parity windows) and
   meta text options.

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
