# One laptop: call + download on the same device

**Question.** One laptop, one Chrome: a Teams/Meet video call in one tab and a big download in another. Nothing else
on the network. Does VeriQoS keep the call good?

**Why it is a different test.** CAKE (VeriQoS's queue) already shares the line fairly between *connections*, not
only between devices. So the call does not wait behind the download's queue even with no priority at all. But a call
inside a busy laptop only gets its fair share: with a 4-stream download that is 1/5 of the line, about 0.8 Mbit/s at
a 4 Mbit/s limit. That is where protection should matter.

How VeriQoS picks what to protect (checked in code, 9 Dec 2026):

| Setup | What gets the priority lane | Same-laptop download |
|---|---|---|
| Automatic protection (ML) | the call's own connection (device + UDP + port), `controller.auto_protect` | stays normal |
| Prioritise my call | **all UDP** of the device, `controller.intent_filters` | TCP download stays normal; a **QUIC (HTTP/3, UDP 443)** download or YouTube would be boosted too |

So for this test Chrome's QUIC is turned off (`chrome://flags/#enable-quic` = Disabled). WebRTC calls do not use
QUIC, so the call is not affected. The gateway also checks: it reads the laptop's flows (header fields only) and
flags UDP-to-port-443 traffic.

## Setups (rotated every round, blind)

| Arm | Constant line (default) | Changing line |
|---|---|---|
| `off` | no router QoS | no router QoS |
| `cake` | plain CAKE at the speed limit | plain CAKE at the typed-in limit, never changed |
| `ml` | VeriQoS at the same fixed limit + automatic protection | VeriQoS autorate + automatic protection |
| `prio` | VeriQoS at the same fixed limit + Prioritise my call | VeriQoS autorate + Prioritise my call |
| `auto` (optional) | not offered: it equals `cake` here | VeriQoS autorate, no priority |

Constant line: every shaped setup uses the SAME fixed limit, so `ml`/`prio` vs `cake` measures protection only.
Changing line: the emulated line steps (default 20 → 3 → 20 Mbit/s every phase, `tools/wan_cap.sh`), so the result
mixes "follows the line" and protection; tick `auto` to separate them.

What runs on the call laptop besides the call: download (the Test page runs a 4-stream download), upload (the page
runs a 2-stream upload), YouTube (played by hand in another tab). The page starts the download/upload when the test
starts and stops them when it ends.

Defaults: 4 rounds × 3-minute phases, first 45 s not scored, limit 4 down / 3 up (constant) → about 48 min with 4 setups.

## Rule (fixed 9 Dec 2026, before any data)

Primary, for each VeriQoS setup (`ml`, `prio`, `auto`) against plain CAKE, paired by round, on the call's own WebRTC
stats (`chrome://webrtc-internals` dump, uploaded on the Test page):

- A round is **better** if at least one of these holds and none is worse by the same margin:
  call RTT ≥ 10 ms lower · received video bitrate ≥ 15% higher · frozen video ≥ 1 s less.
  It is **worse** in the mirror case. A round where the call has data with plain CAKE but none with VeriQoS counts as worse.
- **WINS** = better in all rounds but at most one, with at least 4 usable rounds. **LOSES** = worse in all but at
  most one. Otherwise NO CLEAR EFFECT. Fewer than 4 usable rounds: describe, do not conclude.

Rounds left out (decided by the gateway's numbers, before looking at the call):
- the laptop's download (or upload, if chosen) ran less than 80% of a phase's scored seconds (≥ 0.2 Mbit/s);
- in a `prio` phase, the laptop carried ≥ 0.5 Mbit/s of QUIC (UDP 443), so the download shared the priority.

Guardrail (no starvation): the laptop's download (and upload) keeps ≥ 50% of the speed it had with plain CAKE in the
same round (median over rounds).

Also reported, not part of the rule: video height and frame rate, audio concealment, `off` vs every setup, the
share of the laptop's traffic on UDP, blind ratings (call, and YouTube if chosen).

## Limits of this test

One laptop, one call app, one network: describe it, do not generalise. A changing line is emulated on the gateway.
QUIC is turned off by hand; in real homes Prioritise my call would also boost QUIC downloads on the same device
(design note: a later fix could leave out flows the detector calls a download). Dataset recording is off for this
preset, because a per-device label would call the download "video call".
