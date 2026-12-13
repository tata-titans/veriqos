# A Linux laptop as the VeriQoS router

Commands in short. The architecture, why we chose this layout, and a fuller step-by-step guide for any hardware:
[ARCHITECTURE_AND_SETUP.md](ARCHITECTURE_AND_SETUP.md).

Everything here is REAL: real devices and real internet. Only a line cap you switch on with `tools/wan_cap.sh` is
emulated.

```
 phone (mobile data) --USB tether-- [Linux laptop: VeriQoS + CAKE + dashboard] --Ethernet-- Wi-Fi access point ))) devices
        WAN = enx... / usb0                NAT + DHCP by NetworkManager                     LAN 10.42.0.1/24
```

Our test setup (since 2 Dec 2026): WAN = a phone's USB tether, LAN = the laptop's Ethernet port to a TP-Link
Archer C6 in access-point mode (it only bridges Wi-Fi; the laptop hands out addresses). Other layouts work too: the
laptop's own Wi-Fi as a hotspot (`nmcli device wifi hotspot`), or Ethernet WAN. The gateway laptop itself and the
phone that provides the internet cannot be test clients: their traffic never crosses the LAN side.

## 1. Once

```bash
git clone https://github.com/tata-titans/veriqos.git && cd veriqos
sudo ./setup.sh                      # tools, CAKE, nftables, conntrack
nmcli device                         # note the WAN name (enx... / usb0 / eth...) and the LAN name (eno1 / wlp...)
```

Share the internet to the LAN with NetworkManager (Ethernet LAN: set the LAN connection's IPv4 method to "Shared to
other computers"; Wi-Fi LAN: `sudo nmcli device wifi hotspot ifname <wifi> ssid <name> password '<8+ chars>'`).
`ip -br addr` should then show `10.42.0.1/24` on the LAN.

## 2. Measure the line, write the config

```bash
curl -o /dev/null -s -w '%{speed_download}\n' --max-time 10 https://proof.ovh.net/files/1Gb.dat   # bytes/s; x8/1e6 = Mbit/s
sudo python3 tools/make_laptop_config.py --wan <WAN> --lan <LAN> --down <Mbit/s> --up <Mbit/s>   # writes configs/laptop-router.json
sudo ./router/veriqos-router.sh preflight configs/laptop-router.json
sudo ./router/veriqos-router.sh check-reflectors configs/laptop-router.json      # which servers answer ICMP timestamps
```

`configs/laptop-router.json` is host-specific and git-ignored. `configs/laptop-router.example.json` explains every key.
For our line-cap tests we used `plan_down_mbit 50`, `min_down_mbit 1`, `floor_of_start 0.05` and an upload plan a
little under the phone's measured upload.

## 3. Run and stop

```bash
sudo ./router/veriqos-router.sh start  configs/laptop-router.json   # dashboard: http://10.42.0.1:8080/ from any LAN device
sudo ./router/veriqos-router.sh status configs/laptop-router.json
sudo ./router/veriqos-router.sh stop   configs/laptop-router.json   # or reset: also kills strays and checks it is clean
```

`stop` and `reset` remove CAKE and the `inet veriqos` nftables table only. NAT, DHCP and the LAN stay with
NetworkManager. Logs are in `/run/veriqos/logs` (cleared on every start: copy them first if you need them).

## 4. Emulated line cap for repeatable tests

```bash
sudo WAN_DEV=<WAN> tools/wan_cap.sh on 50      # cap the download at 50 Mbit/s with a deep buffer
sudo WAN_DEV=<WAN> tools/wan_cap.sh rate 10    # the "line drop"
sudo WAN_DEV=<WAN> tools/wan_cap.sh off        # back to the real line
```

Turn the cap on before a test that needs it (the test card says which speed). During line-drop tests the test pages
change the cap's rate themselves at the planned times.

## Honest limits

- Download is shaped on the LAN side. If the Wi-Fi is slower than the line, the queue builds in the access point,
  where VeriQoS cannot see it.
- The phone line's delay jumps by itself; see [LIMITATIONS.md](../LIMITATIONS.md) for what that does to the speed
  checker.
