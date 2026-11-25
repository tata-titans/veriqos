# VeriQoS Lab - household ("busy evening") update, 31 Oct 2026

New test: `sudo python3 run_experiment.py household` (10 runs x 4 settings, about 65 min;
`--quick` = 1 run each, about 7 min). Output: results/household_<date>/household.png + summary.md.

Story (80 s): work call + online game from 0 s; 3 TVs stream 3 Mbit/s video in 4 s chunks
from 5 s; PC starts a big download (8 streams) at 10 s; line drops 100 -> 20 Mbit/s at 30 s;
back to 100 at 60 s. Every device has its own address (console 10.0.1.30, TVs 10.0.1.41-43).

Files changed
- veriqos/probe.py: `chunks` (TCP video-chunk server) and `tv` (TV player: records every chunk
  and whether it arrived before the next one was due).
- run_experiment.py: `household` scenario; adds the device addresses; starts game + TVs.
- make_report.py: household report (3-strip graph: call/game delay, late TV chunks, internet
  used vs real line speed; table incl. TV late chunks, Jain's fairness, PC download minimum).
  Runs where the whole VM paused (> 1 s gap in the call probe) are left out and listed.
- veriqos/controller.py (found with the household traffic, applied to every scenario):
  1. BUSY_LOAD was defined twice (0.75 and 0.5); the second silently changed the speed
     control. The self-checker's value is now VERIFY_BUSY_LOAD.
  2. After a queue starts at some speed, probes stay just below it (98%) for 10 s
     instead of repeatedly overshooting it (each overshoot was a lag bump for calls).
  3. Burst line-speed readings above 110% of the plan speed are ignored (VM timer glitches
     produced readings like 11,000 Mbit/s and made the limit jump to 99 on a 20 Mbit/s line).
     A jump that the line cannot carry is treated as "line slower" within 3 s.
  4. Cuts made because the line got slower no longer count towards the "3 useless cuts"
     flood guard. Before, the guard could fire right after a real drop and restore the
     OLD 94 Mbit/s limit -> 500+ ms lag for 10 s.
