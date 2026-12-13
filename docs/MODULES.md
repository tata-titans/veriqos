# How VeriQoS works: modules, contracts and states

VeriQoS is a closed control loop around Linux CAKE on the home gateway. CAKE is the engine that schedules every packet.
VeriQoS decides CAKE's speed limits and which traffic gets the priority lane, checks every change, and undoes the
ones that hurt. Every module below has a fixed input, output, failure action and success check.

```
             +-------------------- Verify (self-checker) <--------------------+
             |                                                                 |
 packets --> Observe --> Classify --> Estimate --> Adapt (policy) --> Shape (CAKE + nftables)
 (headers)   flowwatch   classifier   speed        controller         marker, tc
                         ml_classifier checker                                 ^
                                                                               |
                                    Watchdog (separate process) ---------------+  safe fixed limits
```

The controller ticks every **0.2 s**. The speed checker sends **20 probes per second**. The detector decides every
**2 s**. The self-checker watches **5 s** before and after each change.

## Module contracts

| Step | Code | Input | Output | If it fails | Success check |
|---|---|---|---|---|---|
| **Observe** | `veriqos/flowwatch.py` | Packet headers on the WAN side (before our own queue), mapped back to home devices with conntrack; per-flow sizes, gaps, direction | Per-flow statistics every 2 s | No packets or capture error: no new detector decisions; shaping continues | Every active flow appears on the dashboard |
| **Classify** | `veriqos/classifier.py` (rules), `veriqos/ml_classifier.py` + `veriqos/models/` (ML) | Per-flow statistics of each 2 s step (two 1 s windows) | Label (`video_call`, `interactive`, `bulk`, `unknown`) + confidence + reasons | Confidence below the gate (ML 0.90): flow stays in the normal lane. A user correction always wins | No download or streaming flow gets priority (false alarms) |
| **Estimate** | `veriqos/controller.py` (speed checker), `veriqos/probe.py` | One-way delay probes (lab echo server or public ICMP-timestamp servers), bytes per CAKE class, download arrival rate | Current download and upload limit | Probe servers silent: fall back to ping (round trip, only the busier direction may cut). Limit never below the floor | Delay stays low while the line speed changes |
| **Adapt** | `veriqos/controller.py` (policy engine), `veriqos/priority.py` (ledger) | Limits, flow labels, user intent ("Prioritise my call", max 120 min), user corrections | New limit and lane marks, each with a receipt | Error: the watchdog's safe state. Intent expires by itself | Others keep at least 25% of the limit while a priority is on |
| **Shape** | `veriqos/marker.py`, `tc` | Limits and lane marks | CAKE `diffserv4` on upload and download (IFB on the router's WAN side or the LAN egress), nftables marks for IPv4 and IPv6 | A `tc`/`nft` command fails: logged; repeated failure leads to the watchdog's safe state | The queue sits in our router, not in the modem or the line |
| **Verify** | `veriqos/controller.py` (self-checker) | Delay and priority-lane loss in the 5 s before vs after a change | Keep, or roll back to the last good setting, with a receipt | Three rollbacks within 60 s: reject changes for 60 s (safe mode) | A bad change is undone within seconds |
| **Always on** | `veriqos/watchdog.py` | Controller heartbeat (every 0.2 s) | Safe fixed limit (18% of the plan by default), all priority removed | It is the failure path | Safe state within about 2 s of the controller stopping |

## Estimate: how the speed limit follows the line

The aim is to keep CAKE's limit **just under** the line's real speed. Too high, and the queue forms in the
modem or the ISP's buffer, where CAKE cannot help. Too low, and bandwidth is wasted.

| Situation (what the probes and counters show) | What the controller does | Constant |
|---|---|---|
| First 3 s | Learn the normal delay, change nothing | `WARMUP_S 3` |
| Delay ≥ 15 ms above normal and the line is busy (≥ 75% of the limit) | Big queue: cut 10% | `BLOAT_MS 15`, `BACK_OFF 0.90` |
| Delay 6-15 ms above normal | Small queue: cut 3% | `MILD_MS 6`, `BACK_OFF_MILD 0.97` |
| Throughput fell below 85% of its recent peak with a queue (line got slower) | Cut to 80% of what really gets through, at most halving per step, no stacked cuts within 1 s | `STEP_DOWN 0.80`, `SLOWER_MAX_CUT 0.50`, `SLOWER_HOLD_S 1` |
| Line clear (delay within 4 ms of normal) and busy | Probe upward: +5%, doubling after each probe that worked, max +60%; undone within 0.6 s if delay rises | `PROBE_FIRST 0.05`, `PROBE_MAX 0.60` |
| Traffic arrives at the download queue at ≥ 1.3× our limit with normal delay (2 readings) | Our limit is the bottleneck: jump to 90% of the arrival rate | `ARRIVAL_JUMP_RATIO 1.3` |
| 3 cuts within 6 s did not lower the delay | The queue is not ours (for example a flood from the internet): undo the cuts, pause cutting 10 s | `USELESS_CUTS 3` |
| Line quiet for 2 s, ≥ 5 s after the last cut | Climb back 10% per second toward the start limit | `RECOVER_STEP 0.10` |
| Always | Never below 20% of the start limit (or the configured minimum), never above 99% of the plan | `MIN_OF_START 0.20`, `CEILING_FRACTION 0.99` |

Why these rules exist, with the measurements behind each change: [CHANGES.md](../CHANGES.md) (CTRL-01, CTRL-02) and
[LINE_RECOVERY_FIX.md](LINE_RECOVERY_FIX.md).

## Adapt: the priority lane and its guards

- CAKE `diffserv4` has four lanes: Bulk, Best effort, Video, Voice. VeriQoS puts protected traffic in the **Video**
  lane. CAKE gives that lane priority only up to 50% of the line; above that it gets a lower sharing weight, not a hard
  cap. (The Voice lane serves data in small turns, which hurt bursty video calls in our lab.)
- Three ways into the lane, all through the same self-checker:
  1. **Intent**: "Prioritise my call" on the dashboard or `./vq intent <device> <minutes>`. It covers the device's
     real-time (UDP) traffic, lasts 1-120 minutes and expires by itself.
  2. **Auto-protect** (off by default in the config; the dashboard and tests switch it on): the detector protects flows it labels call or game with enough confidence in
     two steps in a row (rules: 0.60; ML: its 0.90 gate). At most 4 flows at once.
  3. **Operator API** (`POST /policy`), used by the tests.
- **Guards** switch the priority off, with a receipt, if:
  - CAKE drops more than 1% of the prioritised traffic within the self-check, or the lane loses more than 2% in two
    5 s checks in a row, or more than 10% once (lane loss in the first 30 s after a "line slower" cut is blamed on
    the line, not the priority);
  - **bulk floor**: everyone else gets less than 25% of the limit for 2 s while they have data waiting
    (at least 2 packets queued for at least 15 ms).

  After a guard fires, automatic priority pauses for 60 s.
- **User correction** (`./vq correct <device or flow> <label>` or the dashboard) is saved and always beats the
  detector.

## Verify: the self-checker

Every policy change goes through **proposed → applied → checked → kept or rolled back**. The checker compares delay in
the 5 s before and after the change, but only when the line was at least half used, because an idle line cannot show
harm. A change is undone if typical delay got more than 5 ms worse (and is above 15 ms), or at once if it is 30 ms
worse for a full second measured after the change. Three rollbacks within 60 s put the controller in safe mode: it
rejects changes for the next 60 s. Every decision is written as a receipt (`decisions.jsonl`, the dashboard's
"Decision receipts", `./vq log`).

## Classify: rules and ML

- **Rules** (`classifier.py`, the default and the baseline): deterministic, explainable scores per 2 s window.
  `interactive` = voice or game (small packets, steady, both ways), `video_call` = UDP media sent in frame bursts at a
  medium rate, `bulk` = downloads, sync and backup (rate-led, large packets). A window whose best score is below 0.70
  is `unknown` instead of being forced into a class. Windows with fewer than 10 packets are not classified.
- **ML** (`ml_classifier.py`): an ExtraTrees model trained only on our own gateway recordings
  (`veriqos/models/own_gw2.json.gz`). It is walked in pure Python on the gateway: no scikit-learn, about 0.1 ms per
  window. A 0.90 confidence gate keeps uncertain flows out of the priority lane. Switch live on the dashboard or with
  `"detect": {"classifier": "ml"}`.
- Neither uses ports, addresses, DNS names or payload to decide. How the model was trained and tested:
  [DATASET_AND_MODEL.md](DATASET_AND_MODEL.md).

## States of the controller

| State | Entered when | Shaping | Priority | Leaves when |
|---|---|---|---|---|
| Warm-up | Start | Start limit (95% of the plan) | None | After 3 s |
| Adaptive | Normal running | Follows the line | Intent / auto / operator, through the self-checker | Safe mode, stop or crash |
| Paused cutting | Cuts proved useless | Held at ≥ 90% of what the line delivers | Unchanged | After 10 s, or 30 s after the line queue is gone |
| Safe mode | 3 rollbacks in 60 s | Last good setting | No new changes | After 60 s |
| Watchdog safe state | No heartbeat for 2 s | Fixed safe limit | All removed | Controller back |
| Stopped (`reset`) | Operator | CAKE and the nft table removed | None | `start` |

## Where it runs

The same code runs in three places; only the config file changes (`veriqos/config.py` lists every key):

| Place | Config | Shaping | Speed checker |
|---|---|---|---|
| Namespace lab | `configs/lab.json` | `tc` u32 filters | Own echo server: exact one-way delays + speed bursts |
| Ubuntu laptop router (our REAL tests) | `configs/laptop-router.json` from `tools/make_laptop_config.py` | nftables marks in the forward path (sees home addresses before NAT) | Public ICMP-timestamp servers |
| OpenWrt router (planned) | `configs/openwrt.example.json` | nftables | ICMP timestamps |

## Files written while running

In `state_dir` (default `/run/veriqos`, cleared at boot) and the run's log folder: `decisions.jsonl` (receipts),
`controller_ticks.jsonl` (limits and delays every tick), `flows.jsonl` (detector steps), `priority_*.json`
(ledger snapshots), `watchdog.jsonl`, `config_used.json`. Optional SQLite history for the dashboard's History panel
(`"history"` in the config). None of these hold payload.
