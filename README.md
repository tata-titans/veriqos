# VeriQoS

**Adaptive, privacy-preserving QoS for mixed home broadband traffic.**
Team Titans' entry for Tata Elxsi TELIPORT Season 4, Case Study 3 (Adaptive QoS Engine for Mixed Home Broadband
Traffic).

A video call, a cloud game, three 4K TVs and a big download share one home line, and the line's speed changes during
the evening. A normal router lets the download fill the modem's buffer, so the call and the game lag. Fixed smart-queue
settings (such as CAKE at a fixed speed) help only while the line stays at the speed they were set for.

VeriQoS is a closed control loop around Linux CAKE on the home gateway:

1. It keeps CAKE's speed limit just under the line's **current** speed, so the queue stays in the router, where CAKE
   keeps real-time traffic fast.
2. It recognises calls and games from **packet sizes, timing and direction only**. It never reads payloads or
   decrypts anything.
3. It gives real-time traffic a bounded priority lane, automatically or through a timed user intent
   ("Prioritise my call for 30 minutes").
4. **Every change is verified.** Delay and loss are measured before and after, and a change that makes things worse
   is rolled back by itself, with a receipt. Guards keep at least 25% of the line for everyone else, and a watchdog
   puts the router in a safe fixed setting if the controller stops.

```mermaid
flowchart LR
    O["Observe<br/>flow watcher<br/>(headers, conntrack)"] --> C["Classify<br/>rules or ML<br/>+ confidence"]
    C --> E["Estimate<br/>line speed<br/>(delay probes)"]
    E --> A["Adapt<br/>policy engine<br/>(limits, lanes, intent)"]
    A --> S["Shape<br/>CAKE + nftables<br/>IPv4 + IPv6"]
    S --> V["Verify<br/>self-checker<br/>keep or roll back"]
    V --> O
    W["Watchdog<br/>safe fixed limit"] -.-> S
```

Module inputs, outputs, failure handling and success checks: [docs/MODULES.md](docs/MODULES.md).

## Try it

| What | Where it runs | Right after cloning? | Guide |
|---|---|---|---|
| **The brief's 3 test scenarios** in a browser, normal router vs VeriQoS side by side (LAB, emulated line) | any Linux machine or VM with root (kernel with CAKE + netem) | Yes: 15 min setup, 5-7 min per test | [Tester guide §2](docs/HOW_TO_USE.md#2-the-briefs-three-scenarios-lab) |
| Offline test suite (no sudo, no network changes) | any machine with Python 3.10+ | Yes: 5 min | [Tester guide §1](docs/HOW_TO_USE.md#1-offline-tests) |
| **Our ML model on your own traffic**: what it calls each flow and whether it would prioritise it | any machine with Python 3 and a `tcpdump` capture | Yes: 1 min | [Tester guide §4](docs/HOW_TO_USE.md#4-run-our-ml-model-on-your-own-traffic) |
| Live gateway with real devices (REAL tests, dashboard, "Prioritise my call") | a Linux computer with two network interfaces as the home router | Needs hardware: about 30 min | [Architecture and setup](docs/ARCHITECTURE_AND_SETUP.md) |
| Retrain the ML model | a training computer + your own labelled recordings (ours are not in the repo, for privacy) | Needs data | [Tester guide §6](docs/HOW_TO_USE.md#6-retrain-the-ml-model) |

What each option needs, and whether you will get our exact numbers: [docs/HOW_TO_USE.md](docs/HOW_TO_USE.md#what-you-can-reproduce).

Quick start on Linux (Debian/Ubuntu; other distributions: see the guide):

```bash
git clone https://github.com/tata-titans/veriqos.git && cd veriqos
sudo ./setup.sh          # once: iproute2, iperf3, CAKE/netem modules, matplotlib, self-test
sudo ./evaluate.sh       # then open http://localhost:8080/evaluate
```

Each test builds a small pretend home network out of Linux network namespaces, runs it, and removes it again. It
changes nothing else on the machine.

## How to read our results

- **LAB** = emulated ISP line (Linux netem) and scripted traffic, in network namespaces. Repeatable on any machine.
- **REAL** = real phones and laptops, real apps (Teams/Meet, cloud gaming, YouTube), real internet through our
  Linux gateway. Where the line speed was capped to make a drop repeatable, the cap is labelled "emulated
  with `tools/wan_cap.sh`".
- Every real test so far ran in **one home on one mobile line**. Devices changed between recordings, so the
  classifier also met devices it had not seen, but nothing has been tested in other homes or on other ISPs yet. Those
  results are examples, not proof for every home. The dashboard's Test page lists every analysed run with its date and verdict, including runs that did not pass
  (`veriqos/test_history.json`).
- Numbers are only quoted from result files. One-run numbers are smoke tests.

What VeriQoS cannot do (for example, a flood arriving from the internet has already used the line before the router
sees it) is listed in [LIMITATIONS.md](LIMITATIONS.md).

## Privacy

- Header fields, packet sizes, timing and byte counters only. No payload is read, stored or decrypted. Ports are not
  used to decide a traffic class.
- Our own training recordings stay off GitHub. The recorder keeps header fields only and replaces remote addresses
  with a keyed hash. Only the trained model files are in the repository.
- The dashboard and its API have no login. Keep them on the home LAN.

## Repository map

| Path | What it is |
|---|---|
| `veriqos/controller.py` | The control loop: line-speed estimate, CAKE limits, priority lane, intent, self-checker, guards, HTTP API |
| `veriqos/watchdog.py` | Separate process: safe fixed limits if the controller stops |
| `veriqos/marker.py`, `priority.py` | Priority-lane marking (tc or nftables, IPv4 + IPv6) and the priority ledger with receipts |
| `veriqos/flowwatch.py`, `classifier.py`, `ml_classifier.py`, `models/` | Header-only flow watcher, rule classifier, and the ML classifier (pure-Python tree walker, model trained on our own recordings) |
| `veriqos/*.html`, `dashboard-v2.js`, `queueview.py`, `history.py`, `inventory.py`, `qtelemetry.py` | Dashboard: devices, queues, decisions, history, Test / Demo / Evaluator pages |
| `veriqos/evaluator.py`, `evaluate.sh` | Evaluator page: the brief's three scenarios, LAB and REAL |
| `veriqos/abtest.py`, `tools/intent_ab*.py`, `tools/wan_cap.sh` | Real-network A/B tests and the emulated line cap |
| `lab.sh`, `run_experiment.py`, `make_report.py` | Namespace lab, scripted experiments and reports |
| `router/veriqos-router.sh`, `configs/` | Start, stop and check the gateway; example configurations |
| `ml/` | Feature extraction, own-dataset recorder, training and evaluation scripts ([ml/README.md](ml/README.md)) |
| `tools/classify_pcap.py` | Run the rules and the ML model on any packet capture (no router, no root) |
| `tests/`, `ml/tests/` | Offline regression tests (no sudo) |
| `docs/` | How-to guide, module spec, and the plan + rule of every test we ran |

## Documentation

| Read this | For |
|---|---|
| [docs/HOW_TO_USE.md](docs/HOW_TO_USE.md) | Tester guide: what you can reproduce, what each part needs, step by step with the exact commands |
| [docs/ARCHITECTURE_AND_SETUP.md](docs/ARCHITECTURE_AND_SETUP.md) | The architecture in plain words, the router setup we used, and how to build your own |
| [docs/MODULES.md](docs/MODULES.md) | How it works: each module's input, output, failure handling, success check; the controller's rules and states |
| [docs/DASHBOARD_GUIDE.md](docs/DASHBOARD_GUIDE.md) | What every dashboard page and panel shows, and where each number comes from |
| [docs/DATASET_AND_MODEL.md](docs/DATASET_AND_MODEL.md) | How we chose devices, recorded and labelled our dataset, trained and tested the ML model |
| [docs/TESTING.md](docs/TESTING.md) | How we tested (offline, LAB, REAL), the rules we kept, and every result so far |
| [docs/EVALUATOR.md](docs/EVALUATOR.md) | The brief's three scenarios as runnable tests, LAB and REAL |
| [docs/LAPTOP_ROUTER.md](docs/LAPTOP_ROUTER.md), [SETUP_VM.md](SETUP_VM.md) | Gateway commands in short; running the lab in a VM |
| [LIMITATIONS.md](LIMITATIONS.md) | What it cannot do, what is untested, known issues |
| `docs/*_TEST.md`, [docs/OWN_MODEL.md](docs/OWN_MODEL.md), [docs/LINE_RECOVERY_FIX.md](docs/LINE_RECOVERY_FIX.md) | The plan, rule and result of each individual test or change |

Background reading: [PORTING.md](PORTING.md) (from the laptop gateway to an OpenWrt router),
[CHANGES.md](CHANGES.md) (what changed and why, with the measurements that drove it), [LICENSES.md](LICENSES.md).

## Built on

Linux `tc` with CAKE and IFB, nftables, conntrack, network namespaces and netem (lab), Python 3 standard library on the
gateway, iperf3 and matplotlib for tests and reports. All are used as separate programs; see [LICENSES.md](LICENSES.md).

## Team

Team Titans: Abhi, Vansh and Himanshu.
