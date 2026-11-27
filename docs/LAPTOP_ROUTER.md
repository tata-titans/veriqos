# Ubuntu laptop as the VeriQoS router (iPhone USB = internet, laptop Wi-Fi = home)

```
 iPhone (mobile data) --USB-- [Ubuntu laptop: VeriQoS + CAKE + dashboard] ))) Wi-Fi "VeriQoS-Lab" ))) Mac (call), Windows (downloads), phones
        WAN = enx.../usb0           NAT + DHCP by NetworkManager hotspot           LAN = wlp... 10.42.0.1/24
```
Everything here is REAL (real devices, real mobile internet). Nothing is emulated.

## 1. Once
```bash
cd ~/veriqos-claude && sudo ./setup.sh          # tools, CAKE, nftables, conntrack (uses the iPhone internet)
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
- Mobile lines are noisy. CTRL-01 (limit can spiral down under outside delay noise) is NOT fixed yet: if the limit sinks
  towards the minimum while nothing is busy, that is this bug. Compare with fixed CAKE:
  `curl -X POST http://10.42.0.1:8080/policy -H 'Content-Type: application/json' -d '{"autorate": false, "down_mbit": <x>, "who": "test"}'`
- Functional only so far: script checked in a private namespace in the VM (run R1, dummy interfaces), not yet on the laptop.
