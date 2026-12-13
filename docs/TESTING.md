# How we tested VeriQoS

Three levels, from cheapest to most realistic. Every result says which level it comes from.

| Level | What | Where | Ground truth |
|---|---|---|---|
| **Offline** | 270+ unit and replay tests; recorded traffic replayed through the classifier | any machine, `make test` | Recorded logs, fixed fixtures |
| **LAB** (EMULATED) | Scripted traffic through a namespace lab: home, router, ISP line (netem: 10 ms each way, 1000-packet buffer), internet server | any Ubuntu machine or VM, `run_experiment.py` or the Evaluator | Per-packet one-way delay of a call-like probe, iperf3 throughput, CAKE counters |
| **REAL** | Real phones and laptops on our gateway's Wi-Fi, real apps, real mobile internet | our Linux gateway | The app's own WebRTC statistics (call or game lag, freezes, bitrate) from `chrome://webrtc-internals`, plus the gateway's counters |

## Rules we kept for every test

1. **The pass rule is written down before the run**, in the test's doc and in the code (`veriqos/evaluator.py`,
   `tools/intent_ab_report.py`). It is not changed after seeing the data. If a run cannot meet the rule's minimum
   (too few rounds, a device dropped), the verdict is "no verdict", not a pass.
2. **Compare against the normal router** (VeriQoS off: the default FIFO queue that fills the modem's buffer) and,
   where it matters, against **plain CAKE at a fixed speed**, the strongest simple alternative.
3. **Same devices, same timeline, rotated order.** Each round runs every setup once; the order rotates so no setup
   always gets the mobile line's good minutes. The first 30-45 s after each switch are not scored.
4. **A guardrail for the download.** A setup that "wins" by starving the download does not win: downloads must keep a
   set share (75-80%) of what they got with the comparison setup.
5. **Report failures.** Runs that failed, were inconclusive or found a bug stay in the "Tests so far" table
   (`veriqos/test_history.json`), with what went wrong.
6. **One-run numbers are examples**, not evidence. LAB evidence uses `--repeats 3` or more; deck numbers state the
   run count.

## Offline

```bash
make test                                 # 270+ tests, ~5 min, no sudo
python3 -m pytest ml/tests                # ML scripts (needs ml/requirements-ml.txt)
```

They cover the speed controller (including replays of real gateway incidents: CTRL-01, CTRL-02, the 12 Dec line
recovery), the self-checker and guards, priority marking for IPv4 and IPv6, the classifiers, the tree walker vs the
exported model, the dashboard APIs, the A/B and Evaluator reports and their pass rules. GitHub Actions runs them on
every push (`.github/workflows/offline.yml`).

## LAB

`lab.sh` builds a pretend home network out of network namespaces joined by virtual cables: `vq-home` (call laptop
and download PC), `vq-rtr` (the home router, where CAKE and VeriQoS run), `vq-wan` (the emulated ISP line) and `vq-srv`
(the internet server). `run_experiment.py <scenario>` runs each setup on a freshly built lab with the same timeline, and
`make_report.py` turns the raw files into `summary.md`, `summary.csv` (median, quartiles, min, max) and a graph.

| Scenario | What happens | Setups compared |
|---|---|---|
| `call_dl` | Brief test 1: call + video, an 8-stream download starts at 10 s | normal router (`fifo`), `cake_static`, `veriqos` |
| `drop` | Brief test 2: line 100 → 20 Mbit/s at 30 s, back at 60 s, call + download | `fifo`, `cake_static`, `cake_low`, `veriqos` |
| `household` | Brief test 3: call, game, 3 TVs, PC download, line 100 → 20 → 100 | normal router (`fifo`), CAKE fixed at 95% of the plan (`cake_static`), CAKE fixed at 18% (`cake_low`), `veriqos` |
| `rollback` | A bad setting is pushed; does the self-checker undo it? | VeriQoS |
| `intent`, `detect`, `detect_late` | "Prioritise my call"; the detector finds the call (also when it starts on a busy line) | VeriQoS with and without |
| `crash` | The controller is killed; does the watchdog reach the safe state? | VeriQoS |
| `drop6` | The line drop over IPv6 | normal router, VeriQoS |
| `realmode` | Gateway mode: ICMP speed checker instead of the lab's echo server | VeriQoS |
| `h2h` | Head to head with cake-autorate (open-source autorate for CAKE, GPL-2.0, downloaded at a pinned commit) | cake-autorate, VeriQoS |

`make demo`, `make quick` and `make evidence` run sets of these ([HOW_TO_USE.md](HOW_TO_USE.md#3-lab-from-the-command-line)).

## REAL (our gateway)

**Setup.** A Linux laptop is the home router: a phone's USB tether is the internet (WAN), Ethernet to a Wi-Fi
access point is the home network (LAN, `10.42.0.0/24`). Test devices join that Wi-Fi. Config:
`configs/laptop-router.json` (host-specific); the line-cap tests used `plan_down_mbit 50`.

**Making a line drop repeatable.** A phone line varies minute to minute, so for drop tests `tools/wan_cap.sh` adds an
emulated cap on the WAN's download with a deep buffer (like an oversized modem buffer): `on 50`, then `rate 10` at
the drop, then `rate 50`. The internet, apps and devices stay real; such results are labelled "real internet, emulated
line cap". The phone line measured 188-254 Mbit/s down through the gateway, so a 50 Mbit/s cap is always below it.

**Measuring.** The call or game laptop runs the app in Chrome or Edge; at the end its `chrome://webrtc-internals` dump
is uploaded to the run (`/test` or the Evaluator's result card). That gives the app's own round trip, frozen video
time and bitrate per phase. The gateway adds its limits, queue delays, CAKE counters and download throughput.

**How we picked devices for each role:** see [DATASET_AND_MODEL.md](DATASET_AND_MODEL.md#2-how-we-chose-the-devices).

| Test | Doc (setup, timeline, pass rule) | Run from |
|---|---|---|
| The brief's three scenarios, REAL | [EVALUATOR.md](EVALUATOR.md) | `/evaluate` |
| Call + download on one laptop | [ONE_LAPTOP_TEST.md](ONE_LAPTOP_TEST.md) | `/test` preset |
| Does "Prioritise my call" help? | [INTENT_AB_TEST.md](INTENT_AB_TEST.md) | `/test`, `tools/intent_ab.py` |
| Classifier off / rules / ML | [IMPACT_TEST_PLAN.md](IMPACT_TEST_PLAN.md) | `/test` preset |
| Four setups: off / CAKE / ML / Prioritise | [FOUR_ARM_TEST.md](FOUR_ARM_TEST.md) | `/test` preset |
| Line drops mid-call: VeriQoS vs plain CAKE | [LINE_DROP_TEST.md](LINE_DROP_TEST.md) | `/test` preset |
| Slow line (1 Mbit/s) | [SLOWLINE_TEST.md](SLOWLINE_TEST.md) | lab |
| Cloud game + download, 1-4 players | [CLOUD_GAME_2P_TEST.md](CLOUD_GAME_2P_TEST.md) | `/cloudgame` |
| Controller live check (no stuck limits) | [CTRL01_LIVE_TEST.md](CTRL01_LIVE_TEST.md) | terminal, `tools/ctrl01_live_check.py` |

## What we found (summary of "Tests so far")

The full table with numbers is on the dashboard's A/B test page and in `veriqos/test_history.json`.

| Date (2026) | Level | Test | Verdict |
|---|---|---|---|
| 5 Dec | REAL | Classifier off / rules / ML | Inconclusive (line cap was off) |
| 7 Dec | REAL | Classifier off / rules / ML, Teams over a TCP relay | **Pass** for shaping vs the normal router (5 of 5 rounds); ML missed the TCP-relayed call → model `own_gw2` |
| 7 Dec | Offline | Model `own_gw2` | Offline pass ([DATASET_AND_MODEL.md](DATASET_AND_MODEL.md)) |
| 8 Dec | REAL | Prioritise my call: off / CAKE / priority | Shaping won 5 of 5 rounds; priority on top made no measurable difference |
| 8 Dec | LAB | Line drops 10 → 1 Mbit/s mid-call | Bug found (limit stuck) and fixed |
| 9 Dec | LAB | Steady 1 Mbit/s line | Upload pass, download partial |
| 12 Dec | REAL | Cloud game + download, line 20 → 5 → 20 | No verdict; recovery bug found → [LINE_RECOVERY_FIX.md](LINE_RECOVERY_FIX.md) |
| 12 Dec | LAB | Same, stand-in traffic | Fix recovers faster in 2 of 2 runs |
| 12-13 Dec | REAL | Cloud game + download, line 50 → 10 → 50 | One-round examples, no verdict; download guardrail failed in two runs |
| 13 Dec | REAL | Brief test 3: three TVs + a game | No verdict / NOT MET (slowest-TV guardrail); game lag better than the normal router |
| 13 Dec | REAL, emulated line cap | Brief test 2: line drops 50 → 10 → 50 mid-call | Call delay 558 → 72 ms, lower in 3 of 3 rounds; NOT MET because the download guardrail failed 3 of 3 (slow refill) |
| 13 Dec | REAL | Brief test 1: download during a call | Not usable (the line cap did not engage); rerun needed |

What this tells us honestly: against a normal router, shaping the line with CAKE at the right speed is the big win,
and VeriQoS keeps that speed right while the line changes. Priority and ML detection on top help in some rounds and
not others; the download guardrail and the "line slower" detection on a noisy phone line are the open problems
([LIMITATIONS.md](../LIMITATIONS.md)).

All REAL tests ran in one home on one mobile line; they are examples, not proof for every home or ISP.
