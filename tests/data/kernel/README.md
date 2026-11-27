# Kernel and gateway fixtures

| File | Origin |
| --- | --- |
| `cake_loaded_1.json`, `cake_loaded_2.json` | **Real kernel output**: `tc -s -j qdisc show` (iproute2 5.15, Linux 6.8 arm64), CAKE `bandwidth 8mbit diffserv4 dual-dsthost nat` on a veth pair, 1 s apart, with an ECN-capable UDP flood in Best Effort and nft-marked UDP in Video (27 Nov 2026, Cowork Linux VM, user namespace). |
| `qdisc_noqueue.json` | Real kernel output for the same veth before CAKE was added. |
| `nft_intent.json` | Real `nft -j list table inet veriqos` (nftables 1.0.2) for two marker-style rules with counters and comment `intent r1`. |
| `iw_station_dump.txt`, `dnsmasq.leases`, `neigh.json` | **Synthetic**, written in the documented formats of `iw dev ap0 station dump`, the NetworkManager dnsmasq lease file and `ip -j neigh`. Replace with captures from the Ubuntu gateway (commands in docs/DASHBOARD_TESTING.md). |
