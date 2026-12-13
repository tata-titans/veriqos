# Tester guide: how to use VeriQoS

This guide is for anyone who downloads the repository and wants to check our claims or try VeriQoS on their own
network. It runs on **Linux**. Commands use Debian/Ubuntu's `apt` where a package is installed; on other
distributions install the same packages with their package manager.

## What you can reproduce

| | What you get | Right after cloning? | What it needs | Will you get our numbers? |
|---|---|---|---|---|
| [1. Offline tests](#1-offline-tests) | 270+ tests of the controller, detectors, guards, reports and pages | **Yes** | Python 3.10+, any OS | Yes: all pass |
| [2. The brief's three scenarios (LAB)](#2-the-briefs-three-scenarios-lab) | Normal router vs VeriQoS side by side in a browser, on an emulated line | **Yes** | Linux with root, kernel modules CAKE + netem + veth; `iproute2`, `iperf3`, `ethtool`, `python3`, `python3-matplotlib` (`setup.sh` installs them) | The same pattern and pass/fail; the milliseconds depend on your CPU and VM |
| [3. Lab from the command line](#3-lab-from-the-command-line) | Every scripted experiment (rollback, watchdog, IPv6, detector ...) and its report | **Yes** | same as 2 | same as 2 |
| [4. Run our ML model on your own traffic](#4-run-our-ml-model-on-your-own-traffic) | What the rules and our model call each flow in a capture, and whether they would prioritise it | **Yes** | Python 3 only; a `.pcap`/`.pcapng` capture (e.g. from `tcpdump`) | Your traffic, your answer. The model was trained on our devices and apps |
| [5. VeriQoS on a real network](#5-veriqos-on-a-real-network) | The live gateway, dashboard, "Prioritise my call", REAL tests with real devices | Needs hardware | A Linux computer with two network interfaces as the home router, an internet line, test devices | Similar direction, not identical: your line, Wi-Fi, devices and apps differ from ours ([ARCHITECTURE_AND_SETUP.md](ARCHITECTURE_AND_SETUP.md)) |
| [6. Retrain the ML model](#6-retrain-the-ml-model) | A new model file from labelled recordings | Needs data | Labelled recordings. **Our raw dataset is not in the repository** (privacy: it describes team members' devices and use); record your own with the same tools | Your own model; our training steps and checks are reproducible on your data |

**LAB** numbers come from an emulated line (netem) and scripted traffic. **REAL** numbers come from real devices and
the real internet. Every result we report says which it is ([TESTING.md](TESTING.md)).

### Check your machine first (for 2, 3 and 5)

```bash
uname -r                                          # any current kernel
sudo modprobe sch_cake && sudo modprobe sch_netem && sudo modprobe ifb && echo "kernel OK"
command -v tc nft iperf3 python3 >/dev/null && echo "tools OK"
nproc; free -g                                    # 2+ CPU cores and 4 GB RAM recommended for the lab
```

If a module is missing on Ubuntu: `sudo apt-get install -y linux-modules-extra-$(uname -r)` (or `linux-generic`
and a reboot). WSL2 and containers usually lack these modules; use a full VM.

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

## 2. The brief's three scenarios (LAB)

The Evaluator page turns the three illustrative scenarios of the case brief into tests anyone can run:

| Test | Brief scenario | LAB version |
|---|---|---|
| 1 | A large download starts during a video conference | steady 100/20 Mbit/s line; call + 2.5 Mbit/s video; 8-stream download from 10 s |
| 2 | WAN drops from 100 to 20 Mbit/s | 100 → 20 Mbit/s at 30 s, back at 60 s; call + 8-stream download |
| 3 | Three TVs stream while a game needs low lag | call, game, 3 TVs, PC download; line 100 → 20 → 100 |

### Get a Linux machine

Any Linux machine where you have root works (we tested Ubuntu 22.04 and 24.04). On a Mac or Windows PC, use a
VM. With
[Multipass](https://multipass.run) (Mac, Windows, Linux):

```bash
multipass launch 24.04 --name veriqos --cpus 4 --memory 4G --disk 20G
multipass shell veriqos            # everything below runs inside the VM
```

UTM, VirtualBox, VMware or a cloud VM work the same way.

### Install and start

```bash
sudo apt-get update && sudo apt-get install -y git make
git clone https://github.com/tata-titans/veriqos.git && cd veriqos
sudo ./setup.sh           # once, a few minutes (apt); must end with "ALL CHECKS PASSED"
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

## 4. Run our ML model on your own traffic

No router and no root needed: `tools/classify_pcap.py` replays a capture through the gateway's own detector code,
once with the rules and once with our model (`veriqos/models/own_gw2.json.gz`), using only the Python standard
library.

```bash
# capture headers only (-s 96) on your computer or a router's home side, e.g. during a video call and a download
sudo tcpdump -i <interface> -s 96 -w capture.pcap          # Ctrl-C after a minute or two
python3 tools/classify_pcap.py capture.pcap                # home side = private addresses by default
python3 tools/classify_pcap.py capture.pcap --home 192.168.1.0/24 --json result.json
```

It prints one line per flow: what the rules and the model called it in most 2-second steps, and after how many
seconds each would have put it in the priority lane ("no" = never). A call or game should be prioritised within
seconds; a download, video stream or web page should say "no". Captures from Wireshark (`.pcapng`) work too.

The model only reads packet sizes, timing and direction. It was trained on our devices and apps (Teams calls, Clash
Royale, YouTube, downloads), so other apps may be labelled differently; that is what this tool lets you check.
How the model was built and tested: [DATASET_AND_MODEL.md](DATASET_AND_MODEL.md).

## 5. VeriQoS on a real network

VeriQoS runs on the home gateway: the computer between the internet and the home's devices. Our REAL tests used a
Linux laptop as that gateway, a phone's USB tether as the internet and a Wi-Fi router in access-point mode for the
home. **Full step-by-step guide, with the architecture and how to build the same bench from any hardware:
[ARCHITECTURE_AND_SETUP.md](ARCHITECTURE_AND_SETUP.md).** In short:

```bash
sudo ./setup.sh
sudo nmcli connection add type ethernet ifname <LAN> con-name veriqos-lan ipv4.method shared   # share internet to the home side
sudo python3 tools/make_laptop_config.py --wan <WAN> --lan <LAN> --down <Mbit/s> --up <Mbit/s>
sudo ./router/veriqos-router.sh preflight configs/laptop-router.json
sudo ./router/veriqos-router.sh start configs/laptop-router.json     # dashboard: http://10.42.0.1:8080/
sudo ./router/veriqos-router.sh reset configs/laptop-router.json     # stop and remove all shaping
```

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
"real internet, emulated line cap". The REAL test procedures and pass rules, fixed before each run, are listed in
[TESTING.md](TESTING.md#real-our-gateway). What each page shows: [DASHBOARD_GUIDE.md](DASHBOARD_GUIDE.md).

Moving from a laptop to a home router (OpenWrt on a TP-Link Archer C6 v3): [PORTING.md](../PORTING.md).

## 6. Retrain the ML model

The training scripts are all here (`ml/`), but our raw recordings are not: they describe team members' devices and
what they did, so they stay off GitHub. To retrain, record your own sessions with the same tools, then follow the
same steps and checks we used:

1. Run the gateway (section 5) and record labelled sessions from the dashboard's **Dataset recording** page
   (`/dataset`): one known activity per device at a time. We recorded about 15 hours in 257 sessions.
2. On a training computer: `pip install -r ml/requirements-ml.txt`, then the commands in [ml/README.md](../ml/README.md)
   (`own_steps.py` → `own_cv.py` → `own_cv.py --final`).
3. Point the gateway at the new file: `"detect": {"ml_model": "<path>"}` in the config, or replace the default.

Recording rules, privacy and the ship rule: [DATASET_AND_MODEL.md](DATASET_AND_MODEL.md), [OWN_DATASET.md](OWN_DATASET.md).

## Troubleshooting

| Problem | Fix |
|---|---|
| `File exists` or a test stopped halfway | `make reset`, then run it again |
| `setup.sh` says CAKE or netem missing | `sudo apt-get install -y linux-generic && sudo reboot`, then `sudo ./setup.sh` |
| Evaluator page does not open from the host | use the VM's address, not localhost; check `ip -br addr` in the VM |
| `make test` fails only on the report test | `pip install -r requirements-dev.txt` (matplotlib) |
| Results look noisy | close other apps on the host; use 3+ rounds, not one |
| `h2h` test skipped | `./tools/get_cake_autorate.sh` (downloads cake-autorate, GPL-2.0, into git-ignored `third_party/`) and `sudo apt-get install -y fping` |
