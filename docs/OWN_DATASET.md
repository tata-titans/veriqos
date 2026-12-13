# Our own labelled dataset (plan, fixed 28 Nov 2026, before any recording)

## Why we need it
The first ML model (`rf_t1`, since removed from the repository for licence reasons) was trained on two lab datasets
(VNAT and Purdue VCA). Neither one
was recorded on a gateway like ours, neither has **YouTube over QUIC** or **online games**, and Purdue is
research-use only. Our own recordings fix all three: they are what our detector really sees, they cover the apps
an Indian home uses, and we own them, so a model trained on them (plus CC BY data) is clean to hand to Tata Elxsi.

## The idea in one paragraph
One device does **one known thing at a time** (a Meet call, a BGMI match, a YouTube video, a download). A script
tells you what to start, starts the clock when you press Enter and beeps when time is up. Meanwhile it records
**only packet headers** (time, size, direction, protocol, ports) on the same interface the detector listens to.
Because we know which device did what and when, every packet gets its label from the schedule; no guessing and no
looking inside packets. Later, a converter turns the recordings into the same feature rows the model already
trains on, and a separate "lockbox" day that the model never sees decides whether a new model ships.

## What to record and how much

| Label | What | Apps to spread over | Minimum sessions | Minutes each |
|---|---|---|---|---|
| `call` | Video and voice calls | Meet, Zoom, Teams, WhatsApp, Discord; camera on/off, screen share | 20 | 4-5 |
| `interactive` | Real-time online games | BGMI, Free Fire, COD Mobile, Clash Royale, one PC game | 12 | 5 |
| `streaming` | Video and music | YouTube in Chrome (QUIC) and the app, Netflix, Prime, JioHotstar, Shorts/Reels, Spotify | 15 | 4 |
| `bulk` | Downloads and uploads | Ubuntu ISO, Steam/Epic, app updates, Google Drive upload, photo backup | 12 | 3-5 |
| `web` | Normal browsing (test only) | News, shopping, Gmail/Docs, Wikipedia/Reddit | 8 | 3 |

About a third of the sessions are **mixed**: two devices at once on a busy line (a call during a download, a game
while YouTube plays). That is exactly when VeriQoS has to get it right, and calls look different on a busy line.

**How much is enough?** What counts is the number of separate sessions, not hours. Each session is one honest test
example, because its windows are all alike. The four plans in `ml/plans/` give about 23 calls, 12 games, 16 videos,
15 downloads and 9 browsing sessions: about 75 minutes of recording per day, over 4 days. That is enough to catch
big mistakes (for example, YouTube put in the priority lane), but not to quote precise percentages. If games still
look weak after day 3, add a day of games.

## Once, before the first day
1. The gateway runs as usual (`docs/LAPTOP_ROUTER.md`): rules classifier, `detect.enabled: true`, `auto_protect: false`.
2. Client devices: at least 2 laptops and 3 phones of team members. The gateway laptop and the iPhone that gives
   the hotspot **cannot** be clients (their traffic does not pass through the lab Wi-Fi).
3. Keep one phone (call it `phone-c`) **only for day 4**. It is our "never seen device".
4. The other person in every call must be **outside** the lab Wi-Fi (on mobile data). If both ends are on
   VeriQoS-Lab, the call can go directly between them and never cross the internet side.
5. Only team devices join VeriQoS-Lab while recording. The recorder ignores devices that are not in the plan.

## Recording a day
```sh
# 1. dashboard -> devices: write today's addresses (they can change between days)
cp ml/plans/devices.example.csv ~/veriqos-data/devices.csv    # then edit the IPs
# 2. record (about 75 minutes; follow the prompts)
sudo python3 ml/record_session.py --config configs/laptop-router.json --plan ml/plans/day1.csv \
     --devices ~/veriqos-data/devices.csv --out ~/veriqos-data/2026-11-29_day1 --wan-note "iPhone hotspot, Jio 5G"
# day 4 only: add --lockbox
```
For every block the script says what to start on which device. Press Enter when it is **really** running (call
connected, video playing, match started). It beeps when time is up: stop it, then press Enter, or type `bad` if
something went wrong (the call dropped, a VPN was on, the wrong app ran). It then waits 30 s of quiet before the
next block. `activities.csv` is written as you go, so Ctrl-C loses nothing that is finished.

**Or record from the dashboard (no terminal).** Open `http://10.42.0.1:8080/dataset` (linked from the dashboard
header) on any device on VeriQoS-Lab. Pick the device, start the activity on it, and click its use case (Video call,
Voice call, Online game, Video streaming, Music, Download / upload, Browsing) the moment it is really running. The page
counts down the suggested minutes (or the minutes you type) and stops by itself; "Stop · something went wrong" or
"Mark bad" later keeps the session but labels it `skip`. "Delete" removes a session from the page, the totals and its
`by_use_case/` CSV, and moves its folder to `deleted/` in `dataset_dir` (not erased: move it back to undo). One device can run one session at a time, and the page holds a
30 s quiet gap on a device between sessions. A device that sends nothing for 10 s is flagged. It uses the live
detector's own capture (`detect.enabled: true`), so the controller must be running; no sudo is needed in a terminal.
Each session is saved in `dataset_dir` (default `~/veriqos-data` of the config file's owner) as its own folder in the
same format as `record_session.py` (`prepare_own.py` reads it unchanged), and one CSV per use case lists every session
of that use case: `by_use_case/video_call.csv`, `by_use_case/game.csv`, and so on. While `record_session.py` runs
in a terminal, the same page also shows its progress.

### Rules for clean labels
- **One activity per device at a time.** Light apps idling in the background (WhatsApp, Gmail, an idle browser tab)
  can stay open: that is real life, and their small flows are dropped by the 10% rule below. Stop anything **heavy**:
  iCloud/Google Photos/Drive/OneDrive/Dropbox sync, Time Machine, system and app updates, game launchers. Don't
  actively use a second app on that device during the session. On phones, pause photo backup and auto-updates for the day.
- Leave Wi-Fi on VeriQoS-Lab and mobile data **off** on the client phones, and no VPN.
- YouTube in Chrome should use QUIC (the default). The label check warns if it fell back to TCP.
- Spread each app over at least 2 devices and 2 days, so the model learns the app, not the phone.
- Write down anything odd as the note. If in doubt, mark it `bad`: a missing session is better than a wrong label.

## Privacy (metadata only)
- The recorder copies at most 80 bytes per packet and keeps only time, size, direction, protocol and ports.
  **Payload is never read or stored**, and no DNS names or SNI are recorded.
- The **remote address** is replaced by a keyed hash. The key is random for each recording and is never written
  down, so the file does not say which servers anyone visited.
- Feature rows contain no addresses at all. Device, day and app are text columns used only for splits.
- Raw recordings (`~/veriqos-data/`) stay on the team's laptops, never in Git (`.gitignore` blocks them).
  Only record team members who agreed, on their own devices.

## Turning recordings into training rows
On the training laptop:
```sh
python ml/prepare_own.py --rec ~/veriqos-data/2026-11-29_day1 ~/veriqos-data/2026-11-30_day2 \
    ~/veriqos-data/2026-12-01_day3 ~/veriqos-data/2026-12-02_day4 --lockbox-device phone-c \
    --out features/own.parquet --gateway-out features/own_gw --qa results/own_labels.md
```
How a flow gets its label: the packets of the activity's device inside its time window are grouped into flows with
the gateway's own flow key. A flow keeps the label only if it carries at least 10% of that activity's bytes or
packets. Small flows (ads, telemetry, a sync in the background) are left out, because nobody knows what they were.
DNS, DHCP, mDNS and similar are dropped. **Read `results/own_labels.md` after every day**: it shows progress
against the targets and warns about anything odd (a game at download speed, a call over TCP, a silent device).

## Splits: keeping the test honest
- **Never split windows or flows at random.** A call's windows all look alike, so a random split puts the same call
  in training and test and gives a fake high score. Every split here is by **session** (one activity on one device).
- For choices during development (features, settings), use splits by session, and also try leaving out a whole
  **day** or a whole **device**. A model that only works on the phones it was trained on is not ready.
- **The lockbox** = all of day 4 (recorded with `--lockbox`) plus every session of `phone-c`. `prepare_own.py`
  writes it to `features/own_lockbox.parquet`, a separate file that no training command reads. It is looked at
  once per candidate model, after all choices are made, and the result is reported whatever it is.

## Training and the ship rule
Train the candidate with the shipped recipe on VNAT + Purdue + our own training rows (equal weight per dataset):
```sh
python ml/export_model.py --data features/vnat.parquet features/purdue.parquet features/own.parquet --equal-weight ...
```
then check it on the lockbox, replaying every lockbox flow through the gateway's own `FlowWatch`:
```sh
python ml/eval_own.py --train features/vnat.parquet features/purdue.parquet features/own.parquet \
    --rec ~/veriqos-data/2026-12-02_day4 --lockbox-device phone-c --out results/own_check
```
`eval_own.py` reports, for the rules, the shipped model file and the candidate:
- **A.** Streaming, bulk and web flows ever put in the priority lane (false alarms; lower is better).
- **B.** Game sessions whose main flow was ever protected.
- **C.** Call sessions whose main flow was protected for at least half of the call.

**Rule, fixed now:**
- *Replace the shipped ML file* only if the candidate does no worse than the shipped file on A, B and C.
- *Make ML the default instead of the rules* only if the candidate: has no more false alarms than the rules
  **and** at most 5% (A); protects at least as many games as the rules (B); and protects **at least 95%** of
  calls for most of the call, **more** than the rules do (C).
- The old ship rule (`docs/ML_SHIP_RULE.md`, checks A-E on VNAT and Purdue) must also still pass.

A commercial-safe variant (trained on our own data plus CC BY sets only, no Purdue or VNAT) is checked the same way.

## Result (4 Dec 2026)
See `docs/OWN_MODEL.md`: own-data model `veriqos/models/own_gw.json.gz` (every gateway second + a 0.90 confidence gate),
lockbox 0 of 18 false alarms, 3 of 3 games, 4 of 5 calls; replace-file rule PASS, ML-default rule NOT YET. Next: the
impact test in `docs/IMPACT_TEST_PLAN.md`.

## What this dataset cannot tell us
- It is one gateway, one mobile network and a few devices. Other homes, ISPs and Wi-Fi will differ.
- Labels come from the schedule. A background app that slips in can still be mislabelled; the 10% rule and the
  label check reduce this but cannot remove it.
- Around 20 sessions per class is a small test. Report results as counts ("5 of 6 calls"), not as precise percentages.
