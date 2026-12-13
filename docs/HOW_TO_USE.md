# How to use VeriQoS

Four ways to try it, from the quickest to the full setup:

| | What you get | Needs | Changes your machine? |
|---|---|---|---|
| [1. Offline tests](#1-offline-tests) | 270+ regression tests of the controller, classifier, guards and pages | Python 3.10+ on any OS | No |
| [2. Evaluator page (LAB)](#2-evaluator-page-lab) | The brief's three scenarios in a browser: normal router vs VeriQoS, round by round | Ubuntu 22.04/24.04 (machine or VM), sudo | Only while a test runs (network namespaces, removed after) |
| [3. Lab from the command line](#3-lab-from-the-command-line) | Scripted experiments, reports, the live demo by hand | same as 2 | same as 2 |
| [4. Real gateway](#4-real-gateway) | VeriQoS shaping a real home network, dashboard, REAL tests | an Ubuntu laptop used as the home router | Yes: CAKE and nftables on its interfaces, removed by `reset` |

**LAB** numbers come from an emulated line (netem) and scripted traffic. **REAL** numbers come from real devices and
the real internet. Every result says which it is.

---

## 1. Offline tests

No sudo, no traffic shaping, nothing installed system-wide.

```bash
git clone https://github.com/tata-titans/veriqos.git && cd veriqos
python3 -m venv .venv && . .venv/bin/activate
python -m pip install -r requirements-dev.txt      # matplotlib, for the report test
make test                                           # about 5 minutes; ends with "OK"
```

The ML training scripts have their own tests (`ml/tests/`, need `pip install -r ml/requirements-ml.txt` and pytest).
The gateway itself needs only the Python standard library.

## 2. Evaluator page (LAB)

The Evaluator turns the three illustrative scenarios of the case brief into tests anyone can run:

| Test | Brief scenario | LAB version |
|---|---|---|
| 1 | A large download starts during a video conference | steady 100/20 Mbit/s line; call + 2.5 Mbit/s video; 8-stream download from 10 s |
| 2 | WAN drops from 100 to 20 Mbit/s | 100 → 20 Mbit/s at 30 s, back at 60 s; call + 8-stream download |
| 3 | Three TVs stream while a game needs low lag | call, game, 3 TVs, PC download; line 100 → 20 → 100 |

### Get a Linux machine

Any Ubuntu 22.04 or 24.04 with sudo works. On a Mac or Windows PC, use a VM. With
[Multipass](https://multipass.run) (Mac, Windows, Linux):

```bash
multipass launch 24.04 --name veriqos --cpus 4 --memory 4G --disk 20G
multipass shell veriqos            # everything below runs inside the VM
```

UTM, VirtualBox, VMware or a cloud VM work the same way. WSL2 and containers usually lack the CAKE and netem kernel
modules, so use a full VM.

### Install and start

```bash
sudo apt-get update && sudo apt-get install -y git make
git clone https://github.com/tata-titans/veriqos.git && cd veriqos
sudo ./setup.sh           # once, a few minutes; must end with "ALL CHECKS PASSED"
sudo ./evaluate.sh        # prints the page address
```

If `setup.sh` reports CAKE or netem missing: `sudo apt-get install -y linux-generic && sudo reboot`, then run it again.

Open the printed address in a browser: `http://localhost:8080/evaluate` on the machine itself, or
`http://<VM address>:8080/evaluate` from the host (`multipass info veriqos` shows the address).

### Run a test

1. Pick a test and keep **LAB** selected. The card shows the brief's sentence, the timeline, what is measured and the
   **pass rule**. The rule is fixed in the code before the test runs.
2. Optional: add plain CAKE as an extra column, and set the number of rounds (default 3). Test 1 takes about
   5 minutes, tests 2 and 3 about 7.
3. Press **Start test**. Each round runs the normal router, then VeriQoS, each on a freshly built network with the same
   timeline. Live charts show call delay, download speed and where the queue is.
4. Round cards fill in as each setup finishes. **Overall** takes the median of complete rounds and shows PASS or
   NOT MET with how many rounds held.
5. At the end: the report, its figure, software versions, and **Download everything (.zip)** with every raw file and
   the exact command. Past runs are listed under **Saved results**.

Ctrl-C in the terminal stops the page; a running test is stopped and the lab removed. Another port:
`PORT=8090 sudo -E ./evaluate.sh`. Full details: [EVALUATOR.md](EVALUATOR.md).

The page has no login and listens on every address of the machine: run it on a test machine or VM, not a shared
server.

## 3. Lab from the command line

After `sudo ./setup.sh`, `make help` lists everything. The main ones:

```bash
make demo        # about 5 min: line drops, normal router vs VeriQoS, then a bad setting that rolls itself back
make quick       # about 35 min: one run of every test (smoke test, not evidence)
make evidence    # about 4.5 h: 10 runs of the main tests (run overnight)
make reset       # remove the lab network if a test was interrupted
```

Same as the Evaluator's tests, without the page:

```bash
sudo python3 run_experiment.py drop --repeats 3 --modes fifo cake_static veriqos     # or call_dl / household
python3 make_report.py results/<folder>                                       # summary.md, summary.csv, graph
```

Each run writes `results/<test>_<date>/` with `summary.md`, `summary.csv` (median, quartiles, min, max), a graph,
`versions.txt` and all raw data.

### Watch it by hand

Two terminals in the repo folder:

```bash
# terminal 1: build the lab, start VeriQoS, start a "call"
sudo ./lab.sh up && sudo ./lab.sh mode veriqos
sudo ip netns exec vq-srv python3 veriqos/probe.py echo &
sudo ip netns exec vq-srv iperf3 -s -D
sudo ip netns exec vq-rtr python3 veriqos/controller.py --config configs/lab.json --logdir results/manual --state-dir results/manual &
sudo ip netns exec vq-rtr python3 veriqos/watchdog.py --config configs/lab.json --state-dir results/manual --logdir results/manual &
sudo ip netns exec vq-home ping 198.51.100.10                     # watch time=
```

```bash
# terminal 2: make trouble and watch VeriQoS react
sudo ip netns exec vq-home iperf3 -c 198.51.100.10 -B 10.0.1.20 -R -P 8 -t 120 > /dev/null &   # big download
sudo ./lab.sh wan 20 20             # the line slows down: ping jumps, then VeriQoS brings it back
sudo ./vq status                    # what VeriQoS sees and its limits
sudo ./vq flows                     # each flow, its label, confidence and why
sudo ./vq intent 10.0.1.10 30       # "prioritise my call" for 30 minutes
sudo ./vq correct 10.0.1.20 bulk    # user correction (always wins)
sudo ./vq bad-change; sleep 8; sudo ./vq log      # a bad setting is undone; the receipt shows why
sudo pkill -9 -f veriqos/controller.py; sleep 3; cat results/manual/watchdog.jsonl   # controller dies -> safe mode
sudo ./lab.sh down                  # clean up
```

The controller's dashboard runs inside the lab namespace at `127.0.0.1:8080` there.

## 4. Real gateway

Our REAL tests ran on an Ubuntu laptop acting as the home router:

```
phone (mobile data) --USB tether-- [Ubuntu laptop: VeriQoS, CAKE, dashboard] --Ethernet-- Wi-Fi access point ))) phones, laptops, TVs
         WAN                                 NAT + DHCP by NetworkManager                    LAN 10.42.0.0/24
```

Any WAN/LAN pair works (Ethernet, USB tether, or the laptop's own Wi-Fi hotspot).
Step by step: [LAPTOP_ROUTER.md](LAPTOP_ROUTER.md). In short:

```bash
sudo ./setup.sh
sudo python3 tools/make_laptop_config.py --wan <WAN iface> --lan <LAN iface> --down <Mbit/s> --up <Mbit/s>
sudo ./router/veriqos-router.sh preflight configs/laptop-router.json
sudo ./router/veriqos-router.sh start configs/laptop-router.json     # dashboard: http://10.42.0.1:8080/
sudo ./router/veriqos-router.sh reset configs/laptop-router.json     # stop and remove all shaping
```

The config file is host-specific and git-ignored. `configs/laptop-router.example.json` documents every key, and
`veriqos/config.py` has the full list.

Dashboard pages (from any device on the home network):

| Page | What it is for |
|---|---|
| `/` | Live view: line speed and limits, delay, queues, devices, flows with labels, decisions and receipts, "Prioritise my call" |
| `/evaluate` | The brief's three tests, **REAL** mode: each device opens `/test` and taps its role |
| `/demo` | Demo page used in our video: the three tests plus cloud gaming, side by side |
| `/test` | A/B tests between setups; devices pick a role; WebRTC dump upload; "Tests so far" table |
| `/cloudgame` | Two-player cloud game + download test |
| `/queues` | CAKE's per-lane queue statistics |
| `/dataset` | Record labelled sessions for the classifier (header-only, remote addresses hashed) |

To make a line drop repeatable on real internet, `tools/wan_cap.sh` puts an emulated cap on the WAN's download
(`sudo WAN_DEV=<wan> tools/wan_cap.sh on 50`, `... rate 10`, `... off`). Results taken with it are labelled
"real internet, emulated line cap". The REAL test procedures and pass rules, fixed before each run, are in `docs/`:
[EVALUATOR.md](EVALUATOR.md), [ONE_LAPTOP_TEST.md](ONE_LAPTOP_TEST.md),
[CLOUD_GAME_2P_TEST.md](CLOUD_GAME_2P_TEST.md), [LINE_DROP_TEST.md](LINE_DROP_TEST.md),
[INTENT_AB_TEST.md](INTENT_AB_TEST.md), [FOUR_ARM_TEST.md](FOUR_ARM_TEST.md), [SLOWLINE_TEST.md](SLOWLINE_TEST.md),
[IMPACT_TEST_PLAN.md](IMPACT_TEST_PLAN.md).

Moving from the laptop to a real home router (OpenWrt on a TP-Link Archer C6 v3): [PORTING.md](../PORTING.md).

## Troubleshooting

| Problem | Fix |
|---|---|
| `File exists` or a test stopped halfway | `make reset`, then run it again |
| `setup.sh` says CAKE or netem missing | `sudo apt-get install -y linux-generic && sudo reboot`, then `sudo ./setup.sh` |
| Evaluator page does not open from the host | use the VM's address, not localhost; check `ip -br addr` in the VM |
| `make test` fails only on the report test | `pip install -r requirements-dev.txt` (matplotlib) |
| Results look noisy | close other apps on the host; use 3+ rounds, not one |
| `h2h` test skipped | `./tools/get_cake_autorate.sh` (downloads cake-autorate, GPL-2.0, into git-ignored `third_party/`) and `sudo apt-get install -y fping` |
