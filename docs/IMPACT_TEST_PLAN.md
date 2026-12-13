# Does the classifier's prioritisation actually help? Impact test plan (proposed 4 Dec 2026)

**Two questions, two tests.**
1. **Does it pick the right flows, live?** (decisions) A shadow check on fresh recordings: free, no risk, and it gives
   us the honest test set the spent lockbox no longer is.
2. **Does protecting them make the call and the game better under load, without starving the download?** (QoE) A
   rotated A/B on the gateway, built on the `intent_ab.py` tools and the rule style of `docs/INTENT_AB_TEST.md`.

Fix the rules below **before** any data, as we did for the intent test, and report the result whatever it is.

## What we expect (so nobody is surprised)
- A Meet/Teams call over UDP is protected by the rules too (15 of 16 in cross-validation). So **ML vs rules on the call
  may show NO CLEAR EFFECT**. The call's gain should show in **off vs ML**, and in how fast protection starts (4 s vs 11 s).
- The game is where ML and rules differ: the rules never protected Clash Royale (0 of 9 in CV, 0 of 3 in the lockbox).
- False alarms matter as a guardrail: a YouTube or download flow in the priority lane would hurt the call.

## Precondition (once): CTRL-01 passes
Run `docs/CTRL01_LIVE_TEST.md` run A (idle, 10 min) on today's WAN. Autorate must hold its limit on an idle line, or
every arm below is measured on a collapsed limit.

## Test 1: shadow check on fresh recordings (30-45 min, any time)
While the gateway runs (rules deciding, `auto_protect: false`), record **new** sessions from the Dataset page on the
demo devices, ideally mixed (call during a download, game while YouTube plays):
- 4 calls (Meet and Teams; Mac, iPhone, Jay), 3 games (Clash Royale), 3 YouTube/music, 2 downloads, 2 browsing.

Then on the training laptop, with these recordings only:
```sh
python ml/own_cv.py --steps features/own_steps --out results/fresh_check --final \
    --rec ~/veriqos-data/<new sessions> --lockbox-device mac iphone jay abhijeetsiphone ayush-vivobook nothing-phone-1 \
    --reference shipped=veriqos/models/rf_t1.json.gz
```
(`--lockbox-device` with every alias makes every new session held out: nothing trains on them. `--final` rebuilds
exactly the `own_gw` model from the same training sessions, so the "candidate" row is `own_gw`.) Same three numbers
(A false alarms, B games, C calls) for rules, `rf_t1` and `own_gw`. **This is the number to quote in the deck**, labelled
"new sessions, same devices".

## Test 2: QoE A/B on the gateway (about 60 min per run)

**Arms** (one round = each arm once, 3 min each, order rotated every round, 6 rounds; first 45 s not scored):

| Arm | Gateway | How |
|---|---|---|
| `off` | normal queues, no VeriQoS | `POST /experiment {"mode":"none"}` |
| `rules` | CAKE at a fixed limit + automatic protection, rules decide | `POST /experiment {"mode":"fixed",...}`, `POST /classifier {"mode":"rules"}` |
| `ml` | the same, the own model decides | `POST /classifier {"mode":"ml"}` |

Config: `detect.auto_protect: true`, `detect.ml_model` = `veriqos/models/own_gw.json.gz`. No user intent in any arm.

**Make CAKE the bottleneck** (or priority cannot act): `sudo tools/wan_cap.sh on 10` and a fixed limit of 8.5 Mbit/s
down, about 70% of the measured uplink up (exactly as run A of `INTENT_AB_TEST.md`). Label results "real internet,
EMULATED line cap". Undo with `sudo tools/wan_cap.sh off`.

**Load, all running the whole time:** Meet call on the Mac (other party on mobile data, off VeriQoS-Lab), Clash Royale
on Abhi's iPhone, YouTube 4K on Jay, a 4-stream download on a second laptop (`ab_probe.py --role bulk --download`).

**Measured:**
| What | Tool |
|---|---|
| Call RTT and received video bitrate (primary) | `chrome://webrtc-internals` dump on the Mac (mandatory) + `ab_probe.py --role call` |
| Game: share of the phase its flow was in the priority lane; delay in the priority vs best-effort class | gateway ledger + CAKE per-class `avg_delay_ms` (`qtelemetry.py`, already in `intent_ab.py` samples) |
| Game feel, call feel, YouTube buffering | blind ratings per phase (`observations.csv`) |
| Download speed (guardrail) | `ab_probe.py --role bulk` |
| False alarms | priority ledger: any YouTube/download flow auto-protected in the phase |

**Rule, fixed before data:**
- *ML helps the call* if, `ml` minus `off` paired by round, the call's RTT median falls >= 10 ms or its video bitrate
  rises >= 15%, `ml` is better in >= 5 of 6 rounds, sign-flip p <= 0.10, and the other metric is not worse.
  The same test for `ml` minus `rules` is reported, and may well be NO CLEAR EFFECT (see above).
- *ML helps the game* if the game flow is in the priority lane in >= 5 of 6 `ml` phases and in fewer `rules` phases,
  and its class delay is lower in `ml` than `rules` in >= 5 of 6 rounds.
- *Guardrails:* download keeps >= 75% of its `off` speed (median of per-round ratios); **zero** YouTube/download flows
  auto-protected in `ml` phases; no rollback storm (self-checker rollbacks <= 1 per run).

## Tool support (added 4 Dec 2026)
- `POST /classifier {"mode": ..., "release": true}` takes away every automatic protection and restarts every flow's
  decision, so each arm earns protection on its own (user intents are kept). Without `release` nothing changes.
- `tools/intent_ab.py --arms off,rules,ml` runs the arms; its preflight stops if `auto_protect` is off, if the ML model
  did not load, or if `auto`/`prio` arms are mixed in. Cleanup puts the gateway back on autorate and the rules.
- `tools/intent_ab_report.py` then gives: primary = the call, `ml` vs `off`; secondary = `ml` vs `rules`; the share of
  each phase the game spent in the priority lane per arm; and the false-alarm guardrail (any YouTube/download host
  auto-protected in an `ml` phase = FAIL). CAKE's own per-class delay is in the per-arm table.

## Easiest: run Test 2 from the dashboard's Test page (`http://10.42.0.1:8080/test`)
No terminal on any client and no files to pass around. The gateway runs the same orchestrator and report as the
commands below, and keeps everything of a run in `~/veriqos-runs/test-<network>-<time>/`.

1. **Gateway, once:** start VeriQoS with the capped config below (auto_protect on, `own_gw` loaded) and
   `sudo tools/wan_cap.sh on 10`.
2. **Each test device** opens `/test` and taps what it does. **Call** (Mac): measures delay to the internet and the
   Wi-Fi hop. **Game** (iPhone) / **YouTube** (Jay): a light Wi-Fi hop check. **Download** (second laptop): the page
   itself runs a 4-stream download, so press "Start download". Then start the real activities yourself (the Meet call
   with the other party on mobile data, a Clash Royale match, a 4K video). Keep the tabs open.
3. **Any device:** in "Set up and start", choose the four devices (the dropdowns list what the gateway sees), keep
   8.5 / about 70% of the uplink, 6 rounds of 3 min, then press **Start test**. The preflight refuses to start if
   automatic protection is off, the ML model did not load, or a role is missing.
4. **While it runs**, the page shows only "phase 7 of 18 · round 3 · 1:42 left" and whether each device is still
   measuring. The arms stay hidden, so anyone can rate each phase blind (call quality, freezes, game lag, YouTube).
5. **At the end:** the call runs in Chrome (or Edge) and `chrome://webrtc-internals` was opened in its own tab
   *before* joining. Before hanging up, expand "Create a WebRTC-Internals dump" and click "Download the
   'webrtc-internals dump'" (older Chrome: "Download the PeerConnection updates and stats data"; not the "rtcstats
   dump"; compressed or not both work), and upload it on the page. The report rebuilds with it.
   Then "Download results (.zip)" and `sudo tools/wan_cap.sh off`.

**Also record as dataset (off since 13 Dec 2026: tests no longer record; the Test page hides the box and `POST /abtest/start` records only with `"record": true`).** The gateway records each role's device once per scored phase as an
ordinary dataset session (same format and folder as the Dataset page; label from the role: call, interactive,
streaming, bulk; condition "busy"; device names as on the dashboard). One 6-round run gives 18 sessions per device.
The run folder's `dataset_sessions.csv` lists them (the arm is filled in only when the run is over). Use them in this
order:
1. **Score them once as fresh, held-out data** (this is Test 1, done during Test 2):
   ```sh
   RUN=~/veriqos-runs/<run>; NEW=$(python3 -c "import csv,sys; print(' '.join(sys.argv[2] + '/' + r['recording'] for r in csv.DictReader(open(sys.argv[1])) if r['recording']))" $RUN/dataset_sessions.csv ~/veriqos-data)
   python ml/own_cv.py --steps features/own_steps --out results/fresh_check --final --rec $NEW \
       --lockbox-list $RUN/dataset_sessions.csv --reference shipped=veriqos/models/rf_t1.json.gz
   ```
   (`features/own_steps` must be the steps built before this run, as for `own_gw`: then `--final` rebuilds exactly
   `own_gw`, and it stops if a new session is also in the training data.)
   Label it "new sessions, same devices, recorded under load". The report's "Call/Game in the priority lane" lines
   are the live view of the same question.
2. **Only then** add them to training. After that they are no longer a test set.

**What the test never does** (so the model cannot "know" it is being tested): the classifier only ever sees packets
(size, timing, direction). The roles, phase numbers and device choices on the page are used only for scoring. With
the classifier preset the gateway receives nothing but "switch to off / rules / ml, and drop every automatic
protection so each flow is decided afresh" (`POST /experiment`, `POST /classifier {"release": true}`). No device
address reaches the decision logic, and no `/intent` is sent (`tests/test_abtest.py` checks this). The page's own
probes and download are ordinary traffic: if the model put the download or YouTube in the priority lane, that is
reported as a false alarm and fails the guardrail.

**Why the WebRTC dump is required for this preset:** automatic protection covers the call's own flow (host, protocol,
port), not the page's probe, so the probe measures the best-effort lane next to the call. The call primary for
`rules`/`ml` arms therefore uses the call's own WebRTC RTT and received video bitrate only (rule set 4 Dec 2026, before
any data). Without the dump the primary is reported as NO DATA. For the `"Prioritise my call"` preset (off / auto /
prio) the whole device is prioritised, so the probe can still stand in, as before.

## Commands for Test 2 (the same from a terminal; gateway, after merging and `git pull`)
```sh
cd ~/veriqos
CFG=configs/laptop-router-capped.json
cp configs/laptop-router.json $CFG
python3 - "$CFG" <<'PY'
import json, os, sys
p = sys.argv[1]; c = json.load(open(p))
c["detect"].update(auto_protect=True, classifier="rules",
                   ml_model=os.path.abspath("veriqos/models/own_gw.json.gz"))
json.dump(c, open(p, "w"), indent=1)
PY
sudo ./router/veriqos-router.sh reset $CFG && sudo ./router/veriqos-router.sh start $CFG
sudo tools/wan_cap.sh on 10 && sudo tools/wan_cap.sh show        # ifbvq0: netem ... rate 10Mbit limit 500
# devices on VeriQoS-Lab: start the Meet call (Mac), Clash Royale (iPhone), YouTube 4K (Jay); on the bulk laptop:
#   python3 tools/ab_probe.py --role bulk --download https://proof.ovh.net/files/10Gb.dat
# on the Mac: python3 tools/ab_probe.py --role call   (and save chrome://webrtc-internals at the end)
python3 tools/intent_ab.py --network capped10 --line "emulated 10 Mbit/s down cap (wan_cap.sh)" \
    --arms off,rules,ml --fixed 8.5,<UP> --phase-s 180 --settle-s 45 --rounds 6 \
    --device call=<mac ip> --device game=<iphone ip> --device stream=<jay ip> --device bulk=<laptop ip>
sudo tools/wan_cap.sh off                                       # ALWAYS undo afterwards
python3 tools/intent_ab_report.py ~/veriqos-runs/intent-ab-capped10-*
```
`<UP>` = about 70% of the uplink measured from a client. Fill `observations.csv` blind (phase numbers only).

## Then
If Test 1 and Test 2 both come out well, the deck can say, with each number labelled: picks the right flows on new
sessions (Test 1), and protecting them improves the call by X ms / Y% versus no VeriQoS under an emulated 10 Mbit/s line,
with the download keeping Z% (Test 2). If Test 2 shows no clear effect, that is reported too, with the CAKE-queue
share that explains why.
