# Dashboard metric-to-source map

Every number on the dashboard names where it was counted. This page is the reference for the Ubuntu gateway (`wlo1` or `enx…` = WAN, `ap0` = LAN hotspot run by NetworkManager in shared mode). The lab uses the same code with `lan0` / `wan0`.

The page keeps the live numbers (latency, jitter, loss, download, upload, queue, fairness, call quality) at the top and groups the rest in tabs:

| Tab | What it holds |
| --- | --- |
| **Overview** | Live lag and speed graphs, "Prioritise my call", the classifier switch, the rollback demo and the decision receipts. |
| **Devices** | Device list; click a device for its flows, each flow's label and confidence, and a "correct…" menu. |
| **Queues** | CAKE backlog (queue depth), delay, drops and ECN per class and direction, and who got priority and why. |
| **Comparison** | Baseline vs VeriQoS from a finished A/B test run (`/abtest/compare`, read from the run's `report_phases.csv`): one dot per round, the bar is the median. A run still going is refused, so its arms stay hidden. If the run folder holds `RUN_NOTES.txt`, it is shown as a "don't quote" warning. |
| **History** | 10 min, 1 hour or 1 day of latency, speed, queue lag and loss. |
| **Diagnostics** | Capacity estimate and rate control, adaptation after line steps, fairness and starvation, controller health and CPU, test run marks, export. |

The tab is kept in the address (for example `http://10.42.0.1:8080/#queues`). The legacy `/queues` page is still served and is linked from the Queues tab as raw kernel rules and counters.

Labels used on the page:

| Label | Meaning |
| --- | --- |
| **Measured** | Read from a kernel or driver counter, or timed by a probe, at the point named. |
| **Observed** | Counted from packets the detector saw. It covers only internet traffic, at the capture point named. |
| **Estimated** | Computed from measured values with a stated method. It is not a direct reading. |
| **Configured** | A setting (plan speed, CAKE limit requested by the controller). |
| **Unavailable** | No usable sample. The reason is shown. It is never drawn as 0. |
| **Shared** | A CAKE class counter. It sums every device in that class. |

## 1. Devices

| Field | Source | Collected by | Notes |
| --- | --- | --- | --- |
| Connected now | `iw dev ap0 station dump` (associated + authorized stations) | `inventory.py`, every 2 s, own thread, 2 s timeout | If `iw` is missing or the LAN is not Wi-Fi (lab `lan0`), the tile says **Observed devices** and counts devices with recent traffic, a lease or a reachable neighbour entry. |
| Active | Device rate ≥ 50 kbit/s in either direction in the last 10 s | `inventory.py` | Rate source as below. |
| Recently seen | Not associated, but seen in the last 10 min via neighbour table, lease renewal or traffic | `inventory.py` | |
| Name | User alias (`state_dir/aliases.json`) → DHCP lease hostname → MAC | dnsmasq lease file `/var/lib/NetworkManager/dnsmasq-ap0.leases` | Lease path is configurable (`inventory.leases`). |
| IP addresses | `ip -j neigh show dev ap0` (IPv4 ARP + IPv6 NDP), lease file, detector flows | `inventory.py` | IPv4 and IPv6 are merged into one row **only when the neighbour table maps both to the same MAC**. An address seen only in flows stays in its own row, marked *identity not verified*. |
| Download / upload Mbit/s | **Preferred:** `iw` station `tx bytes` (AP → device) and `rx bytes` (device → AP), delta per 2 s | `inventory.py` | Counted in mac80211 for that station. Download is counted after the CAKE download queue on `ap0` (frames handed to the radio, not ACK-confirmed). Upload is counted when the AP receives it, before the CAKE upload queue on the WAN. Includes LAN traffic to the gateway itself (dashboard, probes). |
| | **Fallback:** detector flow rates (IP length field) | `flowwatch.py` | Captured on the WAN side. Download is **observed traffic upstream of the download queue**; upload is captured after the upload queue. Internet traffic only. |
| Bytes in window, share | Sum of the per-sample byte deltas above, over the selected window | `history.py` table `device_samples` (one row per device per 5 s) | Counter resets (re-association, restart) leave a gap instead of a negative or doubled value. Share = device bytes ÷ bytes of all devices counted by the same source in the same window. |
| Priority status | Controller state (manual intent, auto rules) + nftables rule counters | `controller.py`, `qtelemetry.py` | Shown per flow and per rule, not only per device. |

## 2. Device detail

| Field | Source | Notes |
| --- | --- | --- |
| Client probe: client → gateway, client → internet | Opt-in `tools/vq_client_probe.py` on the test client. It runs the OS `ping` (1 per second per target, 10 per report) and posts raw RTT samples to `POST /client-probe`. | The gateway attributes a report to the device by the HTTP source address, never by a name in the report. It computes median, p95, jitter (mean absolute change between consecutive replies, RFC 3550 style) and loss itself. |
| Gateway → device ping | `ping -c 2` from the gateway on request | LAN link only. |
| Gateway probe (latency, jitter, loss on the tiles) | Controller ICMP reflector probes (real router) or lab echo server | Labelled **gateway-wide**: it is the gateway's own path, not a device's. |
| Flows | `flowwatch.py` 2 s windows: label, detector score, matched rules (packet size, rate, timing regularity, bursts, both directions), user correction, effective label | Header fields only. |
| Flow priority | Matched against the controller's active rule set (host, protocol, port) and confirmed by the nftables rule counter | |

## 3. Queues (CAKE)

Source: `tc -s -j qdisc show dev <dev>`, read once a second by the existing metrics tick (no extra reads), parsed by `qtelemetry.py`. Field names were checked against real kernel output (iproute2 5.15, fixtures in `tests/data/kernel/`).

| Field | Kernel field | Notes |
| --- | --- | --- |
| Active qdisc, mode, host isolation, NAT | `kind`, `options.diffserv`, `options.flowmode`, `options.nat` | `dual-dsthost` (download) / `dual-srchost` (upload) is per-host fairness. |
| Configured limit (kernel) | `options.bandwidth` (bytes/s) | Compared with the controller's limit: the page says whether they match. |
| Throughput per class | Δ`tins[i].sent_bytes` / Δt | Bytes dequeued by CAKE (after the queue). |
| Backlog per class | `tins[i].backlog_bytes` | Bytes at sample time. 0 = measured empty. CAKE reports packets only for the whole qdisc (`qlen`), not per class. |
| Delay per class | `tins[i].avg_delay_us`, `peak_delay_us`, `base_delay_us` | CAKE's own EWMA sojourn-time statistics for that class (kernel). |
| Drain-time estimate | backlog × 8 ÷ rate | **Estimated.** Range from the whole limit (`options.bandwidth`, class alone) to the class threshold (`tins[i].threshold_rate`, class contended). |
| Interval drops / ECN marks | Δ`tins[i].drops`, Δ`tins[i].ecn_mark` | Per sample interval. A counter that goes down (qdisc replaced) starts a new baseline. |
| Per-device queue depth, drops, wait | **Unavailable** | CAKE isolates hosts but exports no per-host counters. See §6. |

Class names (diffserv4): index 0 Bulk (1:1), 1 Best Effort (1:2), 2 Video (1:3, the priority lane), 3 Voice (1:4).

## 4. Priority ledger ("Who got priority and why?")

| Stage | Confirmed by |
| --- | --- |
| Requested | Controller API call (manual) or detector candidate (automatic) |
| Rule installed | nftables: a rule with comment `<group> r<id>` read back from `nft -j list table inet veriqos`. With the `tc` marker (lab), the controller's accepted command is shown and the stage says *not read back*. |
| Matching traffic observed | That rule's nftables packet counter increased |
| Kept / rolled back | The self-checker receipt (delay before and after, priority-lane loss) |
| Expired / cancelled / switched off / released | Controller state change with its receipt |
| Skipped (automatic) | The detector rule that was not met: confidence below 0.60, fewer than 2 stable windows, guard pause, safe mode, change in progress, flow limit, feature disabled |

Thresholds shown on the page come from `GET /settings`, which reads the controller's live constants.

## 5. Diagnostics and export

| Field | Source |
| --- | --- |
| Controller limit | Controller state; kernel value from `options.bandwidth` |
| Capacity estimate | Lab: packet-train estimate (`line_estimate`). Real router: **Unavailable** (no train server). |
| Configured line (lab) | Line laptop / `line.py` setting (`/line`) = emulated line speed |
| Known line step, test phase, load start | `POST /run/event` from the test harness or the dashboard |
| Adaptation time | Time from a known line step to the first second when the controller limit is at or below the new line speed and stays within 70–100 % of it for 5 s. **Estimated** from 1 s samples. |
| Limit changes per minute | Count of controller limit changes over the last 5 min |
| Fairness | Jain's index over detector-labelled downloads (**Observed**), number of contributing devices, slowest download, slowest 1 s rate, seconds stalled. Bulk-floor status shows *demand confirmed* only when the harness posts the downloading devices. |
| Health | Heartbeat file age, detector window age and error, probe reply age, controller CPU (`getrusage`) and RSS (`/proc/self/status`), watchdog fallback/recovery from `watchdog.jsonl` |
| Export | `GET /export?window=10m&format=json|csv`: samples with units, source and data kind (real / emulated / replayed) per column, sample counts and gaps |

## 6. Measurement limits and proposed per-device queue instrumentation

CAKE's per-host fairness keeps per-host state in the kernel but exports only class totals. The dashboard therefore cannot show exact per-device backlog, drops or queue wait, and says so.

Proposed instrumentation (not built, cost not measured):

1. Attach a small eBPF program at `tc` egress on `ap0` and the WAN. On enqueue it stores `skb` → (host, timestamp, length) in a hash map. A kprobe or `fexit` on CAKE's dequeue and drop paths looks the packet up and adds sojourn time, bytes and drops to a per-host map. The dashboard reads the per-host map once a second.
2. Expected cost: two hash-map operations per packet. At this gateway's rates (≈ 2 000 packets/s at 20 Mbit/s with full-size packets) we expect well under 1 % of one core, but this must be measured on the laptop before use. It needs `CAP_BPF`, kernel BTF, and a CAKE build that exposes stable probe points.
3. Simpler partial option: per-host `nft` counters in the forward path give exact per-device bytes **before** the queue. Comparing them with the station `tx bytes` **after** the queue gives a per-device in-flight estimate, but Wi-Fi retries and local traffic blur it, so it would be labelled Estimated.

Testing: see [DASHBOARD_TESTING.md](DASHBOARD_TESTING.md) for the lab check, the hardware run and what has been verified where.
