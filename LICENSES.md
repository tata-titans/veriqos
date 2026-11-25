# Licences

VeriQoS code in this repository was written for the TELIPORT S4 entry. No third-party source code is
copied into it. Pick a licence before publishing anything; note the Unstop listing says submitted ideas
may become Tata Elxsi's property, so keep the repository PRIVATE and ask the organisers first.

Tools VeriQoS uses as separate programs (not bundled):

| Tool | Used for | Licence |
|---|---|---|
| Linux kernel: CAKE, netem, fq_codel, u32, skbedit, nftables, namespaces | shaping, lab | GPL-2.0 |
| iproute2 (`ip`, `tc`) | configuring the kernel | GPL-2.0 |
| nftables (`nft`) | priority marking on real routers | GPL-2.0 |
| iperf3 | download/upload traffic in tests | BSD-3-Clause |
| Python 3 standard library | controller, detector, tests | PSF |
| matplotlib | graphs | matplotlib licence (PSF-based, BSD-compatible) |
| cake-autorate (optional, `tools/get_cake_autorate.sh`) | head-to-head comparison only, downloaded to `third_party/` (git-ignored) at a pinned commit | GPL-2.0 |
| fping (optional) | needed by cake-autorate | BSD-style (fping licence) |

Running GPL programs as separate tools does not put VeriQoS under the GPL. Do not copy code from
cake-autorate into this repository.
