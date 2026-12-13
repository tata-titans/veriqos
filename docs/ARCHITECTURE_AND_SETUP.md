# Architecture and the router setup we used, and how to build your own

## 1. Where VeriQoS sits

VeriQoS runs on the **home gateway**: the one box every packet passes between the home's devices and the
internet. That is the only place that sees all of the home's traffic and controls the queue before the line.

```
   internet / ISP line                          home gateway (Linux)                               home devices
 ───────────────────────►  WAN interface ──►  NAT + conntrack ──►  CAKE (download)  ──► LAN interface ──►  laptops, phones, TVs
 ◄───────────────────────  CAKE (upload)  ◄──  nftables marks  ◄───────────────────────  LAN interface ◄──
                                   ▲                    ▲
                                   │                    │
                         VeriQoS controller ── watches headers (flow watcher), measures the line (speed checker),
                         (Python, user space)  sets CAKE limits and priority marks, checks each change, logs receipts
                                   │
                         Watchdog (separate process): fixed safe limits if the controller stops
```

- **CAKE** (a Linux queue discipline) does the per-packet work: fair sharing between devices and flows, short queues,
  four priority lanes. It runs in the kernel and costs little CPU.
- **VeriQoS** is the controller around it: it keeps CAKE's speed limit right while the line changes, decides which
  flows deserve the priority lane, and undoes any change that makes things worse. Details:
  [MODULES.md](MODULES.md).
- **Download** is shaped on the LAN side (traffic leaving the gateway towards the home); **upload** on the WAN side.
  The flow watcher listens on the WAN side (before our own queue) and uses conntrack to map NAT'd connections back to
  home devices.
- Everything is standard Linux: `tc`, CAKE, IFB, nftables, conntrack. No kernel patches, no proprietary parts.

## 2. Our test bench

We did not have a programmable home router at the start, so we built the gateway from a laptop. This is the setup
behind every REAL result:

```
  phone with mobile data                Linux laptop = the gateway                    Wi-Fi access point                home devices
 ┌──────────────────────┐   USB    ┌──────────────────────────────────┐  Ethernet  ┌────────────────────┐   Wi-Fi   ┌─────────────────┐
 │ internet (4G/5G)     │─tether──►│ WAN: usb/enx...                  │───────────►│ TP-Link Archer C6   │))))))))))│ call laptop     │
 │ 188-254 Mbit/s down  │          │ VeriQoS + CAKE + nftables        │  LAN eno1  │ in access-point     │          │ cloud-game laptop│
 └──────────────────────┘          │ NAT + DHCP by NetworkManager     │ 10.42.0.1  │ mode (no routing,   │          │ phones, "TVs"   │
                                   │ dashboard http://10.42.0.1:8080  │            │ no DHCP)            │          └─────────────────┘
                                   └──────────────────────────────────┘            └────────────────────┘
```

| Part | What we used | Why |
|---|---|---|
| Gateway | A laptop running Linux, with an Ethernet port | Full Linux with CAKE and nftables, easy to debug; the same code later moves to a router |
| Internet (WAN) | A phone's mobile data over a USB tether | The internet we had in the lab. A mobile line's speed and delay change by themselves, which is a hard, realistic test for the speed checker |
| Home network (LAN) | Ethernet from the laptop to a TP-Link Archer C6 set to access-point mode | One device for Wi-Fi only. Earlier, the laptop's own radio served both the phone hotspot and the home Wi-Fi on one channel, and some laptops could not join |
| Addresses | NetworkManager's "shared" connection: the gateway is 10.42.0.1 and hands out 10.42.0.x | No extra DHCP server to set up |
| Repeatable line changes | `tools/wan_cap.sh`: an emulated cap (netem through IFB) on the WAN's download, e.g. 50 → 10 → 50 Mbit/s | A mobile line cannot be made to "drop to 10" on demand. The apps and internet stay real |
| Test devices | The team's laptops and phones: call or cloud-game laptops in Chrome/Edge (for `webrtc-internals` statistics), phones for mobile games, laptops or phones playing 4K YouTube as "TVs", a download device | Each plays the role it would in a home. The gateway laptop and the internet phone cannot be test devices: their traffic does not cross the LAN |

## 3. Build your own: step by step

You need:
- a computer running Linux (a laptop or mini-PC) with **two network interfaces**: one towards the internet, one
  towards the home (built-in Ethernet + Wi-Fi, or a USB Ethernet adapter);
- an internet source: a phone's USB tether, or an Ethernet cable from your ISP's modem/router;
- for Wi-Fi devices: any Wi-Fi router set to access-point (bridge) mode, or the computer's own Wi-Fi as a hotspot;
- a kernel with CAKE, IFB and nftables (most current distributions ship them).

**Step 1. Get the code and the tools**

```bash
git clone https://github.com/tata-titans/veriqos.git && cd veriqos
sudo ./setup.sh          # Debian/Ubuntu: installs iproute2, nftables, conntrack, iperf3, python3, loads CAKE/netem
```

On another distribution, install the same packages with its package manager (`iproute2`/`iproute`, `nftables`,
`conntrack-tools`, `iperf3`, `ethtool`, `python3`, `python3-matplotlib`) and check `sudo modprobe sch_cake ifb`.

**Step 2. Find your interfaces**

```bash
ip -br link              # e.g. enx... or usb0 = phone tether, enp.../eno1 = Ethernet, wlp... = Wi-Fi
ip route get 1.1.1.1     # the "dev" shown is your WAN (internet) interface
```

**Step 3. Share the internet to the home side** (NetworkManager does NAT and DHCP)

```bash
# Ethernet LAN (to an access point or a switch):
sudo nmcli connection add type ethernet ifname <LAN> con-name veriqos-lan ipv4.method shared
sudo nmcli connection up veriqos-lan
# or Wi-Fi LAN from the computer itself:
sudo nmcli device wifi hotspot ifname <wifi> ssid VeriQoS-Lab password '<8+ characters>'
ip -br addr show <LAN>   # should show 10.42.0.1/24
```

**Step 4. Set the Wi-Fi router to access-point mode** (if you use one). In its admin page choose "Access Point"
(or "Bridge") mode, or switch off its DHCP server. Connect the gateway's LAN cable to one of its **LAN** ports.
Devices that join its Wi-Fi now get 10.42.0.x addresses from the gateway.

**Step 5. Measure your line and write the config**

```bash
curl -o /dev/null -s -w '%{speed_download}\n' --max-time 10 https://proof.ovh.net/files/1Gb.dat   # bytes/s ×8/1e6 = Mbit/s
sudo python3 tools/make_laptop_config.py --wan <WAN> --lan <LAN> --down <Mbit/s> --up <Mbit/s>
sudo ./router/veriqos-router.sh preflight configs/laptop-router.json
sudo ./router/veriqos-router.sh check-reflectors configs/laptop-router.json
```

Use speeds measured **without** VeriQoS, not the number on the bill. The config file is local (git-ignored);
`configs/laptop-router.example.json` and `veriqos/config.py` explain every key.

**Step 6. Start, open the dashboard, test**

```bash
sudo ./router/veriqos-router.sh start configs/laptop-router.json
```

Open `http://10.42.0.1:8080/` from any device on the home Wi-Fi ([DASHBOARD_GUIDE.md](DASHBOARD_GUIDE.md)). Run the
brief's scenarios on real devices from `/evaluate` (REAL mode) or an A/B test from `/test`
([TESTING.md](TESTING.md)). For a repeatable line drop: `sudo WAN_DEV=<WAN> tools/wan_cap.sh on 50` before the test.

**Step 7. Stop and clean up**

```bash
sudo WAN_DEV=<WAN> tools/wan_cap.sh off                       # if you used the cap
sudo ./router/veriqos-router.sh reset configs/laptop-router.json   # removes CAKE and the veriqos nftables table
```

NAT, DHCP and the LAN connection stay with NetworkManager (`nmcli connection down veriqos-lan` removes them).

## 4. Will you get our numbers?

| What | Expect |
|---|---|
| LAB tests | The same pattern and the same pass/fail; milliseconds differ with your CPU and VM |
| REAL tests on your own setup | The same direction (VeriQoS vs a normal router) where your line has a big buffer; the size of the gain depends on your line, Wi-Fi, devices and apps. Our numbers came from one home on one mobile line |
| The ML detector on your traffic | Runs as is; it was trained on our devices and apps, so check it with `tools/classify_pcap.py` first |

## 5. On a real home router (OpenWrt)

The same code runs on a router with OpenWrt; only the config changes (`configs/openwrt.example.json`: download
shaped on `br-lan`, upload on `wan`). We checked the TP-Link Archer C6 v3.x (MediaTek MT7621, OpenWrt device
`tplink_archer-c6-v3`; v4 is not supported). Steps, packages and the checks to do first (free flash for Python, CPU
at your line speed, flow offloading off): [PORTING.md](../PORTING.md).

Status: **not done yet.** Our Archer C6 runs the stock firmware as a plain access point. Two paths are open:
the whole controller on the router (Python fits in about 7 MB of the 16 MB flash; CPU must be measured), or
**split mode**: CAKE on the router, the controller on another machine sending `tc`/`nft` commands over one SSH
session (`veriqos/runner.py`, `"exec"` in the config; offline-tested, not yet run on the Archer).
