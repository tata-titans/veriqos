"""tools/make_laptop_config.pick: WAN/LAN choice from `ip -j` output. Offline."""
import os, sys, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import make_laptop_config as M  # noqa: E402

ROUTES = [{"dst": "default", "gateway": "172.20.10.1", "dev": "enx8a3c1c000000", "metric": 100},
          {"dst": "default", "gateway": "192.168.1.1", "dev": "wlp0s20f3", "metric": 600}]
ADDRS = [{"ifname": "lo", "addr_info": [{"family": "inet", "local": "127.0.0.1", "prefixlen": 8}]},
         {"ifname": "enx8a3c1c000000", "addr_info": [{"family": "inet", "local": "172.20.10.4", "prefixlen": 28}]},
         {"ifname": "docker0", "addr_info": [{"family": "inet", "local": "172.17.0.1", "prefixlen": 16}]},
         {"ifname": "wlp0s20f3", "addr_info": [{"family": "inet", "local": "10.42.0.1", "prefixlen": 24},
                                                {"family": "inet6", "local": "fe80::1", "prefixlen": 64}]}]


class PickTests(unittest.TestCase):
    def test_iphone_usb_wan_and_nm_hotspot_lan(self):
        wan, lan, net = M.pick(ROUTES, ADDRS)
        self.assertEqual((wan, lan, str(net.network), str(net.ip)), ("enx8a3c1c000000", "wlp0s20f3", "10.42.0.0/24", "10.42.0.1"))

    def test_overrides(self):
        wan, lan, net = M.pick(ROUTES, ADDRS, wan="enx8a3c1c000000", lan="docker0")
        self.assertEqual(lan, "docker0")

    def test_no_default_route_is_a_clear_error(self):
        with self.assertRaises(SystemExit):
            M.pick([], ADDRS)

    def test_no_hotspot_is_a_clear_error(self):
        with self.assertRaises(SystemExit):
            M.pick(ROUTES, ADDRS[:2])


if __name__ == "__main__":
    unittest.main()
