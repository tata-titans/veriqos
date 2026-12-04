# Does "Prioritise my call" help? Real-network A/B test

**Question:** on a real home-style network with four apps running at once (video call, YouTube, an online game and a big download), does turning on **Prioritise my call / my device** make the call measurably better, without starving the download?

We answer it on two real WAN links, **Abhi's iPhone hotspot** and **college Wi-Fi**, with the same scripts and the same rule for both.

## How the test works

The gateway switches between three settings on a timer. We call each setting an *arm*:

| Arm | What the gateway does | API call |
| --- | --- | --- |
| `off` | VeriQoS off. CAKE is removed and the network's normal queues apply. | `POST /experiment {"mode":"none"}` |
| `auto` | VeriQoS on (CAKE + autorate), no priority | `POST /experiment {"mode":"auto"}` |
| `prio` | VeriQoS on + **Prioritise my call** for the call device | `auto`, then `POST /intent` |

- **`prio` vs `auto` is the main question**: it shows what the button adds on top of VeriQoS. `auto` vs `off` shows what VeriQoS itself does. With three arms, the two effects stay separate.
- **Repeated and alternated.** One round runs each arm once, for 2 min each. A full run is 6 rounds, and the order rotates every round. If the line slowly drifts (other hotspot users, college peak hour), the drift hits every arm equally.
- **Settle time.** The first 30 s after each switch are not scored.
- **Blind ratings.** The console shows only phase numbers, not arms. The people on the call, the video and the game rate what they feel per phase without knowing the arm.
- **Timestamps.** Everything is put on the gateway's clock. Each probe measures its clock offset to the gateway every 15 s.

Note that the intent puts the device's **UDP** traffic (calls, most games) into CAKE's priority lane. TCP from the same device stays in the normal lane. So the probe measures with UDP, and a ping (ICMP) from the same device serves as a built-in control that is *not* in the lane.

### What gets measured

| Where | Tool | Measures |
| --- | --- | --- |
| Call laptop | `tools/ab_probe.py --role call` | UDP round trip to 1.1.1.1 and 8.8.8.8 (10/s each): median, p95, p99, jitter, loss, % over 150 ms ("lag spikes"); ping to the internet (control, not in the lane); ping to the gateway (Wi-Fi hop) |
| Call laptop | Chrome `chrome://webrtc-internals` dump | The call's own stats: audio/video jitter, packet loss, concealed audio, video frames/s, freezes, call RTT |
| Bulk laptop | `tools/ab_probe.py --role bulk --download URL` | A steady 4-stream download with its speed each second, plus the same latency probes for a device that is *not* prioritised |
| Game laptop (if the game is on a laptop) | `tools/ab_probe.py --role game` | Same latency probes |
| Gateway | `tools/intent_ab.py` | Per-device download/upload speed every 2 s; VeriQoS limits; priority-lane traffic and drops (CAKE counters); whether the priority stayed on (ledger: kept / rolled back / switched off) |
| People | `observations.csv` | Blind ratings per phase: call quality 1-5, freezes / robot voice, YouTube buffering, game lag 1-5 |

### Rule fixed before any data (revised 30 Nov 2026, still before any data)

- **Two primary metrics,** `prio` minus `auto`, paired by round:
  - **Latency:** the call's own round trip (`webrtc-internals`, candidate pair). If there is no WebRTC dump, the UDP probe's p95 is used instead.
  - **Quality:** the video bitrate the call receives (`webrtc-internals`).
- **HELPS** on a network if one of them improves and the other does not get worse. Improves means all of these hold: the latency median falls by at least 10 ms, or the video bitrate rises by at least 15%; `prio` is better in every round except at most one; and the exact sign-flip test gives p ≤ 0.10. **HURTS** is the mirror image. Anything else is **NO CLEAR EFFECT**. Fewer than 5 rounds gives **TOO FEW ROUNDS**: describe the data, don't conclude.
- **Guardrail:** the bulk download with priority keeps at least 75% of its speed without priority (median of per-round ratios).
- The report always counts every phase as assigned. If the self-checker rolled the priority back during a `prio` phase, the report flags it and also shows the verdict for the rounds where the priority held.
- All other metrics (probe, jitter, loss, freezes, ratings) are reported with medians, ranges and per-round differences, but they don't change the verdict.

**Why the rule was revised (before any data):** the UDP probe sends 20 small packets per second. CAKE treats a flow like that as *sparse* and serves it first, with or without priority. So the probe can stay fast while the call's video, a big flow on the same device, is the one that suffers. Under load, a call without priority mostly loses bitrate and resolution (Meet backs off), not just delay. That is why the call's own WebRTC numbers are now primary, and the WebRTC dump is **required** for a verdict.

**When priority can change anything at all:** only when CAKE on the gateway holds the queue. If VeriQoS's limit is above what the line really delivers, the queue builds upstream (in the phone, the mobile network or the college network). Priority can't reach it there, so `prio` and `auto` look the same. The report now measures this ("CAKE held a download queue … % of seconds") and warns when it is below 20%. **So a lower-speed line alone does not make the test better. A limit set below the line's real speed does.** The next section says how.

## Recommended next run: make CAKE the bottleneck

Run two kinds of test, in this order. Each one answers what the other can't.

**A. Controlled (emulated slow line; repeatable, the clearest evidence).** The gateway caps its own download from the internet at a known speed, using a deep buffer like a bloated mobile line (`tools/wan_cap.sh`). VeriQoS is then fixed slightly below that speed. The internet, the apps and the devices are all real, and only the line speed is emulated. Label results "real internet, EMULATED line cap".

```bash
# on the gateway, VeriQoS already running (runbook step 1), WAN = hotspot or college, both fine
sudo tools/wan_cap.sh on 10                 # download from the internet capped at 10 Mbit/s, 500-packet buffer
sudo tools/wan_cap.sh show                  # the ifbvq0 line must show: netem ... rate 10Mbit limit 500
# a client on VeriQoS-Lab should now download at about 8-10 Mbit/s:
#   curl -o /dev/null -s -w '%{speed_download}\n' --max-time 15 https://proof.ovh.net/files/1Gb.dat   (x8/1e6)
python3 tools/intent_ab.py --network capped10 --line "emulated 10 Mbit/s down cap (wan_cap.sh)" \
  --fixed 8.5,<UP> --device call=... --device bulk=... --device stream=... --device game=... --prioritise call
sudo tools/wan_cap.sh off                   # ALWAYS undo afterwards
```
For `<UP>`, use about 70% of the real uplink measured from a client. Upload is not emulated.

**B. Real line (iPhone hotspot), fixed limit.** First measure the hotspot from a client with VeriQoS stopped: 3 downloads, at different moments. Take the **lowest** result, and set `--fixed` to about 70% of it down and 70% of the measured uplink up. Mobile speed swings, so the margin keeps CAKE as the bottleneck most of the time. Then run the same command with `--network hotspot --line "real iPhone hotspot"`.

In both runs, keep all four apps running, and keep **the WebRTC dump mandatory**. Check during the run that `gw · CAKE held a download queue` is high: on the dashboard's Queues view, the best-effort class should show a backlog most of the time. After both runs, an optional third run with autorate (no `--fixed`) shows how the product behaves by default.

## Devices

| Role | Device | What runs on it |
| --- | --- | --- |
| gateway | Vansh's Ubuntu laptop (WAN `wlo1`, LAN `ap0` = `VeriQoS-Lab`) | VeriQoS + `tools/intent_ab.py` |
| call | Abhi's Mac (Chrome) | Google Meet in Chrome, camera on + `ab_probe.py --role call` |
| bulk | a second laptop | `ab_probe.py --role bulk --download ...` (this *is* the download) |
| stream | a phone | YouTube app, a long video at 1080p |
| game | a phone or a laptop | an online real-time game (if on a laptop: `ab_probe.py --role game`) |

Must hold for every test:
- **The other call party must NOT be on VeriQoS-Lab.** Use a phone on mobile data, or a friend somewhere else. If both ends are on the lab Wi-Fi, the call stays local and never crosses the WAN.
- **The gateway laptop and the hotspot iPhone cannot be test devices.**
- All test devices are on `VeriQoS-Lab` only. **Turn off auto-join for college Wi-Fi** on the Mac and the phones. The Mac tends to jump back to it.
- Keep devices and the iPhone in the same places for the whole run.
- Python 3.8+ on each laptop that runs the probe. Use the same checkout (`git pull`) on every laptop.

## 0. Once, on every laptop (5 min)

```bash
cd ~/veriqos && git switch main && git pull --ff-only     # (or this PR's branch until it is merged)
python3 -m unittest tests.test_intent_ab -v               # must say OK
```

## 1. Gateway: start VeriQoS for this network (10 min)

Do this once per network. The hotspot comes first, then college.

```bash
cd ~/veriqos
ip -br addr show wlo1 ap0          # ap0 must show 10.42.0.1/24
ip route show default              # must say: dev wlo1
iw dev | grep -E 'Interface|channel|type'    # wlo1 and ap0 must share one channel
```

**Speed without VeriQoS.** Run this from a test device on `VeriQoS-Lab`, not from the gateway, so the shared radio counts. Do it 3 times and take the median:
```bash
sudo ./router/veriqos-router.sh stop configs/laptop-router.json 2>/dev/null   # on the gateway
curl -o /dev/null -s -w '%{speed_download}\n' --max-time 15 https://proof.ovh.net/files/1Gb.dat   # on a client; bytes/s x 8 / 1e6 = Mbit/s
```
For upload, use a speed test website on the same client.

**A config per network.** Keep both config files. Write down the commit and the numbers you used.
```bash
sudo python3 tools/make_laptop_config.py --wan wlo1 --lan ap0 --down <down> --up <up> --out configs/laptop-router-<network>.json
python3 -c "import json;c=json.load(open('configs/laptop-router-<network>.json'));print(c['detect'])"   # auto_protect must be false
sudo ./router/veriqos-router.sh reset configs/laptop-router-<network>.json
sudo ./router/veriqos-router.sh preflight configs/laptop-router-<network>.json   # no FAIL lines
sudo ./router/veriqos-router.sh start configs/laptop-router-<network>.json
```
For `<network>`, use `hotspot` or `college`.

## 2. Find each device's address (2 min)

Join every test device to `VeriQoS-Lab`. Then open `http://10.42.0.1:8080/` on any test device, go to the Devices tab, and note each device's `10.42.0.x` address. You can also run this on the gateway:
```bash
curl -s http://10.42.0.1:8080/devices | python3 -c "import json,sys;[print(a['ip'],d['name']) for d in json.load(sys.stdin)['devices'] for a in d['addrs']]"
```
The addresses stay the same during a run (DHCP lease). Check again for the second network.

## 3. Start the probes (3 min)

On the **call Mac** (Terminal), and leave it running:
```bash
cd ~/veriqos && python3 tools/ab_probe.py --role call --duration 20    # self-check first
python3 tools/ab_probe.py --role call
```
On the **bulk laptop**, run only the self-check now. The real bulk probe *is* the download, so it starts in step 4:
```bash
cd ~/veriqos && python3 tools/ab_probe.py --role bulk --download https://proof.ovh.net/files/1Gb.dat --streams 4 --duration 20
```
On the **game laptop**, only if the game runs on a laptop: `python3 tools/ab_probe.py --role game`.

The self-check must print `udp ... ok` with few lost, and `clock` readings of 1 or more.
- If **every UDP query is lost** (some campuses block outside DNS), use the college's own DNS server as the target: `--udp <college-dns-ip>=www.google.com`. Write that down in the notes.
- If **`clock 0`**, check that the device is on `VeriQoS-Lab` and that `http://10.42.0.1:8080/health` opens.

## 4. Run the A/B test (about 40 min)

On the **gateway**, in a second terminal:
```bash
cd ~/veriqos
python3 tools/intent_ab.py --network hotspot \
  --device call=10.42.0.AA --device bulk=10.42.0.BB --device stream=10.42.0.CC --device game=10.42.0.DD \
  --prioritise call
```
It checks the gateway first and stops if, for example, auto-protection is on. It then walks you through these steps:
1. **IDLE BASELINE (1 min):** the probes are running, but there is no call, video, game or download. Press Enter.
2. **START NOW:** start the four apps together:
   - On the Mac, **first open `chrome://webrtc-internals` in a Chrome tab**, then join the Meet call with camera on. The other person is off the lab Wi-Fi.
   - YouTube on the phone (1080p, long video).
   - The game: join a match. When a match ends, start the next one quickly and note it.
   - The download on the bulk laptop: `python3 tools/ab_probe.py --role bulk --download https://proof.ovh.net/files/1Gb.dat --streams 4`.

   Press Enter when all four are running.
3. A 30 s warm-up, then **18 phases of 2 minutes** (6 rounds × 3 arms). The console prints `phase 07 (round 3) started` and never which arm. It also prints a schedule of planned start times for the observers.
4. **DONE:** the gateway is back to VeriQoS auto with no priority. Stop the apps and the probes (Ctrl+C).

To save time, `--rounds 6 --arms auto,prio` (24 min) answers only the main question. Five rounds is the minimum for a verdict.

**Observers, during the run.** Look at a clock, not at the dashboard: the dashboard shows the priority. For each phase number, write down:
- call quality 1-5, and freezes or robot voice (count)
- YouTube buffering (count)
- game lag felt (1 = none, 5 = unplayable)

Afterwards, type these into `observations.csv` in the run folder. The file is already made, with one row per phase.

**Right after DONE, on the Mac:** in the `webrtc-internals` tab, click **Create a WebRTC-Internals dump → Download the "webrtc-internals dump"**. Rename the file to `webrtc-call.txt`. Do this before you close the tab: the data lives only in that tab.

## 5. Collect into one folder (5 min)

The gateway's run folder is `~/veriqos-runs/intent-ab-<network>-<time>/`. Copy into it:
- every device's `~/veriqos-ab/probe-<role>-<time>.csv`
- `webrtc-call.txt`
- the filled-in `observations.csv`
- the gateway's logs, before VeriQoS restarts (restarting clears them):

```bash
RUN=~/veriqos-runs/intent-ab-hotspot-<time>
sudo cp -a /run/veriqos/logs/. "$RUN/gateway-logs/" && sudo chown -R "$USER" "$RUN"
python3 tools/intent_ab_report.py "$RUN"            # writes $RUN/report.md and $RUN/report_phases.csv
```

## 6. Second network: college Wi-Fi

Stop VeriQoS. Move `wlo1` to college Wi-Fi (log in to the captive portal on the gateway if there is one). Check that `ap0` came back on the new channel (`iw dev`). Then repeat steps 1-5 with `--network college`.

Known facts from earlier tests: college Wi-Fi gave about 125 Mbit/s median, it is jittery, it has no IPv6, and its loaded lag reached about 240 ms. The single-radio gateway roughly halves throughput, so measure the speed in step 1 from a client.

A possible blocker that has *not* been verified: if the college access point uses a 5 GHz DFS channel, `ap0` may refuse to start on it. In that case join a 2.4 GHz college network on `wlo1`, if one exists, and note it.

**Both networks in one report:**
```bash
python3 tools/intent_ab_report.py ~/veriqos-runs/intent-ab-hotspot-<t> ~/veriqos-runs/intent-ab-college-<t> --out ~/veriqos-runs/intent-ab-both.md
```

## 7. Bring the data back

Zip both run folders and share them in the project chat for analysis. They contain round-trip times, per-device speeds, local `10.42.0.x` addresses and the WebRTC dump. The dump includes the call's IP candidates, so keep these files **out of Git**.

## Optional extra: "Prioritise my device" for the game

Repeat one network with `--prioritise game`, or with `--prioritise call,game` (both devices in one intent). The report's primary rule is about the call device, so read the `game` rows in the tables for this one.

## If something goes wrong

- **The script crashed or Ctrl+C did not finish cleanup.** Restore the gateway by hand:
  `curl -X DELETE http://10.42.0.1:8080/intent; curl -X POST -H 'Content-Type: application/json' -d '{"mode":"auto"}' http://10.42.0.1:8080/experiment`
- **`priority was active only N% of phase ..`**: the self-checker or a guard switched the priority off (for example, the bulk-floor guard or lane loss). The phase is kept and flagged, and the reason is in `priority_<phase>_prio.json`. That is real system behaviour, so report it.
- **A device is missing from the gateway's device list:** it is not on `VeriQoS-Lab`, or it has a new address. Fix this before starting.
- **WebRTC numbers are missing in the report:** the dump was taken after the tab was reloaded, or the file is not named `webrtc-call.txt`. The parser follows Chrome's dump format (`PeerConnections → stats → startTime/endTime/values`). Check the first real dump and report anything it does not read.

## What this test does not show

- One setup and one session per network. Describe the results; don't generalise them to all homes.
- The probe's UDP is a stand-in for the call's packets. It takes the same lane and the same path, but it is not the call. The WebRTC stats are the call's own view.
- Wi-Fi airtime on the shared radio is outside CAKE's control. The `hop` rows show how much of the delay comes from the Wi-Fi hop rather than the internet side.
