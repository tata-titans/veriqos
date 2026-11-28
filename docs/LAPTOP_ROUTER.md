# Ubuntu laptop as the VeriQoS router (iPhone USB = internet, laptop Wi-Fi = home)

```
 iPhone (mobile data) --USB-- [Ubuntu laptop: VeriQoS + CAKE + dashboard] ))) Wi-Fi "VeriQoS-Lab" ))) Mac (call), Windows (downloads), phones
        WAN = enx.../usb0           NAT + DHCP by NetworkManager hotspot           LAN = wlp... 10.42.0.1/24
```
Everything here is REAL (real devices, real mobile internet). Nothing is emulated.

Current team setup (27 Nov): the WAN is the iPhone hotspot joined over Wi-Fi on `wlo1`, and the LAN is `VeriQoS-Lab` on the virtual AP `ap0` (same radio, so both share one channel). Pass `--wan wlo1 --lan ap0` to `make_laptop_config.py`. The CTRL-01 live test is in [CTRL01_LIVE_TEST.md](CTRL01_LIVE_TEST.md).

## 1. Once
```bash
sudo ./setup.sh          # tools, CAKE, nftables, conntrack (uses the iPhone internet)
nmcli device                                     # note the Wi-Fi name (wlp...) and the iPhone name (enx... / usb0 / eth...)
sudo nmcli device wifi hotspot ifname <wifi-name> ssid VeriQoS-Lab password '<8+ characters>'
ip -br addr                                      # hotspot should show 10.42.0.1/24
```
## 2. Speed without VeriQoS, then the config
```bash
curl -o /dev/null -s -w '%{speed_download}\n' --max-time 10 https://proof.ovh.net/files/1Gb.dat   # bytes/s; x8/1e6 = Mbit/s
sudo python3 tools/make_laptop_config.py --down <Mbit/s> --up <Mbit/s>   # finds WAN/LAN itself, writes configs/laptop-router.json
sudo ./router/veriqos-router.sh preflight configs/laptop-router.json
sudo ./router/veriqos-router.sh check-reflectors configs/laptop-router.json   # optional
```
## 3. Run / stop
```bash
sudo ./router/veriqos-router.sh start configs/laptop-router.json    # dashboard: http://10.42.0.1:8080/ from any hotspot device
sudo ./router/veriqos-router.sh status configs/laptop-router.json
sudo ./router/veriqos-router.sh stop  configs/laptop-router.json    # or: reset (also kills strays and verifies clean)
```
`stop`/`reset` remove CAKE and the `inet veriqos` nft table only. NAT, DHCP and the hotspot stay with NetworkManager.
To stop the hotspot: `nmcli connection down Hotspot`.

## Honest limits
- Download is shaped on the Wi-Fi side (what leaves the laptop towards the home). If Wi-Fi is slower than the mobile line,
  the queue builds in the Wi-Fi driver where VeriQoS cannot see it (LIMITATIONS.md).
- The CTRL-01 guard passes offline replay. The real laptop still reached the minimum when a traffic burst occurred during a ten-minute mixed-traffic smoke run. A controlled idle run and repeated hardware A/B runs are pending.
- The Ubuntu deployment has started and served the dashboard on real hardware. See [validation and open work](../NEXT.md).

## Switching the internet line: college Wi-Fi ⇄ iPhone hotspot

`tools/wan.py` keeps both lines saved and switches with one command. Once, while `wlo1` is on each network
(VeriQoS-Lab hotspot on `ap0` running, `configs/laptop-router.json` already made):

```
sudo python3 tools/wan.py save college --down 120 --up 80     # speeds = what a test shows WITHOUT VeriQoS
sudo python3 tools/wan.py save hotspot --down 40 --up 15
```

Then: `sudo python3 tools/wan.py college`, `sudo python3 tools/wan.py hotspot`, `sudo python3 tools/wan.py status`.
A switch stops VeriQoS, joins the other Wi-Fi on `wlo1`, brings `ap0` back up if the channel change dropped it
(clients rejoin by themselves after a few seconds), waits for the internet, rewrites `configs/laptop-router.json`
with that line's speeds and starts VeriQoS again. Profiles are in `configs/wan-profiles.local.json` (git-ignored,
no passwords). On a Mac: `python3 tools/wan.py save college --ssid '<Wi-Fi name>'`, then `python3 tools/wan.py college`.

Which line for what (measured 28 Nov, one session): college Wi-Fi ~125 Mbit/s down in the daytime, nothing blocked,
**no IPv6**, noisier (idle jitter ~30 ms) and much worse late at night; hotspot 29–61 Mbit/s, calmer, has IPv6.
Slide numbers still come from the emulated lab.
