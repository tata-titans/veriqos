# VeriQoS architecture

VeriQoS runs on the home gateway (an Ubuntu laptop router today; the same code targets OpenWrt and the
network-namespace lab). Only the config file changes between the three. Everything below is in this repo.

## Components by layer

```mermaid
flowchart TB
  subgraph UI["User interface"]
    direction LR
    USER(("User / operator"))
    DASH["Dashboard<br/>dashboard.html, dashboard-v2.js, queues.html"]
    CLI["./vq CLI"]
    API["HTTP API<br/>/status /metrics /intent /policy /export ..."]
    USER --> DASH & CLI
    DASH & CLI <--> API
  end

  subgraph ANA["Analytics"]
    direction LR
    QT["qtelemetry.py<br/>CAKE tin + rule counters"]
    PRI["priority.py<br/>priority ledger"]
    RC["runctx.py<br/>fairness, adaptation, export"]
    REP["run_experiment.py, make_report.py,<br/>tools/ctrl01_live_check.py"]
  end

  subgraph DATA["Data"]
    direction LR
    HB["state_dir<br/>heartbeat, corrections, logs"]
    SQL["history.sqlite<br/>1 s samples + events"]
    JL["results/<br/>metrics, decisions, flows (.jsonl)"]
  end

  subgraph EDGE["Edge: Linux gateway"]
    direction TB
    subgraph CTRL["veriqos/controller.py"]
      direction LR
      PROBE["Speed checker<br/>ICMP timestamps / lab echo"]
      FW["Detector<br/>flowwatch.py + classifier.py"]
      POL["Policy engine<br/>limits, intent, auto-protect"]
      SC["Self-checker + guards<br/>keep / roll back"]
      MARK["marker.py + runner.py<br/>nft or tc, local or SSH"]
      PROBE --> POL
      FW --> POL
      POL --> SC --> MARK
    end
    INV["inventory.py<br/>iw, dnsmasq leases, ip neigh"]
    WD["watchdog.py<br/>separate process"]
    subgraph KERNEL["Kernel data path"]
      direction LR
      CAKED["CAKE, download<br/>down_dev egress"]
      NFT["nftables inet veriqos<br/>priority marks"]
      CAKEU["CAKE, upload<br/>up_dev egress"]
    end
    MARK -- "tc qdisc change, nft rules" --> KERNEL
    WD -- "safe limits, clear rules" --> KERNEL
  end

  subgraph DEV["Device layer: home LAN"]
    direction LR
    C1["Phones / laptops / TVs<br/>Wi-Fi hotspot clients"]
    CP["Optional client probe<br/>tools/vq_client_probe.py"]
  end

  subgraph NET["Network"]
    direction LR
    WAN["ISP line<br/>real, or netem in the lab"]
    REF["Reflectors<br/>1.1.1.1, 9.9.9.9, ..."]
  end

  DEV <-- "traffic" --> KERNEL
  KERNEL <-- "traffic" --> NET
  PROBE -. "delay probes" .-> REF
  FW -. "header capture" .-> KERNEL
  CP -. "RTT reports" .-> API

  CTRL -- "heartbeat, 1 s samples, decisions" --> DATA
  WD -. "watches heartbeat" .-> HB
  KERNEL -- "counters" --> QT
  DATA --> ANA
  INV --> API
  ANA --> API
```

| Layer | What runs there | Files |
| --- | --- | --- |
| Device | Home clients; an opt-in probe that reports raw RTT samples to the gateway | `tools/vq_client_probe.py`, `veriqos/clientprobe.py` |
| Edge | CAKE shapers, nftables priority marks, the controller, the watchdog and the device inventory | `veriqos/controller.py`, `marker.py`, `runner.py`, `watchdog.py`, `inventory.py`, `router/veriqos-router.sh` |
| Network | The ISP line and the public servers used to measure delay | `veriqos/config.py` (`probe`), `tools/check_reflectors.py`; lab: `lab.sh`, `line/line.py`, `veriqos/probe.py` |
| Data | Heartbeat and corrections in `state_dir`, SQLite history, per-run JSONL logs | `veriqos/history.py`, `results/` (gitignored) |
| Analytics | Queue telemetry, priority ledger, fairness and adaptation metrics, A/B reports | `qtelemetry.py`, `priority.py`, `runctx.py`, `run_experiment.py`, `make_report.py`, `tools/` |
| User interface | Dashboard pages, HTTP API, `./vq` CLI | `dashboard.html`, `dashboard-v2.js`, `queues.html`, `vq` |

## Control loop

One decision, from measurement to receipt. A user intent, an auto-protect candidate from the detector,
and a limit change all go through the same self-checker.

```mermaid
sequenceDiagram
  autonumber
  participant P as Speed checker
  participant D as Detector
  participant E as Policy engine
  participant S as Self-checker
  participant K as Kernel (CAKE + nft)
  participant H as History / ledger
  participant U as Dashboard / API

  loop every 50 ms
    P->>E: one-way delay, loss per direction
  end
  loop every 2 s
    D->>E: flows labelled interactive / video_call / bulk / unknown
  end
  U->>E: POST /intent {hosts, minutes <= 120}
  E->>S: proposed change (new limit or priority rule)
  S->>K: tc qdisc change / nft rule set
  K-->>S: rule read back, packet counters
  Note over S: measure for a few seconds
  alt delay worse or priority lane dropping
    S->>K: undo
    S->>H: receipt: rolled back
  else
    S->>H: receipt: kept
  end
  H-->>U: graphs, receipts, priority ledger
  Note over K: watchdog applies safe limits if heartbeat stops for over 2 s
```

## Deployment modes

| Mode | Config | Line | Delay measurement | Priority back-end | Capacity estimate |
| --- | --- | --- | --- | --- | --- |
| Lab (namespaces) | `configs/lab.json` | netem, set by `lab.sh wan` | Own echo server: exact one-way delays and speed bursts | `tc` u32 | Packet-train estimate (download only) |
| Live lab | `configs/live.json`, `lab-realmode.json` | Real internet, optional emulated cap | ICMP timestamps or echo server | `tc` | As above when the echo server is used |
| Ubuntu laptop router | `configs/laptop-router.json` (generated, gitignored) | Real line; NetworkManager hotspot does NAT | ICMP timestamps to public reflectors | `nft` | **Not available**: no independent capacity measurement |
| OpenWrt | `configs/openwrt.example.json` | Real line | ICMP timestamps | `nft` | **Not available** |

The controller can also drive a remote router's kernel through `runner.py`'s `ShellRunner` (one SSH
shell), so the analytics can run off-box while shaping stays on the router.

## Boundaries and known gaps

- **Trust boundary.** The API and dashboard have no authentication. `api_bind` must stay on the LAN
  address. Nothing reads payload; the detector copies the first 80 bytes of each packet (headers only).
- **Capacity estimation** works only with the lab echo server, and only for download. Real-router mode
  infers line changes from delay alone.
- **Per-device queue depth** is unavailable: CAKE reports counters per class (tin), shared by every device in it.
- **Wi-Fi driver queues** are outside VeriQoS's view. If the hotspot is slower than the internet line, the
  queue forms there.

See [LIMITATIONS.md](../LIMITATIONS.md) and [DASHBOARD_METRICS.md](DASHBOARD_METRICS.md) for details.
