# Dashboard testing (devices, queues, priority, diagnostics)

How to check the dashboard against the kernel, in the namespace lab and on the Ubuntu gateway laptop.
Every value on the page is labelled with where it comes from; the full map is in
[DASHBOARD_METRICS.md](DASHBOARD_METRICS.md).

## What has been verified, and where

| Check | Fixtures (unit tests) | Namespace lab (real CAKE + nftables, emulated line and clients) | Gateway laptop + real Wi-Fi |
|---|---|---|---|
| Idle client stays listed and counted | synthetic `iw` dump: idle associated phone counts as connected | PASS: idle client listed in every snapshot (lab has no Wi-Fi, so it shows as Observed, then Recently seen after 60 s) | not run yet |
| Download and upload rates independent | PASS | PASS: download client 15.8 down / 0.35 up Mbit/s | not run yet |
| IPv4 + IPv6 in one row only when verified | PASS (neighbour table, same MAC) | PASS: 10.0.1.31 + fd00:1::31 + link-local, linked by MAC | not run yet |
| Manual priority requested → installed → traffic → kept → expired | PASS | PASS, scope "all UDP of 10.0.1.31" | not run yet |
| Controlled rollback with before/after | PASS | PASS: pushed 24 Mbit/s on a 20 Mbit/s line, delay 2 → 38 ms, rolled back after 1.6 s | not run yet |
| Queue panel vs `tc -s -j qdisc show` | PASS (real CAKE captures in `tests/data/kernel`) | PASS: 140 direction samples, 0 mismatches (6 limit changes between the two reads, confirmed by the decision log) | not run yet |
| Known line step and adaptation time | PASS | PASS: 20 → 10 Mbit/s settled in 1.0 s, 10 → 20 in 1.8 s | needs a known cap (see below) |
| Client probe (client → gateway, client → internet) | PASS | PASS: gateway median 0.47 ms, internet median 23.9 ms, 0 % loss | not run yet |
| Watchdog / heartbeat / CPU | – | PASS: heartbeat 0.07 s, CPU 5.8 % of one core, RSS 39 MB | not run yet |
| CSV / JSON export with units, sources, gaps | PASS | PASS: 130 rows, 13 events, no gaps | not run yet |
| Page in a browser (desktop 1366 px and phone 390 px) | – | PASS on a replay of the lab run: selection and open panels survive refreshes, no horizontal scroll, no console errors | not run yet |

Wi-Fi association (`iw dev ap0 station dump`), DHCP leases and the per-device Wi-Fi byte counters have only been
checked against synthetic fixtures. They need the hardware run below.

## 1. Namespace lab (no hardware)

```bash
sudo ./tools/dashboard_lab_check.sh ~/vq-lab            # or: ./tools/userns.sh ./tools/dashboard_lab_check.sh ~/vq-lab
python3 tools/dashboard_check_report.py ~/vq-lab        # PASS / FAIL / SKIP per check, with the evidence
python3 tools/dashboard_replay.py ~/vq-lab --port 8099  # then open http://127.0.0.1:8099/ (data marked REPLAYED)
```

About 2.5 minutes. Three emulated clients with their own MAC addresses: 10.0.1.31 in a video call (+ IPv6),
10.0.1.32 downloading (iperf3 -R, 4 streams), 10.0.1.33 idle. Scenario: baseline → download → 1-minute manual
priority for the call → bad limit pushed (must roll back) → line 20 → 10 → 20 Mbit/s.

## 2. Gateway laptop (during an agreed maintenance window)

Deploy the branch on the gateway checkout:

```bash
cd ~/veriqos && git fetch origin && git checkout <branch> && git pull
sudo cp -r /run/veriqos/logs ~/vq-logs-before-$(date +%F-%H%M)     # keep the old logs
sudo ./router/veriqos-router.sh stop configs/laptop-router.json
sudo ./router/veriqos-router.sh start configs/laptop-router.json
```

No config change is needed: the device inventory reads `ap0` (the `lan_dev`) and
`/var/lib/NetworkManager/dnsmasq-ap0.leases` by default. To point it elsewhere, add
`"inventory": {"leases": "/path/to/leases"}`; `"inventory": {"enabled": false}` turns it off.

Check the sources the page uses (each should print data; save them as fixtures if they look different from
`tests/data/kernel`):

```bash
iw dev ap0 station dump
ip -j neigh show dev ap0
cat /var/lib/NetworkManager/dnsmasq-ap0.leases
tc -s -j qdisc show dev ap0; tc -s -j qdisc show dev wlo1      # use the USB interface (enx…) if the iPhone is on USB
sudo nft -j list table inet veriqos
```

Open `http://10.42.0.1:8080/` on a client. With three clients on VeriQoS-Lab (one in a call, one downloading,
one idle phone with the screen on), check:

1. The idle phone is counted under **Connected now (Wi-Fi association)** and stays there.
2. The download row shows a high download and a small upload rate; the detail panel says the rate comes from the Wi-Fi station counter.
3. A device with both IPv4 and IPv6 shows one row only when the identity note says the gateway linked them.

Optional client probe on the call laptop (about 100 bytes/s; stop with Ctrl+C):

```bash
python3 tools/vq_client_probe.py --gateway 10.42.0.1 --internet 1.1.1.1 --api http://10.42.0.1:8080
```

Record the run on the gateway (read-only; GET requests and kernel reads only):

```bash
sudo python3 tools/dashboard_record.py --api http://10.42.0.1:8080 --out ~/vq-run --duration 300 --tc ap0,wlo1 --nft
```

During the 5 minutes:

- Manual priority with expiry: on the call laptop's row press **Prioritise UDP 30 min**, or for a 1-minute test
  `curl -s -X POST http://10.42.0.1:8080/intent -H 'Content-Type: application/json' -d '{"hosts":["<call laptop IP>"],"minutes":1,"who":"test"}'`.
- Rollback: while the download runs, press **Push a bad setting** (the receipt must say ROLLED BACK).
- Mark the phases with the **Test run marks** card on the **Diagnostics** tab (phase, load start/stop) so they appear on the graphs and in the export.

Then:

```bash
sudo cp /run/veriqos/logs/decisions.jsonl ~/vq-run/
python3 tools/dashboard_check_report.py ~/vq-run --call <call IP> --call6 <its IPv6> --download <download IP> --idle <idle phone IP>
```

The queue check compares the panel with the raw `tc` read taken 1–2 s later. The controller can change the limit
several times a second, so a different limit counts as a mismatch only when neither a later dashboard sample nor
`decisions.jsonl` shows the raw value.

**Known line step on the real line:** the iPhone line has no known capacity, so adaptation time is only
measured in the lab, or with a cap you set yourself (for example a line laptop) and mark in the **Test run marks** card
before you change it.

## What is measured per device, and what is not

| Per device | Status | Source |
|---|---|---|
| Wi-Fi association, signal, link rates | measured | `iw dev ap0 station dump` |
| Download / upload rate and bytes | measured | Wi-Fi station counters (after the CAKE download queue, before the upload queue); without them, detector flows (internet traffic only, labelled observed) |
| Share of measured gateway traffic | computed | sum of the same source over all devices |
| Latency, jitter, loss to gateway and internet | measured, opt-in | client probe; the gateway's own probe is shown separately as gateway-wide |
| Flows, type, detector score and factors, protection | measured | detector + nftables rule read-back |
| Queue backlog / delay / drops per device | **unavailable** | CAKE exports per class only. Proposed eBPF instrumentation and its cost: DASHBOARD_METRICS.md section 6 |

## Remaining gaps

- No per-device queue depth (see above). The Queue view shows the shared class counters, labelled shared.
- The lab has no Wi-Fi, so association-based counting and Wi-Fi counters are only fixture-tested.
- No capacity estimate on the real router (the lab estimate uses the lab echo server).
- Wi-Fi driver and firmware queues below CAKE are invisible to `tc`.
- `iw` byte counters count frames handed to the driver, not ACK-confirmed delivery.
- Self-checker finding from the lab: a pushed limit far above the real line was **kept** when the line could not
  fill it (busy check is relative to the new limit, so the line looked idle and delay was not judged). Pushing
  20 % above the line is rolled back correctly. Possible fix: judge "busy" against the limit before the change.
