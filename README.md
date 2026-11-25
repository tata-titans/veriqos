# VeriQoS

Adaptive, self-checking Quality-of-Service for a busy home internet line - Tata Elxsi TELIPORT
Season 4, Case Study 3 (Team Titans, LNMIIT). Built only on open Linux tools: CAKE, tc, nftables, netem.

**Other routers set rules and hope. VeriQoS checks every change against measured call and game lag,
keeps it only if nothing got worse, and undoes it in about 3 s if it did.**

- **Start here (your Mac + Ubuntu VM):** [SETUP_VM.md](SETUP_VM.md) - copy-paste steps.
- **Real router (Ubuntu laptop, then Archer C6 v3.x with OpenWrt):** [PORTING.md](PORTING.md)
- **What it cannot do (yet):** [LIMITATIONS.md](LIMITATIONS.md) · **Licences:** [LICENSES.md](LICENSES.md)
- **What changed for Round 2:** [CHANGES.md](CHANGES.md)

## What VeriQoS does

| Job | How | Where |
|---|---|---|
| 1. Speed checker | 20 tiny timed packets a second; rising one-way delay = a queue is building = the line got slower | `veriqos/controller.py` |
| 2. Traffic control | keeps CAKE's speed limit just under the real line speed, so the queue stays in our router where CAKE keeps calls fast | `controller.py` |
| 3. "Prioritise my call" | time-limited (max 2 h) priority for one device's real-time traffic; auto-expires | `controller.py`, `marker.py` |
| 4. Self-checker | every change (user, operator, detector) is measured for 5 s; worse lag or priority loss = undone, with a receipt | `controller.py` |
| 5. Detector | labels each flow call / video call / game / bulk / unknown from packet sizes and timing only (no payload), with a confidence; users can correct it; optional auto-protect goes through the self-checker | `flowwatch.py`, `classifier.py` |
| 6. Guards | priority off if CAKE drops it, or if everyone else falls below 25% of the line (bulk floor); watchdog sets a safe fixed limit if the controller dies | `controller.py`, `watchdog.py` |

One config file says where it runs (`configs/lab.json`, `laptop-router.example.json`,
`openwrt.example.json`); the code is the same everywhere. IPv4 and IPv6.

## Commands

```bash
sudo ./setup.sh          # once
make test                # 15 offline unit tests, no sudo
make demo                # 5 min: normal router vs VeriQoS + one rollback
make quick               # 1 run of every test (smoke test, ~35 min)
make evidence            # the numbers for the deck (~4 h, overnight)
sudo ./vq status | flows | correct <ip> <label> | intent <ip> <min> | bad-change | log
```

Tests (`sudo python3 run_experiment.py <name>`; 10 runs each unless `--repeats N` / `--quick`):

| Test | Story | Settings compared |
|---|---|---|
| `household` | call + game + 3 TVs + 8-stream download; line 100 -> 20 -> 100 Mbit/s | normal router, CAKE fixed 95, CAKE fixed 18, VeriQoS |
| `h2h` | same busy evening | CAKE fixed 95, **cake-autorate**, VeriQoS |
| `detect` | 20 Mbit/s line; laptop on a video call while it syncs files, PC downloads | no priority, user presses "prioritise", **VeriQoS finds the call itself** |
| `detect_late` | same, but the call starts on an already busy line | no priority, auto-protect |
| `crash` | controller killed (kill -9) at 20 s, line drops at 30 s | without vs with watchdog |
| `drop6` | speed drop, call + download over **IPv6** | 4 settings |
| `realmode` | speed drop with VeriQoS in real-router mode (ICMP timestamps + nftables) | CAKE fixed 95, VeriQoS lab mode, real-router mode |
| `rollback` | a bad setting (120 Mbit/s on a 100 line) is pushed at 25 s | VeriQoS |
| `drop`, `intent`, `guard`, `greedy`, `greedy_up`, `classify`, `idle` | Round 1 tests, unchanged | |

Every run starts from a freshly built lab, and every results folder has the graph, `summary.md`,
`summary.csv` (median, quartiles, min, max), `versions.txt` (incl. git version) and all raw data.

## Status (25 Nov 2026)

**Measured evidence** (10 runs per setting, Round 1 lab v6 = this code before the Round 2 additions):
see `knowledge/claude/VeriQoS_Household_Results_v7.md` in the project files. Those numbers stay valid
for the controller's speed logic, which is unchanged.

**Smoke tests of the Round 2 code - 1 run each, NOT evidence, do not put on slides.** Run on an
Ubuntu 22.04 arm64 VM (kernel 6.8, 4 cores) on the same Mac, to check everything works end to end:

| Test | Result of the single run |
|---|---|
| `detect` | video-call loss: no priority 23.2%, user priority 0.0%, **auto-protect 0.0%** (protected 8.4 s after the call started; 0 wrong flows) |
| `detect_late` | first version missed the call (detector listened after our own queue). Moved to the internet side: loss 29.0% -> 2.3% (protected 9.4 s after the call started) |
| `crash` | call extra delay after the drop: **581 ms without watchdog, 4 ms with**; watchdog acted 1.9 s after the crash |
| `drop6` (IPv6) | VeriQoS: call extra delay p95 8 ms after the drop; download 93 -> 18.6 -> 92.8 Mbit/s |
| `realmode` | works with ICMP timestamps (upload and download delay told apart); 10 ms after the drop; back to 90 Mbit/s took 11 s (lab mode: 1.5 s) |
| `h2h` | call packets >15 ms late after the drop: cake-autorate (defaults) 62.1%, VeriQoS 5.4%; cake-autorate used more of the line after recovery (95.3 vs 89.0 Mbit/s) |
| `rollback` | bad setting undone after 3.2 s |
| `guard`, `greedy_up` | priority switched off by the loss guard (15.5%, 12.5% loss) |
| controller CPU | about 10% of one core with the detector on (was 0.3% without) - see LIMITATIONS.md |

Not built yet: dashboard web page (M7), split mode for the router (controller on a laptop,
CAKE on the box), physical button / LED (D3).

## Files

| Path | Job |
|---|---|
| `veriqos/controller.py` | VeriQoS itself (jobs 1-6), HTTP API on 127.0.0.1:8080 |
| `veriqos/flowwatch.py`, `classifier.py` | live detector, rules + confidence, user corrections, NAT mapping |
| `veriqos/marker.py` | puts traffic in CAKE's priority lane (tc or nftables) |
| `veriqos/watchdog.py` | fail-safe: safe fixed limits if the controller stops |
| `veriqos/config.py`, `configs/` | where it runs |
| `veriqos/probe.py` | test traffic and measurement (call, video call, TV, game, counters) |
| `lab.sh`, `setup.sh` | the emulated home + ISP line |
| `run_experiment.py`, `make_report.py`, `slide_graph.py` | repeatable tests, graphs, tables |
| `router/veriqos-router.sh` | start/stop on a real router (POSIX sh, works on OpenWrt) |
| `tools/` | cake-autorate download, reflector check, no-sudo test helper |
| `tests/` | offline unit tests |
| `docs/` | Round 1 beginner guide and change notes |

Privacy: no packet payload is ever read. The detector copies at most the first 80 bytes (headers) of
each packet, keeps them in memory for 2 s, and stores only per-flow summaries.
