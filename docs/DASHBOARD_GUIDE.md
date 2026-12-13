# The dashboard: what each page and panel shows

The controller serves the dashboard itself (no extra web server, no internet needed). On our gateway it is at
`http://10.42.0.1:8080/` and every device on the home network can open it. In the lab it runs inside the router
namespace. The Evaluator started by `sudo ./evaluate.sh` serves only the Evaluator page.

The API and pages have **no login**: keep them on the home LAN. Every number on screen comes from a measured source
listed in [DASHBOARD_METRICS.md](DASHBOARD_METRICS.md), which also says whether it is measured, configured or
estimated.

The left sidebar has four pages: **Dashboard**, **Dataset recording**, **A/B test** and **Demo test**.

## 1. Dashboard (`/`)

Top to bottom:

| Panel | What it shows | Where the data comes from |
|---|---|---|
| **Lag added by the line** | Delay above normal, 20 times a second, download and upload. A 15 ms line marks where calls start to notice | The speed checker's one-way delay probes |
| **Download speed and VeriQoS limit** | Real throughput vs the limit VeriQoS has set. The limit should sit just under the line speed | Interface byte counters; the controller's limit |
| **Prioritise my call** | Pick a device and minutes (1-120), press the button. Shows the active intent, time left, and the guards' state. Cancel any time | `POST /intent`; the priority ledger |
| **Decision receipts** | Every change: what, why, lag before and after, and **kept** or **undone** (rolled back). Click to open the full receipt | `decisions.jsonl` |
| **Devices** | Devices connected now (name, address, traffic, the label of their busiest flows), local latency. Click a device for its detail: flows, labels with confidence and reasons, its queue view, "this is not a call" correction | DHCP leases, neighbour table, conntrack, the detector |
| **Queues** | CAKE queue depth (backlog), delay and drops per lane (Bulk, Best effort, Video, Voice), download and upload, over 10 min / 1 hour / 1 day | `tc -s qdisc` (the raw rules and counters are on `/queues`) |
| **Baseline vs VeriQoS** | The latest A/B run on this gateway: rounds as dots, median as a bar, VeriQoS off (grey) vs on. One run on one network: a description, not a general claim | The A/B test's `report.md` |
| **History** | Latency (average and worst second), jitter, loss, throughput over 10 min / 1 hour / 1 day | Local SQLite history (optional `"history"` path in the config) |
| **Link capacity and rate control** | Throughput after the queue (measured), the VeriQoS limit (configured) and the capacity estimate (estimated, or the emulated line's real value in tests). Ticks mark limit changes | Controller ticks; `wan_cap.sh` state |
| **Fairness and starvation** | Jain's fairness index between detector-labelled downloads, and whether the bulk-floor guard is holding | Detector flows; CAKE per-lane counters |
| **Controller and watchdog health** | Controller mode (and any change being verified), heartbeat age (the watchdog trips after 2 s), last speed-checker reply, detector state and CPU, controller CPU (% of one core) and memory, last watchdog fallback | Heartbeat file, `/proc`, `watchdog.jsonl` |
| **Test run marks** | Mark the test phase (idle baseline, mixed load, call + download, line step, recovery, rollback test) and known line steps, so they show on the graphs and in the export | `POST /run/event` |
| **Test context and export** | Download the last 10 min / hour / day as JSON or CSV: 1 s samples with unit, source and kind (real, emulated, replayed) per column, gaps, and every receipt and mark | `GET /export` |

When the controller is not shaping (the standalone monitor, `python3 veriqos/linemon.py`, on a laptop that is only a
client of someone else's router), the page explains why there are no device or priority controls: traffic of other
devices never passes through that laptop.

## 2. Dataset recording (`/dataset`)

Records labelled sessions for the classifier from any device on the home network, with no terminal. How and why:
[DATASET_AND_MODEL.md](DATASET_AND_MODEL.md).

| Panel | What it does |
|---|---|
| **Record a session** | Pick the device (this device is preselected), start the activity on it, then tap its use case (Video call, Voice call, Online game, Video streaming, Music, Download / upload) the moment it is really running. Suggested minutes count down; it stops by itself |
| **Recording now** | Countdown per device, packets seen, a warning if the device sent nothing for 10 s, "Stop · something went wrong" |
| **Recorded so far** | Sessions and hours per use case against the targets |
| **Saved sessions** | Every session with "Mark bad" (kept, labelled `skip`) and "Delete" (moved to `deleted/`, can be moved back) |
| **Terminal recorder** | Live view of `ml/record_session.py` when a planned day is recorded from the terminal |

Only header fields are kept and remote addresses are replaced with a keyed hash (see the dataset guide). Sessions are
saved on the gateway in `dataset_dir` (default `~/veriqos-data`), never uploaded anywhere.

## 3. A/B test (`/test`)

Runs a test where the same devices take turns with different setups (VeriQoS off = the normal router queue, plain
CAKE at a fixed speed, VeriQoS, VeriQoS + ML detection, VeriQoS + "Prioritise my call").

| Panel | What it does |
|---|---|
| **This device** | Each test device opens `/test` and taps its role: Call, Download, YouTube (1-3), Game. The call role runs a small delay probe; the download role runs a 4-stream download in the page |
| **Set up and start** | Pick a preset (one laptop, intent, classifier, four-arm, line drop ...), the setups, rounds and phase length, the emulated line cap. Shows the pass rule before starting |
| **Test status** | Phase N of M, which setup is on, time left, live numbers per device, red alerts if a device stops sending |
| **Rate a phase** | Optional 1-5 rating by the person using a device (off by default) |
| **Latest test / Results** | The report for each run, the WebRTC dump upload (the call or game laptop's `chrome://webrtc-internals` export, which gives the app's own round trip, freezes and bitrate), and a zip of all files |
| **Tests so far** | Every test we ran and analysed: date, kind (real / lab / offline), setup, result vs the normal router, detection, priority, what went wrong, verdict. Kept by hand in `veriqos/test_history.json` |

Setups rotate between rounds so no setup always gets the "good" minutes of a mobile line. The first 30 s after each
switch are not scored.

## 4. Demo test (`/demo`)

Four cards used for our video: the case brief's three tests (each opens the Evaluator) and the cloud game test.

- **Evaluator** (`/evaluate`): the brief's three scenarios, LAB or REAL, normal router (left) vs VeriQoS (right),
  optional plain CAKE column. Live charts while running, a card per round, an overall result with the pass rule. Each
  REAL result card has "Upload WebRTC dump". Full guide: [EVALUATOR.md](EVALUATOR.md).
- **Cloud game** (`/cloudgame`): one to four players each run a cloud game (Xbox Cloud Gaming in Chrome) plus a
  background download while the emulated line goes 50 → 10 → 50 Mbit/s. Setups: normal router, plain CAKE fixed,
  VeriQoS, VeriQoS + ML. Results view with charts per player. Guide: [CLOUD_GAME_2P_TEST.md](CLOUD_GAME_2P_TEST.md).

The demo pages do not show the live traffic labels, so a viewer is not misled by a single wrong label mid-run. The
labels are on the main dashboard's device detail.

## 5. Queues (`/queues`)

The raw view behind the Queues panel: devices and local latency, flows with estimated use, CAKE's per-lane counters
and the exact `tc`/`nft` rules in force, the priority evidence (bytes and drops in the priority lane) and recent
decisions.

## Command-line equivalent

`./vq` talks to the same API: `status`, `flows`, `intent <device> <minutes>`, `cancel`, `correct <device or flow>
<label>`, `log`, and the demo commands `bad-change` / `auto`. Run `./vq` with no arguments for the list.
