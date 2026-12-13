# Limitations

What VeriQoS does not do, what we have not tested, and the known issues we found in our own tests. Updated
13 Dec 2026.

## Scope of the evidence

- **One home, one mobile line.** Every REAL test ran on our Linux laptop gateway, with a phone's USB tether as the
  internet and an access point for Wi-Fi. Devices changed between sessions, but nothing has been tested in other homes,
  on other ISPs or on fixed broadband (fibre, cable, DSL).
- **Few rounds per test.** Most REAL runs have 1-5 rounds. We report them as examples and counts, not as general
  percentages. Several runs ended with "no verdict" or "NOT MET"; they are listed in `veriqos/test_history.json`.
- **Emulated line steps.** To make a line drop repeatable on real internet, `tools/wan_cap.sh` caps the download with
  netem. Real lines change in ways that cap does not copy (radio fading, cell handover, ISP-side shaping).
- **LAB is emulated.** The lab's ISP line is netem (10 ms each way, 1000-packet buffer) and the traffic is scripted:
  a call-like UDP probe, a video-call-like stream, TV-like chunk fetches and iperf3 downloads, not real apps. The lab
  runs in one VM, so idle timer noise adds a little delay.

## What shaping at home cannot fix

- **Traffic arriving from the internet has already used the line.** A flood that does not slow down (some cloud games,
  UDP streams) keeps the line's own buffer full during a drop. No router-side setting can remove that delay. VeriQoS
  detects that its cuts are useless, stops cutting and holds near the line speed, so it does not make it worse.
- **Wi-Fi queues.** If the Wi-Fi is slower than the internet line, the queue builds in the access point or the Wi-Fi
  driver, which VeriQoS does not see or shape. Our access point is a separate device.
- **Queues in the phone or modem.** On an uncapped mobile line, the queue can sit inside the phone or the ISP's
  network. VeriQoS keeps its limit just under the line to pull the queue into the router, but it can only estimate
  the line's speed.

## Speed checker (line estimate)

- On a real gateway VeriQoS asks public servers for ICMP timestamps. Some do not answer; then it falls back to ping,
  which cannot tell upload delay from download delay. In that mode only the busier direction may cut.
- A phone line's delay jumps by 15-60 ms by itself. Those bumps can look like a "line got slower" signal. Seen on a
  steady 50 Mbit/s line on 13 Dec: VeriQoS cut to about 10 Mbit/s and the download fell below its guardrail.
- Known issue (13 Dec, cloud game test): in one run VeriQoS missed a 50 → 10 Mbit/s drop (limit held at 36) because
  the "line slower" rule needs the line to have been busy at 75% of the limit first. Not fixed.
- Known issue (12 Dec): a speed probe that raises the limit just as the line drops can make the controller treat the
  new queue as "not ours" and pause cutting for up to 60 s. Not fixed.
- Without the lab's burst server, climbing back after a drop is slower. The 12 Dec recovery fix uses the arrival rate
  at the download queue as evidence, but it was checked on 2 lab runs and a few gateway rounds only.

## Priority lane and guards

- "Prioritise my call" covers **all** of a device's UDP traffic. On a laptop that also downloads over QUIC (Chrome),
  the download gets the priority too, so in our one-laptop tests QUIC was switched off in Chrome.
- On a line too slow for the protected stream, the lane loses packets and the guard switches priority off, by design.
  Since 13 Dec, lane loss in the first 30 s after a "line slower" cut is blamed on the line, not on the priority.
- The bulk-floor guard (everyone else keeps 25% of the limit) is unit-tested and has fired in live runs, but the 25%
  share is a design choice, not tuned per home.
- In our REAL tests, shaping at the right speed brought the big gains. Priority on top of that made no measurable
  difference in some runs (8 Dec) and helped in others.

## Traffic detection

- **Rules** (default): sizes, timing and direction only; scores are rule scores, not calibrated probabilities.
  In the 13 Dec three-TV test, the rules (watch-only) would have protected four TV flows and missed the cloud game.
- **ML** (`own_gw2`, optional): trained and tested on our own recordings only ([docs/DATASET_AND_MODEL.md](docs/DATASET_AND_MODEL.md)).
  Games in the training data are one mobile game; cloud gaming was labelled correctly as real-time in our live runs but
  sometimes as a video call. TCP-relayed calls come from one evening of recordings.
- Encrypted VPN traffic and new apps may look different from anything recorded.
- Python packet capture costs CPU: about 9-10% of one laptop core at 100 Mbit/s in a lab smoke test, against 0.3% for
  the controller alone. On a consumer router this needs sampling, conntrack counters or eBPF. `detect.enabled: false`
  turns it off.

## Platform

- Single home, single WAN; no multi-WAN, no PPPoE overhead tuning beyond CAKE's options.
- Tested on Ubuntu 22.04 and 24.04 (x86-64 and arm64 VMs, and the laptop gateway). Other Linux distributions with
  CAKE, IFB and nftables should work but were not tested. The OpenWrt port is planned
  ([PORTING.md](PORTING.md)), not done.
- IPv6 is shaped and marked (lab scenario `drop6`, unit tests), but has not been tested on the real gateway yet. The
  controller's CPU use on the gateway is shown on the dashboard but has not been written up as a result.
- The dashboard and API have no login. Keep them on the home LAN.
- The cake-autorate head-to-head uses its default settings on the lab's single reflector; a tuned cake-autorate may
  do better.

## What a product would need next

- Tests in several homes and ISPs (fibre, cable, 4G/5G), over days, with users' own judgement of call and game quality.
- The controller in C or eBPF on the router, with capture sampling, and measured CPU and memory on the target SoC.
- A fix for the "line slower" signal on noisy mobile lines (median over a longer window, or per-reflector agreement).
- Login and pairing for the dashboard and "Prioritise my call" API; integration with RDK-B / prplOS data models.
