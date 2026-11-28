#!/usr/bin/env python3
"""Switch the internet line (WAN) between saved networks, e.g. college Wi-Fi and the iPhone hotspot.

One-time, while connected to each network (on the gateway laptop):
    sudo python3 tools/wan.py save college --down 120 --up 80      # remembers the Wi-Fi wlo1 is on now
    sudo python3 tools/wan.py save hotspot --down 40 --up 15
Then, any time:
    sudo python3 tools/wan.py college       # or: hotspot
    sudo python3 tools/wan.py status        # which saved line is in use, gateway, quick ping
    python3 tools/wan.py list

What a switch does on Linux (NetworkManager):
  1. stops VeriQoS if it is running (so CAKE never shapes a line at the wrong speed),
  2. joins the saved Wi-Fi on the WAN interface (wlo1),
  3. brings the home hotspot (ap0 / VeriQoS-Lab) back up if the channel change dropped it,
  4. waits for the internet (default route + ping),
  5. if the profile has --down/--up: rewrites configs/laptop-router.json for that line,
  6. starts VeriQoS again if it was running before.
On macOS (a test Mac or the Multipass host) it only joins the saved Wi-Fi (save with --ssid NAME); the Mac
then uses that line, and so do its VMs.

Profiles live in configs/wan-profiles.local.json (git-ignored). No passwords are stored here: NetworkManager
(Linux) or the Keychain (macOS) already keep them from when you first joined each network.
Changes nothing except the Wi-Fi connection and, with speeds saved, configs/laptop-router.json.
"""
import argparse, json, os, platform, re, subprocess, sys, time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROFILES = os.path.join(HERE, "configs", "wan-profiles.local.json")
ROUTER_CFG = os.path.join(HERE, "configs", "laptop-router.json")
ROUTER_SH = os.path.join(HERE, "router", "veriqos-router.sh")
STATE_DIR = "/run/veriqos"
RESERVED = {"save", "list", "status", "forget", "help"}


# ---------- pure helpers (unit-tested) ----------

def split_terse(line):
    """Split one `nmcli -t` line on unescaped ':' and unescape '\\:' and '\\\\'."""
    out, cur, i = [], [], 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            cur.append(line[i + 1]); i += 2; continue
        if c == ":":
            out.append("".join(cur)); cur = []
        else:
            cur.append(c)
        i += 1
    out.append("".join(cur))
    return out


def active_connections(nmcli_terse):
    """`nmcli -t -f NAME,UUID,TYPE,DEVICE connection show --active` -> list of dicts."""
    rows = []
    for line in nmcli_terse.splitlines():
        if not line.strip():
            continue
        f = split_terse(line)
        if len(f) >= 4:
            rows.append({"name": f[0], "uuid": f[1], "type": f[2], "device": f[3]})
    return rows


def on_device(conns, dev):
    return next((c for c in conns if c["device"] == dev), None)


def default_route(ip_route_json):
    """`ip -j route show default` -> (dev, gateway) of the lowest-metric default route, or (None, None)."""
    routes = sorted((r for r in ip_route_json if r.get("dst") == "default" and r.get("dev")),
                    key=lambda r: r.get("metric", 0))
    return (routes[0]["dev"], routes[0].get("gateway")) if routes else (None, None)


def mac_default_route(route_get_text):
    """`route -n get default` (macOS) -> (interface, gateway)."""
    dev = re.search(r"interface:\s*(\S+)", route_get_text)
    gw = re.search(r"gateway:\s*(\S+)", route_get_text)
    return (dev.group(1) if dev else None, gw.group(1) if gw else None)


def mac_wifi_device(hardware_ports_text):
    """`networksetup -listallhardwareports` -> the Wi-Fi device name (en0 on most Macs)."""
    m = re.search(r"Hardware Port: (?:Wi-Fi|AirPort)\s*\nDevice: (\S+)", hardware_ports_text)
    return m.group(1) if m else None


def match_profile(profiles, conn_uuid=None, gateway=None):
    """Which saved profile is in use now: by NetworkManager connection, else by gateway address."""
    for name, p in profiles.items():
        if conn_uuid and p.get("uuid") == conn_uuid:
            return name
    for name, p in profiles.items():
        if gateway and p.get("gateway") == gateway:
            return name
    return None


def plan_switch(profile, current_uuid, veriqos_running):
    """The ordered steps of a Linux switch (pure, so the order is tested)."""
    steps = []
    already = profile.get("uuid") == current_uuid
    if veriqos_running and (not already or profile.get("down")):
        steps.append("stop_veriqos")
    if not already:
        steps.append("join_wan")
    steps.append("restore_lan" if profile.get("lan_uuid") else "check_lan")
    steps.append("wait_internet")
    if profile.get("down") and profile.get("up"):
        steps.append("write_config")
    if "stop_veriqos" in steps:
        steps.append("start_veriqos")
    return steps


# ---------- system access ----------

def run(cmd, check=True, timeout=60):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise SystemExit(f"failed: {' '.join(cmd)}\n{(r.stderr or r.stdout).strip()}")
    return r


def load_profiles():
    try:
        with open(PROFILES) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_profiles(p):
    os.makedirs(os.path.dirname(PROFILES), exist_ok=True)
    with open(PROFILES, "w") as f:
        json.dump(p, f, indent=2)


def is_mac():
    return platform.system() == "Darwin"


def linux_route():
    try:
        return default_route(json.loads(run(["ip", "-j", "route", "show", "default"]).stdout or "[]"))
    except (ValueError, SystemExit):
        return None, None


def route_now():
    if is_mac():
        return mac_default_route(run(["route", "-n", "get", "default"], check=False).stdout)
    return linux_route()


def nm_active():
    return active_connections(run(["nmcli", "-t", "-f", "NAME,UUID,TYPE,DEVICE", "connection", "show", "--active"]).stdout)


def veriqos_running():
    try:
        pid = int(open(os.path.join(STATE_DIR, "controller.pid")).read().strip())
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def router_cfg_devs():
    try:
        c = json.load(open(ROUTER_CFG))
        return c.get("up_dev"), c.get("lan_dev")
    except (OSError, ValueError):
        return None, None


def ping_ok(host="1.1.1.1"):
    wait = ["-t", "5"] if is_mac() else ["-W", "2"]   # macOS: whole-run timeout; Linux: per-reply timeout
    r = run(["ping", "-c", "3", *wait, host], check=False, timeout=20)
    m = re.search(r"= [\d.]+/([\d.]+)/", r.stdout)
    return r.returncode == 0, (float(m.group(1)) if m else None)


def wait_internet(dev=None, seconds=40):
    t_end = time.time() + seconds
    while time.time() < t_end:
        d, gw = route_now()
        if d and (dev is None or d == dev):
            ok, rtt = ping_ok()
            if ok:
                return d, gw, rtt
        time.sleep(2)
    raise SystemExit(f"no internet after {seconds} s (default route {route_now()}). Check the Wi-Fi, then run status.")


# ---------- commands ----------

def cmd_save(a):
    if a.name in RESERVED:
        raise SystemExit(f"'{a.name}' is a command word; pick another name (e.g. college, hotspot)")
    profiles = load_profiles()
    p = {"saved": time.strftime("%Y-%m-%d %H:%M")}
    if a.down and a.up:
        p.update(down=a.down, up=a.up)
    if is_mac():
        if not a.ssid:
            raise SystemExit("on macOS give the Wi-Fi name: tools/wan.py save NAME --ssid 'Wi-Fi name'")
        dev = mac_wifi_device(run(["networksetup", "-listallhardwareports"]).stdout)
        p.update(os="mac", ssid=a.ssid, device=dev)
        d, gw = route_now()
        if a.here:
            p["gateway"] = gw
    else:
        cfg_wan, cfg_lan = router_cfg_devs()
        wan = a.wan or cfg_wan or linux_route()[0]
        lan = a.lan or cfg_lan
        conns = nm_active()
        c = on_device(conns, wan)
        if not c:
            raise SystemExit(f"no active NetworkManager connection on {wan}. Join the network first (nmcli device wifi connect ...).")
        p.update(os="linux", wan=wan, name=c["name"], uuid=c["uuid"], gateway=linux_route()[1])
        lc = on_device(conns, lan) if lan else None
        if lc:
            p.update(lan=lan, lan_name=lc["name"], lan_uuid=lc["uuid"])
        else:
            print(f"note: no hotspot connection active on {lan or '(LAN unknown)'}; it will not be restored after a switch")
    profiles[a.name] = p
    save_profiles(profiles)
    print(f"saved '{a.name}': {json.dumps(p)}\n-> {PROFILES}")


def cmd_list(a):
    profiles = load_profiles()
    if not profiles:
        print("no saved lines yet: connect to a network, then: sudo python3 tools/wan.py save NAME --down X --up Y")
    for n, p in profiles.items():
        speeds = f"{p['down']:g}/{p['up']:g} Mbit/s" if p.get("down") else "no speeds saved"
        print(f"  {n:10s} {p.get('name') or p.get('ssid')}  ({speeds})")


def cmd_status(a):
    profiles = load_profiles()
    dev, gw = route_now()
    uuid = None
    if not is_mac():
        c = on_device(nm_active(), dev) if dev else None
        uuid = c and c["uuid"]
    name = match_profile(profiles, uuid, gw)
    ok, rtt = ping_ok() if dev else (False, None)
    print(f"line in use : {name or 'not a saved line'}\ninternet via: {dev} gateway {gw}\n"
          f"ping 1.1.1.1: {'ok, ' + format(rtt, '.0f') + ' ms avg' if ok else 'FAILED'}")
    if not is_mac():
        print(f"VeriQoS     : {'running' if veriqos_running() else 'not running'}")


def switch_mac(name, p):
    print(f"joining Wi-Fi '{p['ssid']}' on {p['device']} (password from the Keychain) ...")
    r = run(["networksetup", "-setairportnetwork", p["device"], p["ssid"]], check=False, timeout=60)
    if r.returncode != 0 or "Error" in (r.stdout + r.stderr) or "Could not" in (r.stdout + r.stderr):
        raise SystemExit(f"could not join '{p['ssid']}': {(r.stdout + r.stderr).strip()}")
    d, gw, rtt = wait_internet(p["device"])
    print(f"now on '{name}': internet via {d}, gateway {gw}, ping {rtt:.0f} ms. "
          "macOS may auto-join another saved network later: untick Auto-Join for the one you are not using.")


def switch_linux(name, p):
    conns = nm_active()
    cur = on_device(conns, p["wan"])
    running = veriqos_running()
    steps = plan_switch(p, cur and cur["uuid"], running)
    print(f"switching internet to '{name}' ({p['name']}) on {p['wan']}: {', '.join(steps)}")
    for s in steps:
        if s == "stop_veriqos":
            run(["sh", ROUTER_SH, "stop", ROUTER_CFG])
            print("  VeriQoS stopped")
        elif s == "join_wan":
            run(["nmcli", "--wait", "40", "connection", "up", "uuid", p["uuid"], "ifname", p["wan"]], timeout=60)
            print(f"  joined {p['name']}")
        elif s == "restore_lan":
            if not any(c["uuid"] == p["lan_uuid"] for c in nm_active()):
                run(["nmcli", "--wait", "30", "connection", "up", "uuid", p["lan_uuid"]], timeout=45)
                print(f"  home hotspot {p.get('lan_name')} restarted on the new channel (clients reconnect by themselves)")
            else:
                print(f"  home hotspot {p.get('lan_name')} still up")
        elif s == "check_lan":
            print("  (no home hotspot saved in this profile; not checked)")
        elif s == "wait_internet":
            d, gw, rtt = wait_internet(p["wan"])
            print(f"  internet OK via {d}, gateway {gw}, ping {rtt:.0f} ms")
        elif s == "write_config":
            run([sys.executable, os.path.join(HERE, "tools", "make_laptop_config.py"), "--down", str(p["down"]),
                 "--up", str(p["up"]), "--wan", p["wan"]] + (["--lan", p["lan"]] if p.get("lan") else []))
            print(f"  configs/laptop-router.json rewritten for {p['down']:g}/{p['up']:g} Mbit/s")
        elif s == "start_veriqos":
            run(["sh", ROUTER_SH, "start", ROUTER_CFG], timeout=120)
            print("  VeriQoS started again")
    if not p.get("down"):
        print("note: no speeds saved for this line, so configs/laptop-router.json was left as it was. "
              "Save them with: sudo python3 tools/wan.py save " + name + " --down X --up Y")
    print(f"done: internet now via '{name}'.")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__.strip()); return
    if argv[0] == "save":
        ap = argparse.ArgumentParser(prog="wan.py save")
        ap.add_argument("name"); ap.add_argument("--down", type=float); ap.add_argument("--up", type=float)
        ap.add_argument("--wan", help="Linux: WAN interface (default: from configs/laptop-router.json, else default route)")
        ap.add_argument("--lan", help="Linux: hotspot interface (default: from configs/laptop-router.json)")
        ap.add_argument("--ssid", help="macOS: the Wi-Fi name")
        ap.add_argument("--here", action="store_true", help="macOS: also record the current gateway (if on it now)")
        return cmd_save(ap.parse_args(argv[1:]))
    if argv[0] == "list":
        return cmd_list(None)
    if argv[0] == "status":
        return cmd_status(None)
    if argv[0] == "forget":
        profiles = load_profiles(); profiles.pop(argv[1], None); save_profiles(profiles)
        print(f"forgot '{argv[1]}'"); return
    name = argv[0]
    profiles = load_profiles()
    if name not in profiles:
        raise SystemExit(f"no saved line '{name}'. Saved: {', '.join(profiles) or 'none'}. See: tools/wan.py help")
    p = profiles[name]
    if p.get("os") == "mac":
        if not is_mac():
            raise SystemExit(f"'{name}' was saved on a Mac")
        return switch_mac(name, p)
    if is_mac():
        raise SystemExit(f"'{name}' was saved on Linux")
    if os.geteuid() != 0:
        raise SystemExit("run with sudo (it may stop/start VeriQoS)")
    return switch_linux(name, p)


if __name__ == "__main__":
    main()
