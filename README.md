<div align="center">

<h1>VeriQoS</h1>

<p><b>Keeps calls and games smooth when the home line is busy or drops, and checks every change it makes.</b></p>

<p><i>Adaptive, privacy-preserving QoS for mixed home broadband traffic, on a Linux home gateway.<br/>
Team Titans (LNMIIT Jaipur) · Tata Elxsi TELIPORT Season 4 · Case Study 3: Adaptive QoS Engine for Mixed Home Broadband Traffic</i></p>

<p>
<img src="https://img.shields.io/badge/runs%20on-Linux-0b2545" alt="Runs on Linux"/>
<img src="https://img.shields.io/badge/shaping-CAKE%20%2B%20nftables-139a6e" alt="CAKE + nftables"/>
<img src="https://img.shields.io/badge/privacy-headers%20only-139a6e" alt="Headers only"/>
<img src="https://img.shields.io/badge/IPv4%20%2B%20IPv6-rules-0b2545" alt="IPv4 + IPv6 rules"/>
<img src="https://img.shields.io/badge/gateway%20code-Python%203%20stdlib-0b2545" alt="Python 3 standard library"/>
<a href=".github/workflows/offline.yml"><img src="https://img.shields.io/badge/offline%20tests-276%20passing-139a6e" alt="276 offline tests"/></a>
<img src="https://img.shields.io/badge/status-working%20prototype-f0a030" alt="Working prototype"/>
</p>

<p>
<a href="#-the-result-in-one-chart">Result</a> ·
<a href="#-all-results-so-far">All results</a> ·
<a href="#-how-it-works">How it works</a> ·
<a href="#-the-test-bench">Test bench</a> ·
<a href="#-try-it-yourself">Try it</a> ·
<a href="#-what-we-havent-shown-yet">What we haven't shown</a> ·
<a href="#-documentation">Docs</a>
</p>

</div>

---

## 🏠 The problem

A video call, a cloud game, three 4K TVs and a big download share one home line, and the line's speed changes during
the evening. A normal router lets the download fill the modem's buffer, so the call and the game wait behind it.
Smart-queue settings such as CAKE at a **fixed** speed help only while the line stays at the speed they were set for.
When the line slows down, the fixed limit is too high and the queue moves back into the modem.

**VeriQoS** is a closed control loop around Linux CAKE on the home gateway:

| | What it does | Why it matters |
|---|---|---|
| 📏 **Follows the line** | Keeps CAKE's limit just under the line's *current* speed, using delay probes | The queue stays in the router, where CAKE can keep real-time traffic fast |
| 🔍 **Finds calls and games** | Scores each flow from packet sizes, timing and direction, with a model trained on our own recordings | No payload is read or decrypted, and ports are not used to decide the class |
| 🚦 **Gives them a bounded lane** | Automatic, or a timed user request ("Prioritise my call for 30 minutes") | Other traffic keeps a floor; priority is removed if it starves them |
| ✅ **Checks every change** | Measures delay and loss before and after each change, rolls back what made things worse, and keeps a receipt | A wrong guess costs seconds, not an evening |
| 🛟 **Fails safe** | A separate watchdog puts a safe fixed limit in place if the controller stops | The home never loses its internet because of VeriQoS |

---

## 📉 The result in one chart

**When the line dropped from 50 to 10 Mbit/s in the middle of a Teams call with a download running, the call's delay
stayed near normal with VeriQoS. Behind a normal router it jumped above 500 ms.**

<p align="center"><img src="docs/img/test2_call_delay.png" width="760" alt="Call delay through a phase: normal router rises to about 500-600 ms while the line is slow; VeriQoS stays near 50 ms"/></p>

| Brief's Test 2: line drops mid-call · 13 Dec 2026 · 3 rounds | Normal router (no QoS) | VeriQoS |
|---|---:|---:|
| Call delay in the slow minute (worst 5% of samples, median of 3 rounds) | **558 ms** | **72 ms** |
| Same, per round | 542 / 577 / 558 ms | 79 / 72 / 65 ms |
| Teams' own round trip in the slow minute (its relay alone adds ~200 ms) | 604 ms | 199 ms |
| Teams frozen video, per slow minute | 18.7 s | 7.3 s |
| Rounds where the call delay was lower with VeriQoS | | **3 of 3** |

**LIVE** devices and internet: a real Teams call and a real browser download over our mobile line, through our Linux
gateway. The drop itself was **emulated** on the gateway with [`tools/wan_cap.sh`](tools/wan_cap.sh) so every round
sees the same drop. Teams' own statistics cover 2 of 3 normal-router slow minutes and 3 of 3 VeriQoS ones.

> [!WARNING]
> **The cost, right next to the win.** After the line came back to 50 Mbit/s, VeriQoS refilled the download too
> slowly: the download guardrail (download back within 60 s) **failed in 3 of 3 rounds**, so the test's overall
> verdict under our pre-set rule is *not met*. The chart below shows why. The cause and the fix in progress are in
> [What we haven't shown yet](#-what-we-havent-shown-yet).

<details>
<summary><b>See the download cost and all four Test 2 charts</b></summary>
<br/>
<p align="center"><img src="docs/img/test2_download_cost.png" width="700" alt="Download through a phase: VeriQoS limit waits about 30 s after the line returns, then climbs slowly"/></p>
<p align="center"><img src="docs/img/test2_overview.png" width="900" alt="Test 2 overview: call delay, Teams round trip, slow-minute bar chart, download through a phase"/></p>

Run `test-eval-t2-20261213-200916`, one laptop with the Teams call and the download, three phases of 3.5 minutes per
setup; the line steps 50 → 10 → 50 Mbit/s at 90 s and 150 s. How the test works and its pass rule:
[docs/EVALUATOR.md](docs/EVALUATOR.md).
</details>

---

## 📊 All results so far

**Our main evidence is LIVE.** We built and tuned VeriQoS on a real gateway with real phones, laptops and apps, and
most results below come from there. The LAB mode exists so that anyone can rerun the brief's scenarios on their own
Linux machine without our hardware ([Try it yourself](#-try-it-yourself)).

Every number below comes from a result file. **LIVE** = real devices, real apps, real internet through our gateway
(the dashboard calls these **REAL** tests). **LAB** = emulated line and scripted traffic in Linux network namespaces.
**CODE** = designed into the controller, not measured. Each row names what it is compared against and how many rounds
it rests on.

| What we tested | Result | Compared with | Evidence |
|---|---|---|---|
| **Line drops mid-call** (brief's Test 2) | Call delay **558 → 72 ms**, lower in 3 of 3 rounds; Teams frozen video 18.7 → 7.3 s per minute. *Cost: download guardrail failed 3 of 3.* | no QoS | LIVE, emulated drop, 13 Dec |
| **Download during a Teams call**, 10 Mbit/s cap | Call lag **~550 → ~215 ms** in 5 of 5 rounds; frozen video 11-21 s → under 1 s; downloads kept 97% of their speed | no QoS (the VeriQoS setup held a fixed 8.5 Mbit/s limit) | LIVE, 8 Dec, 5 rounds |
| **Cloud game + download**, line 50 → 10 → 50 | Game lag in the slow minute 451 / 433 / 70 / 61 ms; frozen picture 23.5 / 14.4 / 20.8 / **1.8 s** | no QoS / plain CAKE / VeriQoS / VeriQoS + ML | LIVE, 12 Dec, **1 player-round** (exploratory) |
| Same test, second example | Frozen picture 27.1 / 24.4 / 57.1 / **9.5 s**; download 27.5 / 15.7 / 8.2 / 20.9 Mbit/s | same four setups | LIVE, 13 Dec, 1 round per setup |
| **Three 4K TVs + cloud game + download**, steady 50 Mbit/s (brief's Test 3) | Game lag 110 / 64 / 58 ms; line queue delay 93 / 25 / 8 ms. *Cost: slowest TV got 65-73% of its normal speed (rule: 75%), so NOT MET.* | no QoS / plain CAKE / VeriQoS | LIVE, 13 Dec, 2 rounds |
| **Detecting calls and games** (own model vs fixed rules) | Calls over UDP 56/56 vs 48/56; calls relayed over TCP 18/19 vs 5/19; games 40/41 vs 7/41; downloads or video wrongly prioritised **0/215** vs 23/215 | hand-written rules | 257 sessions, cross-validation (4 seeds × 4 folds) |
| Time to protect a call or game | Model ~4 s vs rules ~11 s (median); best live: **3 s** for Xbox Cloud, a game it never trained on | rules | cross-validation / LIVE 13 Dec |
| **Rolling back a bad change** | Median 3.1 s, 10 of 10 trials | | LAB (Oct-Nov build) |
| Removing a device that abuses the fast lane | 4.3-9.4 s, 10 of 10 trials | | LAB (Oct-Nov build) |
| "Prioritise my call" | Video loss 28.5% → 0.5% (LAB, 10 runs); live, better than plain CAKE in only 1 of 5 rounds | plain CAKE | LAB / LIVE 8 Dec |
| Other traffic keeps ≥ 25% of the limit; watchdog safe state in ~2 s | Built into the controller | | CODE |

<details>
<summary><b>Cloud game charts (12 Dec)</b>: VeriQoS + ML froze least; VeriQoS without ML froze more than plain CAKE</summary>
<br/>
<p align="center"><img src="docs/img/cloudgame_12dec.png" width="900" alt="Cloud game: game lag and frozen picture for no QoS, plain CAKE, VeriQoS, VeriQoS + ML"/></p>

Plain CAKE kept its 42.5 Mbit/s limit after the line fell to 10, so the queue moved into the line. VeriQoS lowered the
limit; the **+ ML** setup also put the detected game in the priority lane. In both game rounds, VeriQoS **without** ML
froze the most: the adaptive limit alone over-cuts on a noisy phone line, and detection plus the priority lane is what
protects the game. Downloads in this run got 28-36% of plain CAKE's speed (guardrail failed). One player-round of the
four our rule needs: an example, not a verdict. Test doc: [docs/CLOUD_GAME_2P_TEST.md](docs/CLOUD_GAME_2P_TEST.md).
</details>

<details>
<summary><b>Steady-line charts (brief's Test 3, 13 Dec)</b>: on a steady line, plain CAKE already does most of the work</summary>
<br/>
<p align="center"><img src="docs/img/test3_steady_line.png" width="900" alt="Test 3: game lag, frozen picture, game lag through a phase, line delay for normal router, plain CAKE, VeriQoS"/></p>

On a steady line, shaping at the right speed is the big win over a normal router; VeriQoS mainly matters when the
line changes. One VeriQoS round had extra rate cuts on the steady line, with worse freezing and download speed.
</details>

<details>
<summary><b>Detection chart: our model vs fixed rules, all 257 recorded sessions</b></summary>
<br/>
<p align="center"><img src="docs/img/detection_model_vs_rules.png" width="640" alt="Model vs fixed rules: calls over UDP, calls over TCP, games, downloads and video left alone"/></p>

Counted per activity: a session with two devices doing different things counts in two rows. The TCP-relayed calls come
from one long call split into sessions; a fresh live check is pending. How we recorded, labelled and tested:
[docs/DATASET_AND_MODEL.md](docs/DATASET_AND_MODEL.md).
</details>

The full list of runs, with dates and verdicts (including the runs that failed), is on the dashboard's A/B test page,
in `veriqos/test_history.json` and in [docs/TESTING.md](docs/TESTING.md#what-we-found-summary-of-tests-so-far).

---

## ⚙️ How it works

<p align="center"><img src="docs/img/architecture_loop.png" width="380" alt="The VeriQoS loop: Observe, Classify, Estimate, Adapt, Shape, Verify, with CAKE in the centre"/></p>
<p align="center"><b>CAKE is the engine; VeriQoS is the closed loop around it.</b><br/>Every change goes proposed → applied → checked → kept or rolled back, with a receipt.</p>

| Step | Module | Output | If it fails |
|---|---|---|---|
| **Observe** | flow watcher | per-flow sizes, gaps, rates; line delay | no data → no new changes |
| **Classify** | rules or ML model, every 2 s | class + confidence | below 0.90 → normal lane; the user's correction wins |
| **Estimate** | line estimator | download and upload limit | probe servers silent → ping; never below the floor |
| **Adapt** | policy engine | new limit + lanes, with a receipt | error → safe state; intent expires by itself |
| **Shape** | CAKE + IFB + nftables | shaped upload and download, IPv4 + IPv6 rules | command fails → watchdog safe state |
| **Verify** | self-checker | keep or roll back | 3 rollbacks in 60 s → changes paused for 60 s |
| **Always on** | watchdog | safe fixed limit, no priority | heartbeat every 0.2 s; trips after 2 s |

Each module's inputs, outputs, states, failure handling and success checks: [docs/MODULES.md](docs/MODULES.md).

**Why not plain CAKE, or cake-autorate?** CAKE at a fixed speed doesn't follow the line. cake-autorate adapts the
rate. VeriQoS adds three things on top: lanes that know which flow is the call or the game, a check of every change
with automatic rollback, and a timed user override, all on the gateway.

---

## 🧪 The test bench

<table>
<tr>
<td width="48%"><img src="docs/img/test_bench.jpg" alt="Test 3 setup: gateway laptop, internet-sharing phone, Wi-Fi access point, cloud gaming laptop, download laptop, 4K YouTube tablet and phones, mobile game"/></td>
<td>

- **Gateway:** a Linux laptop runs VeriQoS and CAKE. It is the home router.
- **Internet (WAN):** a phone's USB tether (our mobile line, measured 188-254 Mbit/s down through the gateway).
- **Home network (LAN):** Ethernet to a TP-Link Archer C6 used only as a Wi-Fi access point. The test devices join its Wi-Fi.
- **Devices:** laptops for Teams calls, Xbox Cloud gaming and downloads; phones and a tablet for 4K YouTube and Clash Royale.
- **Line drops:** applied on the gateway with `tools/wan_cap.sh`, so every round sees the same drop.

How to build the same bench, or your own: [docs/ARCHITECTURE_AND_SETUP.md](docs/ARCHITECTURE_AND_SETUP.md).

</td>
</tr>
</table>

<details>
<summary><b>The dashboard's Demo tests: the brief's three scenarios plus the cloud game test</b></summary>
<br/>
<p align="center"><img src="docs/img/demo_tests.jpg" width="640" alt="Demo test page with four cards: download during a call, speed drop mid-call, three TVs and a game, cloud gaming while the line drops"/></p>

Every page and panel is explained in [docs/DASHBOARD_GUIDE.md](docs/DASHBOARD_GUIDE.md).
</details>

---

## 🚀 Try it yourself

Our results come from REAL tests on our gateway, which need real devices and a Linux router. To check VeriQoS
without our hardware, use **LAB**: the same three scenarios from the brief, on an emulated line, on any Linux machine.

| What | Where it runs | Right after cloning? | Guide |
|---|---|---|---|
| **The brief's 3 test scenarios** in a browser, normal router vs VeriQoS side by side (LAB, emulated line) | any Linux machine or VM with root (kernel with CAKE + netem) | Yes: 15 min setup, 5-7 min per test | [Tester guide §2](docs/HOW_TO_USE.md#2-the-briefs-three-scenarios-lab) |
| Offline test suite (no sudo, no network changes) | any machine with Python 3.10+ | Yes: 5 min | [Tester guide §1](docs/HOW_TO_USE.md#1-offline-tests) |
| **Our ML model on your own traffic**: what it calls each flow and whether it would prioritise it | any machine with Python 3 and a `tcpdump` capture | Yes: 1 min | [Tester guide §4](docs/HOW_TO_USE.md#4-run-our-ml-model-on-your-own-traffic) |
| Live gateway with real devices (REAL tests, dashboard, "Prioritise my call") | a Linux computer with two network interfaces as the home router | Needs hardware: about 30 min | [Architecture and setup](docs/ARCHITECTURE_AND_SETUP.md) |
| Retrain the ML model | a training computer + your own labelled recordings (ours are not in the repo, for privacy) | Needs data | [Tester guide §6](docs/HOW_TO_USE.md#6-retrain-the-ml-model) |

Quick start on Linux (Debian/Ubuntu-style; other distributions: see the guide):

```bash
git clone https://github.com/tata-titans/veriqos.git && cd veriqos
sudo ./setup.sh          # once: iproute2, iperf3, CAKE/netem modules, matplotlib, self-test
sudo ./evaluate.sh       # then open http://localhost:8080/evaluate
```

Pick Test 1, 2 or 3, keep **LAB**, and press Start. Each round runs the normal router and then VeriQoS on the same
emulated line, and the page shows the pass rule, live charts, round cards and every raw file. The test builds a small
pretend home network out of Linux network namespaces and removes it afterwards; nothing else on the machine changes.

> [!NOTE]
> **Will you get our numbers?** LAB tests run the same way on any Linux machine, so expect similar results, not
> identical ones. LIVE numbers depend on the line, the devices and the apps; rebuilding our bench gives comparable
> tests, not our exact figures. What each option needs: [docs/HOW_TO_USE.md](docs/HOW_TO_USE.md#what-you-can-reproduce).

---

## 🚧 What we haven't shown yet

We would rather you read this here than find it yourself. Details and known issues: [LIMITATIONS.md](LIMITATIONS.md).

- **Downloads were cut too much in every live test.** Test 2: slow refill after the line came back (guardrail failed
  3 of 3). Cloud game: 28-36% of plain CAKE's download speed. Test 3: 7.5 Mbit/s vs 13 with plain CAKE and 24 with
  no QoS. *Cause:* delay noise on the phone line is read as "the line got slower", which triggers extra rate cuts.
  *Fix in progress:* one-way delay probes, ignoring short spikes, faster refill after recovery.
- **VeriQoS without ML froze more than plain CAKE** in every game test that had both setups (20.8 vs 14.4 s,
  57.1 vs 24.4 s, 6.9 vs 0.4 s). The freezing gains come from VeriQoS **+ ML**.
- **Game results rest on single rounds**: one usable player-round on 12 Dec and one round per setup on 13 Dec.
- **One home, one mobile line.** No fibre, DSL or cable line, and no other ISP or home has been tested. Devices,
  apps and routes changed between recordings, so the model did meet devices it had not seen.
- **The brief's Test 1 on the real gateway needs a rerun:** on 13 Dec the line cap did not engage, so that run is
  not usable.
- **"Prioritise my call" adds little live:** better than plain CAKE in 1 of 5 rounds (8 Dec). Its clear win is LAB only.
- **Not measured yet:** link-estimation accuracy as an error %, and whole-gateway CPU and RAM under load (the
  controller alone used 0.3% of a core in a LAB run).
- **IPv6** rules are built and tested offline and in the lab, but not end to end on the real gateway.
- **It runs on a Linux laptop gateway.** The OpenWrt port to the Archer C6 and an operator gateway (RDK-B / prplOS)
  are next steps; see [PORTING.md](PORTING.md).
- **It cannot fix traffic that has already used the line**, such as a flood arriving from the internet before the
  router sees it.

---

## 🔒 Privacy

- Header fields, packet sizes, timing and byte counters only. No payload is read, stored or decrypted. Ports are not
  used to decide a traffic class.
- Our own training recordings stay off GitHub. The recorder keeps header fields only and replaces remote addresses
  with a keyed hash. Only the trained model files are in the repository.
- Call and game quality (round trip, frozen video) comes from the test laptops' own browser statistics, collected for
  testing only.
- The dashboard and its API have no login. Keep them on the home LAN.

---

## 📚 Documentation

| Read this | For |
|---|---|
| [docs/HOW_TO_USE.md](docs/HOW_TO_USE.md) | **Tester guide:** what you can reproduce, what each part needs, step by step with the exact commands |
| [docs/ARCHITECTURE_AND_SETUP.md](docs/ARCHITECTURE_AND_SETUP.md) | The architecture in plain words, the router setup we used, and how to build your own |
| [docs/MODULES.md](docs/MODULES.md) | Each module's input, output, failure handling and success check; the controller's rules and states |
| [docs/DASHBOARD_GUIDE.md](docs/DASHBOARD_GUIDE.md) | What every dashboard page and panel shows, and where each number comes from |
| [docs/DATASET_AND_MODEL.md](docs/DATASET_AND_MODEL.md) | How we chose devices, recorded and labelled our dataset (~15 h, 257 sessions), trained and tested the model |
| [docs/TESTING.md](docs/TESTING.md) | How we tested (offline, LAB, REAL), the rules we kept, and every result so far |
| [docs/EVALUATOR.md](docs/EVALUATOR.md) | The brief's three scenarios as runnable tests, LAB and REAL |
| [docs/LAPTOP_ROUTER.md](docs/LAPTOP_ROUTER.md), [SETUP_VM.md](SETUP_VM.md) | Gateway commands in short; running the lab in a VM |
| [LIMITATIONS.md](LIMITATIONS.md) | What it cannot do, what is untested, known issues |
| `docs/*_TEST.md`, [docs/OWN_MODEL.md](docs/OWN_MODEL.md), [docs/LINE_RECOVERY_FIX.md](docs/LINE_RECOVERY_FIX.md) | The plan, rule and result of each individual test or change |

Background reading: [PORTING.md](PORTING.md) (from the laptop gateway to an OpenWrt router),
[CHANGES.md](CHANGES.md) (what changed and why, with the measurements that drove it), [LICENSES.md](LICENSES.md).

<details>
<summary><b>Repository map</b></summary>
<br/>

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
| `docs/` | How-to guide, module spec, the plan and rule of every test we ran; `docs/img/` holds the charts on this page |

</details>

---

## 🧱 Built on

Linux `tc` with [CAKE](https://man7.org/linux/man-pages/man8/tc-cake.8.html) and IFB, nftables, conntrack, network
namespaces and netem (lab), the Python 3 standard library on the gateway, and iperf3 and matplotlib for tests and
reports. All are used as separate programs; see [LICENSES.md](LICENSES.md). CAKE itself: T. Høiland-Jørgensen,
D. Täht, J. Morton, "Piece of CAKE: A Comprehensive Queue Management Solution for Home Gateways", IEEE LANMAN 2018
([arXiv:1804.07617](https://arxiv.org/abs/1804.07617)).

## 👥 Team

**Team Titans, LNMIIT Jaipur:** Abhijeet Pachar, Himanshu Gupta and Vansh Bishnoi.

Questions, or want to test VeriQoS on real hardware? Write to **[abhijeetpachar207@gmail.com](mailto:abhijeetpachar207@gmail.com)**.
We can share our test setup or help you rebuild it on a call.
</content>
</invoke>
