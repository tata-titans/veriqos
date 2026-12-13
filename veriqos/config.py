"""VeriQoS site configuration: one small JSON file says WHERE VeriQoS runs.

The same controller code runs in three places; only this file changes:
  configs/lab.json             the network-namespace lab (default, used by all experiments)
  configs/laptop-router.json   an Ubuntu laptop acting as the home router (Ethernet WAN, Wi-Fi LAN)
  configs/openwrt.json         a real OpenWrt router (e.g. TP-Link Archer C6 v3)

Keys (all optional; missing keys take the lab values below):
  plan_down_mbit / plan_up_mbit  the speed on the bill
  min_down_mbit / min_up_mbit    VeriQoS never shapes below this
  floor_of_start                 optional (default 0.20): autorate also never goes below this share of the start limit
  down_dev    interface whose EGRESS carries the download to the home (LAN side: lan0, br-lan, wlan0)
  up_dev      interface whose EGRESS carries the upload to the internet (WAN side: wan0, eth0, wan)
  lan_dev     interface the traffic detector listens on (normally = down_dev)
  lan_prefixes  home address ranges, IPv4 and IPv6 (only these devices can be prioritised)
  probe       {"mode": "veriqos", "reflector": ip, "src": ip}   own echo server (lab): one-way delays + speed bursts
              {"mode": "icmp", "reflectors": [ip, ...]}         public servers (real homes): ICMP timestamps
  marker      "tc"  = tc u32 filters on down_dev/up_dev (lab; works without NAT)
              "nft" = nftables rules in the forward path (real routers: sees home addresses before NAT)
  cake_down_opts / cake_up_opts  extra CAKE words, e.g. "nat" on a router that does NAT
  failsafe_down_mbit / failsafe_up_mbit  fixed safe limits the watchdog applies if the controller dies
  detect      {"enabled": true, "auto_protect": false, "side": "wan", "classifier": "rules", "ml_model": null,
               "display_s": 5}
              display_s = how often the dashboard's flow labels change (majority of the 2 s detector steps in
              that block; 2-60 s). Display only: decisions still use every 2 s step.
              classifier = which one decides at start ("rules" or the EXPERIMENTAL "ml"; the dashboard can switch it
              live); ml_model = path of the exported forest (null = veriqos/models/own_gw2.json.gz). auto_protect =
              act on it; side = where it listens: "wan" (up_dev, before our own shaper: recommended, measured
              better) or "lan" (lan_dev)
  state_dir   where heartbeat, user corrections and logs live
  dataset_dir where sessions recorded from the dashboard's Dataset page are saved (default: ~/veriqos-data of the
              config file's owner; files are owned by that user). Needs detect.enabled
  api_bind    address the API + dashboard listen on (default 127.0.0.1 = router only; on a router use the
              LAN address so phones/laptops in the home can open the dashboard. The API has no login: LAN only)
  line_api    optional URL of a line laptop (line/line.py serve) for the dashboard's line-speed slider
  label       optional text shown on the dashboard (e.g. "VM live lab · real internet")
"""
import ipaddress, json, os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

DEFAULTS = {
    "name": "lab",
    "plan_down_mbit": 100, "plan_up_mbit": 20,
    "min_down_mbit": 5, "min_up_mbit": 2,
    "down_dev": "lan0", "up_dev": "wan0", "lan_dev": None,
    "lan_prefixes": ["10.0.1.0/24", "fd00:1::/64"],
    "probe": {"mode": "veriqos", "reflector": "198.51.100.10", "src": "198.51.100.1"},
    "marker": "tc",
    "cake_down_opts": "diffserv4 dual-dsthost", "cake_up_opts": "diffserv4 dual-srchost",
    "failsafe_down_mbit": None, "failsafe_up_mbit": None,      # None = 18% of the plan (the "CAKE fixed low" setting)
    "detect": {"enabled": True, "auto_protect": False, "side": "wan", "classifier": "rules", "ml_model": None,
               "display_s": 5.0},
    "api_port": 8080, "api_bind": "127.0.0.1", "line_api": None, "label": "",
    "state_dir": "/run/veriqos",
    "dataset_dir": None,   # dataset sessions recorded from the dashboard (/dataset); None = ~/veriqos-data of the config's owner
    "history": None,   # path of the dashboard history file (SQLite); None = no history (lab experiments)
    "exec": None,   # None = shape on this machine; split mode: {"ssh": {"host": ..., "key": ..., "known_hosts": ...}}
}


def load(path=None):
    cfg = json.loads(json.dumps(DEFAULTS))
    if path:
        with open(path) as f:
            user = json.load(f)
        for k, v in user.items():
            if k.startswith("_"):
                continue                     # comments
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    for env, key in (("PLAN_DOWN_MBIT", "plan_down_mbit"), ("PLAN_UP_MBIT", "plan_up_mbit")):
        if os.environ.get(env):
            cfg[key] = float(os.environ[env])
    if not cfg["lan_dev"]:
        cfg["lan_dev"] = cfg["down_dev"]
    if cfg["failsafe_down_mbit"] is None:
        cfg["failsafe_down_mbit"] = round(0.18 * cfg["plan_down_mbit"], 1)
    if cfg["failsafe_up_mbit"] is None:
        cfg["failsafe_up_mbit"] = round(0.18 * cfg["plan_up_mbit"], 1)
    validate(cfg)
    return cfg


def validate(cfg):
    for k in ("plan_down_mbit", "plan_up_mbit", "min_down_mbit", "min_up_mbit"):
        if not float(cfg[k]) > 0:
            raise ValueError(f"config: {k} must be > 0")
    if cfg["min_down_mbit"] >= cfg["plan_down_mbit"] or cfg["min_up_mbit"] >= cfg["plan_up_mbit"]:
        raise ValueError("config: minimum speed must be below the plan speed")
    fs = cfg.get("floor_of_start")
    if fs is not None and not (isinstance(fs, (int, float)) and 0 <= fs < 1):
        raise ValueError("config: floor_of_start must be a number from 0 to below 1 (share of the start limit)")
    for p in cfg["lan_prefixes"]:
        ipaddress.ip_network(p)
    if cfg["marker"] not in ("tc", "nft"):
        raise ValueError("config: marker must be 'tc' or 'nft'")
    if cfg.get("history") is not None and not (isinstance(cfg["history"], str) and cfg["history"]):
        raise ValueError("config: history must be null or a file path")
    ex = cfg.get("exec")
    if ex is not None:
        if not (isinstance(ex, list) and ex) and not (isinstance(ex, dict) and isinstance(ex.get("ssh"), dict)
                                                      and ex["ssh"].get("host") and ex["ssh"].get("known_hosts")):
            raise ValueError("config: exec must be null, a command list, or {'ssh': {'host', 'known_hosts', ...}}")
        if cfg["detect"].get("enabled"):
            raise ValueError("config: the live detector needs the router's packets; set detect.enabled=false in split mode")
    if cfg["detect"].get("classifier", "rules") not in ("rules", "ml"):
        raise ValueError("config: detect.classifier must be 'rules' or 'ml'")
    ds = cfg["detect"].get("display_s", 5.0)
    if isinstance(ds, bool) or not isinstance(ds, (int, float)) or not 2 <= ds <= 60:
        raise ValueError("config: detect.display_s must be a number of seconds from 2 to 60")
    mode = cfg["probe"].get("mode")
    if mode == "veriqos":
        ipaddress.ip_address(cfg["probe"]["reflector"])
    elif mode == "icmp":
        if not cfg["probe"].get("reflectors"):
            raise ValueError("config: probe.reflectors needs at least one address")
        for r in cfg["probe"]["reflectors"]:
            if ipaddress.ip_address(r).version != 4:
                raise ValueError("config: ICMP timestamp reflectors must be IPv4 addresses")
    else:
        raise ValueError("config: probe.mode must be 'veriqos' or 'icmp'")


def lan_networks(cfg):
    return [ipaddress.ip_network(p) for p in cfg["lan_prefixes"]]


def in_lan(cfg, ip):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(a in n for n in lan_networks(cfg))
