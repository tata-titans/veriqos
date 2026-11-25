# Changes

## Round 2 build (25 Nov 2026), on top of lab v6

The speed-control logic (jobs 1, 2, 4) is unchanged from v6, which produced the measured
household_v7 results. Everything below is new.

1. **One config file per site** (`veriqos/config.py`, `configs/`): interfaces, home address ranges,
   speed checker, marking method, safe limits. The same code runs in the lab, on a laptop router and on
   OpenWrt. `--plan-down/--plan-up` still work.
2. **Real-router speed checker**: ICMP timestamp requests to public servers; per-server "normal" delay
   so clock differences cancel; plain ping fallback. Lab test `realmode`.
3. **nftables marking** (`veriqos/marker.py`): sees home addresses before NAT, both directions, IPv4 + IPv6.
   tc marking kept for the lab (same filters as v6).
4. **Live detector wired into the controller** (`veriqos/flowwatch.py`): labels + confidence + reasons per
   flow every 2 s; `vq flows`; `vq correct` (saved, always wins); optional auto-protect through the
   self-checker; flows log `flows.jsonl`.
   - Found in testing: a call that starts on a busy line was not recognised when listening on the home
     side (0/21 windows), but was on the internet side (21/21), because our own fair queue spreads out
     the video frames. The detector now listens on the internet side and maps NAT'd flows back to home
     devices with conntrack.
   - Verdicts are "sticky": a flow seen as a call stays a call unless 5 confident bulk windows in a row.
5. **Bulk floor guard**: with any priority on, everyone else must keep >= 25% of the limit while they
   have data waiting, measured from CAKE's per-lane counters; otherwise priority off + receipt.
6. **Fail-safe watchdog** (`veriqos/watchdog.py`): heartbeat 5x/s; silent > 2 s -> safe fixed limit
   (lower of last limit and 18% of plan) and priorities removed; receipt when the controller is back.
7. **New tests**: `detect`, `detect_late`, `crash`, `drop6` (IPv6), `h2h` (cake-autorate), `realmode`.
8. **Real router script** `router/veriqos-router.sh` (start / stop / status / check-reflectors).
9. `Makefile`, unit tests (`tests/`), `SETUP_VM.md`, `PORTING.md`, `LIMITATIONS.md`, `LICENSES.md`.
10. Removed the `spike` test (it needed a copy of the v5 controller).
