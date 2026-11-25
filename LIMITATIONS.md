# Limitations (say these out loud; judges respect it)

What the lab is
- The ISP line is EMULATED with Linux netem (fixed 10 ms each way, 1000-packet buffer). Real fibre,
  cable, DSL and 4G/5G lines vary in ways netem does not copy.
- Wired only. Wi-Fi airtime, interference and driver queues are not modelled. On the laptop router,
  if Wi-Fi is slower than the internet line, the queue forms in the Wi-Fi driver where VeriQoS
  cannot see it.
- Everything runs in one VM on a laptop. CPU numbers are laptop numbers, not router numbers. An idle
  VM wakes its timers late (adds noise to idle delay); runs where the whole VM paused are left out and
  listed in each summary.
- Traffic is generated: a call-like UDP probe, a video-call-like UDP stream, TV-like TCP chunk
  fetches, iperf3 downloads. Not real Zoom / Teams / games / Netflix.

Speed checker
- Lab mode uses our own echo server (exact one-way delays + speed bursts). Real-router mode uses ICMP
  timestamps to public servers: some servers do not answer them (we fall back to ping, which cannot
  tell upload from download), they have 1 ms resolution, and there are no speed bursts, so climbing
  back after the line recovers is slower (seen in a 1-run smoke test: about 11 s vs 1.5 s; measure it).

Detector (traffic types)
- Rules on packet sizes, timing and direction only; no payload. Ports are never used to decide.
- Tested on generated traffic only. Real apps (QUIC video, cloud gaming, VPNs) may look different.
- A video call is easy to recognise on a calm line and hard on a congested one. Listening on the
  internet side (before our own queue) fixed this in the lab; behind a modem with its own big
  buffer, the pattern may already be smeared before it reaches us.
- Confidence is a rule score, not a calibrated probability.
- Python packet capture costs CPU (about 9-10% of one laptop core at 100 Mbit/s in our smoke tests,
  vs 0.3% for the controller alone). On a router this needs measuring; options: sample packets,
  use conntrack counters, or move capture to eBPF. `--no-detect` turns it off.

Control
- Shaping at home cannot stop a flood coming FROM the internet (the packets already used the ISP
  line). The guards switch the priority off; the line itself is still full.
- Bulk floor guard is unit-tested; in the lab tests so far the loss guard always acted first, so the
  floor guard has not yet fired in a live run.
- Single home, single WAN, no multi-WAN, no PPPoE overhead settings beyond CAKE's options.
- cake-autorate comparison uses cake-autorate's own defaults (its authors recommend tuning for each
  line), on the lab's single reflector. A tuned cake-autorate may do better.

Results rules
- Only numbers produced by `run_experiment.py` + `make_report.py` go on slides, with the run count.
- 1-run `--quick` results are smoke tests, not evidence.
