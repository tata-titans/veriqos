# Moving VeriQoS from the lab to a real router

The controller code does not change. Only the config file changes (see `configs/`).

| | Lab (VM) | Linux laptop router | TP-Link Archer C6 v3.x (OpenWrt) |
|---|---|---|---|
| Config | `configs/lab.json` | `configs/laptop-router.example.json` | `configs/openwrt.example.json` |
| Download shaped on | `lan0` (home side) | Wi-Fi hotspot interface | `br-lan` |
| Upload shaped on | `wan0` | Ethernet interface | `wan` |
| Speed checker | own echo server + speed bursts | ICMP timestamps to public servers | same |
| Priority marking | tc filters | nftables | nftables |
| Detector listens on | internet side (`wan0`) | internet side + conntrack (NAT) | same |
| Start | `run_experiment.py` | `router/veriqos-router.sh start <config>` | same |

Why download is shaped on the home side: on a router the home-side interface sends out exactly the
traffic that came from the internet, and the home devices' real addresses are visible there (after NAT).
That keeps the lab and the real router identical. Traffic between two home devices does not pass
this queue (the bridge forwards it directly), and the router's own few packets to the home do.

## A. A Linux laptop as the router

This is the setup behind all our REAL results. Step-by-step guide, with the layout we used (phone USB tether as the
internet, Ethernet to a Wi-Fi access point as the home): [docs/ARCHITECTURE_AND_SETUP.md](docs/ARCHITECTURE_AND_SETUP.md).
Short version:

```bash
git clone https://github.com/tata-titans/veriqos.git && cd veriqos && sudo ./setup.sh
sudo nmcli connection add type ethernet ifname <LAN> con-name veriqos-lan ipv4.method shared   # or a Wi-Fi hotspot
sudo python3 tools/make_laptop_config.py --wan <WAN> --lan <LAN> --down <Mbit/s> --up <Mbit/s>
sudo ./router/veriqos-router.sh check-reflectors configs/laptop-router.json   # which servers answer ICMP timestamps
sudo ./router/veriqos-router.sh start configs/laptop-router.json
sudo ./vq status                    # same remote control as in the lab
sudo ./router/veriqos-router.sh stop  configs/laptop-router.json
```

Set `--down` / `--up` to what a speed test shows WITHOUT VeriQoS, not the number on the bill. If the Wi-Fi is the
slowest link, the queue builds in the Wi-Fi driver or access point and VeriQoS cannot see it (LIMITATIONS.md).

## B. TP-Link Archer C6 v3.2 with OpenWrt

What we checked (forum sources, 2021-2023; re-check before flashing):

- The Archer C6 **v3.x** (v3.0, v3.2, v3.20) is MediaTek **MT7621**, 128 MB RAM, 16 MB flash, Wi-Fi
  MT7603 (2.4 GHz) + MT7663 (5 GHz). OpenWrt image: `ramips/mt7621`, device **tplink_archer-c6-v3**.
  The Archer **A6 v3** is the same board. Sources:
  [support thread](https://forum.openwrt.org/t/support-for-tp-link-archer-c6-v3-2/88334/2),
  [v3.2 radios thread (dmesg, lspci)](https://forum.openwrt.org/t/archer-c6-v3-2-totally-missing-wireless-radios/109732).
- **Not supported:** Archer C6 **v4** (different hardware). Check the sticker under the router says
  `Ver: 3.x` before you start.
- Install: users report flashing the OpenWrt **factory** image straight from the TP-Link web page
  ([thread](https://forum.openwrt.org/t/openwrt-firmware-for-archer-c6-v3-2/87625?page=27)). If it bricks,
  the forum reports a recovery page at 192.168.0.1 (PC set to 192.168.0.2) or TFTP; last resort is
  serial. Never power off during flashing.
- Stability: users reported Wi-Fi-load crashes on **22.03.3**
  ([same thread](https://forum.openwrt.org/t/openwrt-firmware-for-archer-c6-v3-2/87625?page=27)). Use the
  newest stable release and test Wi-Fi with several phones for an evening before the demo.
- The official device page (openwrt.org/toh/tp-link/archer_c6_v3) blocked our automated reader, so
  **open it in a browser and confirm the current release and install notes** before flashing. Get the
  image from https://firmware-selector.openwrt.org (search "Archer C6 v3").

After flashing (on the router, over SSH):

```sh
# OpenWrt 25.12 uses apk; older releases use opkg (same package names)
apk update && apk add kmod-sched-cake tc-full python3-light python3-email python3-urllib python3-codecs
# turn OFF anything that bypasses the queue:
uci set firewall.@defaults[0].flow_offloading='0'; uci set firewall.@defaults[0].flow_offloading_hw='0'
uci commit firewall && /etc/init.d/firewall restart
# if sqm-scripts is installed, disable its instance so it does not fight VeriQoS
```

Day-1 checks on the box (write the answers down):
1. `free -m` and `df -h /overlay`: does Python fit? (python3-light is about 7 MB of the 16 MB flash.)
2. Run `sudo ./router/veriqos-router.sh start configs/openwrt.json` and a speed test; in another SSH
   window run `top`: if CPU is maxed at your plan speed, lower `plan_down_mbit` until it is not
   (MT7621 CAKE is often quoted around 100-150 Mbit/s; measure it, do not assume).
3. If Python does not fit or is too slow: keep CAKE on the router and run the controller on a laptop
   ("split mode", `"exec": {"ssh": ...}` in the config, `veriqos/runner.py`): implemented and offline-tested, not yet
   run on the Archer.

The router script is POSIX `sh`, so it runs on OpenWrt's `ash`. `vq` needs `bash` and `curl`
(`apk add bash curl`), or use `router/veriqos-router.sh status`.
