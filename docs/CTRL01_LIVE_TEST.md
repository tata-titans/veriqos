# CTRL-01 live test on the Ubuntu laptop router

**Question:** with the CTRL-01 fix, does the download/upload speed limit stay put on a quiet but noisy iPhone line, instead of collapsing to the 1.8 Mbit/s minimum like the 26 Nov smoke run (17.1 → 1.8 → 2.18 Mbit/s)?

**The fix** (`veriqos/controller.py`, `SLOWER_NEEDS_BUSY`, `SLOWER_MAX_CUT`): a "line got slower" cut only happens when the recent peak really filled ≥ 75% of our limit, and one such cut never goes below half the old limit. Offline, `tests/test_ctrl01.py` replays the real 26 Nov trace and passes. This runbook checks the same thing on the real laptop.

**CTRL-02 (5 Dec 2026):** run A on main 15a2bea still collapsed after a short burst (upload 8.3 → 0.9 in under 2 s). The
controller now pauses 1 s after a big cut, needs the line busy for ≥ 0.6 s before a "line slower" cut, lets only the
busier direction cut while the speed checker is on ping fallback, climbs back by itself on an idle line (10% per
second toward the start limit), and never goes below 20% of the start limit. See `CHANGES.md` and `tests/test_ctrl02.py`.
What to look for in `decisions.jsonl`: `line idle and clear: climb back …` (recovery), `probe_fallback` /
`probe_timestamps` (which delay mode the speed checker is in). The checks below are unchanged; I3 now uses the
floor the controller really used (`effective_min_*_mbit`), and I1/I2 compare with the limit at start even with `--last-s`.

**Setup this assumes:** Vansh's Ubuntu laptop is the router. WAN = iPhone hotspot joined on `wlo1`. LAN = the `VeriQoS-Lab` access point on the virtual interface `ap0` (NetworkManager shared mode, `10.42.0.1/24`). If the names differ, replace `wlo1` / `ap0` below.

Everything below runs on the Ubuntu laptop, in the gateway's deployment checkout, during an agreed maintenance window. Two runs of 10 minutes each, about 35 minutes in total.

## 0. Update and offline check (2 min, no sudo)

```bash
cd ~/veriqos                     # the gateway's deployment checkout
git switch main && git pull --ff-only
git log -1 --oneline             # note this commit in the results
python3 -m unittest tests.test_ctrl01 tests.test_ctrl02 tests.test_ctrl01_live_check -v
```
**Pass:** both test files report `OK`. If not, stop here and share the output.

## 1. Network sanity (read-only)

```bash
ip -br addr show wlo1 ap0        # ap0 must show 10.42.0.1/24
ip route show default            # must say: dev wlo1
iw dev | grep -E 'Interface|channel|type'   # wlo1 and ap0 share one radio, so they show the same channel
ping -c 5 -I wlo1 1.1.1.1        # internet works through the iPhone
```

## 2. Config

Reuse the config from 26 Nov if it is there (plan 18/6, minimum 1.8/0.6), so the result is comparable:

```bash
python3 -c "import json;c=json.load(open('configs/laptop-router.json'));print({k:c[k] for k in ('plan_down_mbit','plan_up_mbit','min_down_mbit','min_up_mbit','down_dev','up_dev')})"
```
Expect `down_dev: ap0`, `up_dev: wlo1`. If the file is missing or the devices are wrong, regenerate it:
```bash
sudo python3 tools/make_laptop_config.py --wan wlo1 --lan ap0 --down 18 --up 6
```
Then:
```bash
sudo ./router/veriqos-router.sh reset configs/laptop-router.json       # clean slate (ok if nothing was running)
sudo ./router/veriqos-router.sh preflight configs/laptop-router.json   # no FAIL lines allowed
```

## 3. Run A: idle (10 min) — the CTRL-01 question

Idle means: VeriQoS on, but nobody uses the internet. One phone may stay connected to `VeriQoS-Lab` with its screen off. Don't browse on the laptop itself, and keep the iPhone where it is for the whole run.

```bash
sudo ./router/veriqos-router.sh start configs/laptop-router.json
sleep 630                                     # 10 min + 30 s of start-up
RUN=~/veriqos-runs/ctrl01-idle-$(date +%Y%m%d-%H%M); mkdir -p "$RUN"
sudo cp -a /run/veriqos/logs/. "$RUN/" && sudo chown -R "$USER" "$RUN"
python3 tools/ctrl01_live_check.py "$RUN" --mode idle --last-s 600 --json "$RUN/ctrl01_check.json" | tee "$RUN/ctrl01_check.txt"
```
Optional, while it runs (second terminal): `tail -f /run/veriqos/logs/decisions.jsonl | grep autorate`

**Pass = `OVERALL: PASS`**, which means for both download and upload:

| Check | Pass criterion |
| --- | --- |
| I1 | ≥ 95% of ticks keep the limit ≥ 80% of the starting limit (17.1 / 5.7 Mbit/s with the 18/6 config) |
| I2 | the limit never goes below 60% of the start |
| I3 | 0 seconds at the minimum (since CTRL-02: 20% of the start limit, or the configured minimum if higher) |
| I4 | mean traffic ≤ 30% of the start limit, which proves the run really was idle. Above that the result is `INCONCLUSIVE`: repeat with less traffic |
| C1 | no single 0.2 s step cuts the limit below half |
| C2 | every "line slower" cut happened while the line was really busy (2 s peak ≥ 75% of the limit) |

Exit codes: 0 = PASS, 1 = FAIL, 2 = INCONCLUSIVE / no data.

## 4. Run B: mixed traffic (10 min) — the demo condition

Keep VeriQoS running. Restart it first so the log starts fresh: `sudo ./router/veriqos-router.sh stop configs/laptop-router.json && sudo ./router/veriqos-router.sh start configs/laptop-router.json`.

On devices joined to `VeriQoS-Lab`: one plays a YouTube video at 1080p, one runs a large download (for example `curl -o /dev/null https://proof.ovh.net/files/1Gb.dat`), and one is in a video call. Keep them going for 10 minutes.

```bash
sleep 630
RUN=~/veriqos-runs/ctrl01-busy-$(date +%Y%m%d-%H%M); mkdir -p "$RUN"
sudo cp -a /run/veriqos/logs/. "$RUN/" && sudo chown -R "$USER" "$RUN"
python3 tools/ctrl01_live_check.py "$RUN" --mode busy --last-s 600 --json "$RUN/ctrl01_check.json" | tee "$RUN/ctrl01_check.txt"
sudo ./router/veriqos-router.sh stop configs/laptop-router.json
```
**Pass = C1 and C2 PASS for both directions.** Also read the summary line: `s at minimum` should be 0 unless the phone line itself really fell that low. On a busy line, cuts are expected. They just must be ≤ half per step and only while the line is full.

## 5. Report back

Paste both `ctrl01_check.txt` outputs and the commit from step 0 into the team thread or the PR. Keep the raw `$RUN` folders on the laptop: they hold traffic metadata and stay out of Git (see NEXT.md).

## If it fails

* **I1/I2/I3 FAIL with I4 PASS** (idle line, limit still fell): the fix is not enough on real hardware. Share `$RUN/controller_ticks.jsonl` lines around the first cut: `grep -n '"action": "' "$RUN/controller_ticks.jsonl" | head -20`.
* **C2 FAIL**: a "line slower" cut fired on a line that was not full. That is a bug in the fix. Share the line the checker prints.
* **NO DATA**: the controller did not run. Check `"$RUN/controller.out"`.

## If a Windows laptop cannot join VeriQoS-Lab

This is not verified on our hardware. These are the two most likely causes for a virtual AP on the same radio as the uplink:

1. **Channel/band.** `ap0` must use the same channel as `wlo1`. If the iPhone hotspot runs on 5 GHz, `ap0` is forced onto that 5 GHz channel, which some Windows adapters or regulatory settings refuse. Fix: on the iPhone, turn on **Settings → Personal Hotspot → Maximize Compatibility** (2.4 GHz), rejoin `wlo1`, restart the AP, and check `iw dev` again.
2. **Security mode.** WPA3/SAE or required PMF (protected management frames) breaks some Windows drivers. Force plain WPA2-AES on the AP connection (find its name with `nmcli -f NAME,DEVICE connection show --active`):
   ```bash
   sudo nmcli connection modify <ap-connection> 802-11-wireless-security.key-mgmt wpa-psk \
     802-11-wireless-security.proto rsn 802-11-wireless-security.pairwise ccmp \
     802-11-wireless-security.group ccmp 802-11-wireless-security.pmf disable
   sudo nmcli connection down <ap-connection>; sudo nmcli connection up <ap-connection>
   ```
On Windows, "Forget" `VeriQoS-Lab`, then run `netsh wlan show networks mode=bssid` to confirm that it is visible, along with its channel and authentication. On Ubuntu, `sudo journalctl -u NetworkManager --since "10 min ago" | grep -iE 'ap0|auth|assoc'` shows why a join attempt was rejected.
