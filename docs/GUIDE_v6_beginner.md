> **Note (Nov 2026):** this is the original Round 1 beginner guide for the v6 lab. For the current code use `SETUP_VM.md` (VM) and `PORTING.md` (real routers). The commands below still work, but the folder is now `~/veriqos`.

# VeriQoS Lab: step-by-step build guide (beginner friendly)

You do **not** need to know networking to follow this. Copy each command exactly.
Total time: about **2 hours** the first time (most of it waiting).

---

## 0. What you will have at the end

1. **One graph** (`timeline.png`) showing a video call's delay during a big download,
   when the internet suddenly slows from 100 to 20 Mbit/s, for 4 router settings:
   - a normal router
   - a router with fixed smart queueing (CAKE) set high
   - a router with CAKE fixed low
   - **VeriQoS**
2. **One table** (`summary.md`) with the real measured numbers.
3. **One "receipt"** proving VeriQoS undoes a bad change by itself (`rollback.png`).
4. **One "prioritise my call" result** (`intent.png`).

These go on your one-slide submission.

---

## 1. Words you will see (only these 8)

| Word | Meaning |
|---|---|
| **Linux / Ubuntu** | The operating system routers run on. We run it inside your Mac. |
| **VM (virtual machine)** | A computer inside your computer. Multipass makes one for us. |
| **Terminal** | The window where you type commands. |
| **sudo** | "Run as administrator". Needed for network commands. |
| **Namespace** | A pretend computer inside Linux. We make 4: home, router, ISP line, server. |
| **Queue** | The line of packets waiting to go through. Long queue = laggy call. |
| **CAKE** | A free, built-in Linux tool that manages the queue smartly. |
| **netem** | A built-in Linux tool that pretends to be a slow internet line. We use it as our fake ISP. |

---

## 2. Get Linux on your Mac (15 minutes, once)

1. Install **Multipass**, Canonical's free tool for running Ubuntu inside your Mac.
   - Go to https://canonical.com/multipass/install and download the macOS installer.
   - Open the downloaded file and click through the installer.
2. Open the **Terminal** app (press Cmd+Space, type `Terminal`, press Enter).
3. Create the Linux VM. This takes 2–5 minutes:
   ```bash
   multipass launch 24.04 --name veriqos --cpus 4 --memory 4G --disk 20G
   ```
4. Copy the project into the VM. Put `veriqos-lab.zip` in your **Downloads** folder first, then run:
   ```bash
   multipass transfer ~/Downloads/veriqos-lab.zip veriqos:/home/ubuntu/
   ```
5. Enter the VM:
   ```bash
   multipass shell veriqos
   ```
   Your prompt now looks like `ubuntu@veriqos:~$`. You are inside Linux.
6. Unzip the project:
   ```bash
   sudo apt-get install -y unzip
   unzip veriqos-lab.zip
   cd veriqos-lab
   ```

**Every later step happens inside the VM, in the `veriqos-lab` folder.**
If you close the Terminal, get back in with:
```bash
multipass shell veriqos
cd veriqos-lab
```

---

## 3. One-time setup (5 minutes)

```bash
sudo ./setup.sh
```

You must see **`ALL CHECKS PASSED`** at the end.

If it says CAKE or netem is missing, run:
```bash
sudo apt-get install -y linux-generic
sudo reboot
```
Wait 1 minute, then run `multipass shell veriqos`, `cd veriqos-lab`, and `sudo ./setup.sh` again.

---

## 4. See the problem with your own eyes (10 minutes, very worth it)

This step is for understanding only. You will open two Terminal windows.

**Terminal 1** (the one you already have open):
```bash
sudo ./lab.sh up            # build the pretend home network
sudo ./lab.sh mode fifo     # a normal router, no queue control
sudo ip netns exec vq-srv iperf3 -s -D                   # start the download server
sudo ip netns exec vq-home ping 198.51.100.10            # the "call": watch the time= numbers
```
Leave the ping running. Note the `time=` value; it should be around 20 ms.

**Terminal 2:** open a new Terminal window on your Mac, then run:
```bash
multipass shell veriqos
sudo ip netns exec vq-home iperf3 -c 198.51.100.10 -B 10.0.1.20 -R -P 8 -t 20
```
This starts a big download with 8 parallel streams. Now look at Terminal 1: the ping time
should jump a lot. That jump **is the lag your call would feel**.

**Now turn on smart queueing.** Press Ctrl+C in Terminal 1 to stop the ping, then run:
```bash
sudo ./lab.sh mode cake_static
sudo ip netns exec vq-home ping 198.51.100.10
```
In Terminal 2, run the same download command again. The ping should stay close to normal now.

**Clean up** when you're done:
```bash
sudo ./lab.sh down
```

> What you just saw: the problem is the **queue**, not the speed. CAKE fixes it **only if it
> knows the real line speed**. When the line slows down, a fixed CAKE setting breaks.
> That gap is exactly what VeriQoS fixes, and what the next tests prove.

---

## 5. Run the real tests (one command each; just wait)

Each command rebuilds the lab from scratch, runs the story, collects data, and makes the report.

**A. Quick check first (about 6 minutes):**
```bash
sudo python3 run_experiment.py drop --quick
```
At the end it prints a table. If it finishes with no errors, run the full version.

**B. The full main test (about 25 minutes, 4 repeats of each setting):**
```bash
sudo python3 run_experiment.py drop
```
The story it runs (80 seconds, repeated for each setting):

| Second | What happens |
|---|---|
| 0 | Call starts (small packet every 20 ms) |
| 10 | Big download starts (8 streams) |
| 30 | Internet drops from 100 to 20 Mbit/s |
| 60 | Internet back to 100 Mbit/s |
| 80 | End |

**C. Self-checker demo (about 2 minutes):**
```bash
sudo python3 run_experiment.py rollback --repeats 3
```
At second 25, someone pushes a bad setting (speed limit 120 Mbit/s on a 100 Mbit/s line).
VeriQoS should notice the call got worse and undo it on its own.

**D. "Prioritise my call" test (about 5 minutes):**
```bash
sudo python3 run_experiment.py intent --repeats 2
```
This runs a 2.5 Mbit/s video call plus a big download on a 20 Mbit/s line, with and
without the intent button. The download must keep going in both cases.

---

## 6. Get the results onto your Mac

Inside the VM:
```bash
zip -r results.zip results
exit
```

Back on your Mac:
```bash
multipass transfer veriqos:/home/ubuntu/veriqos-lab/results.zip ~/Downloads/
```

Open `results.zip` in Finder. Each test has its own folder containing:

| File | What it is |
|---|---|
| `timeline.png` / `rollback.png` / `intent.png` | The graph for the slide |
| `summary.md` | The table of numbers (open it with any text editor) |
| `versions.txt` | Exact software versions, for reproducibility |
| `<setting>/run1/...` | Raw data: every packet's timing. Judges can re-check it. |

---

## 7. How to read the main graph

- **Top panel = call delay.** Lower is better.
- **Bottom panel = download speed.** Higher is better. The black dashed line is the real line speed.

What each setting should look like:

| Setting | Top panel (call delay) | Bottom panel (download speed) |
|---|---|---|
| Normal router (grey) | Jumps up as soon as the download starts | Uses the full speed |
| CAKE fixed high (orange) | Fine until second 30, then jumps up | Uses the full speed |
| CAKE fixed low (green, dashed) | Always fine | Stuck near 18 Mbit/s even when the line is 100 Mbit/s (wasted speed) |
| **VeriQoS (blue)** | A short bump at second 30, then back to normal | Uses the full speed again after second 60 |

> **Rule: only use what you measured.** If VeriQoS does *not* beat the others on your
> machine, do not change the numbers. Tell us the result; we will tune the settings at the
> top of `veriqos/controller.py` and re-run. An honest result plus a clear fix plan is still
> strong for judges.

---

## 8. What goes on the slide (Round 1)

- The **main graph** (`timeline.png`), labelled "Measured in an emulated lab".
- **4 numbers** from `summary.md`:
  - call extra delay after the drop
  - time to get back to normal
  - download speed after the speed returns
  - controller CPU
- The **receipt line** from the rollback test. For example, it looks like:
  `... change 'fixed speed down 120 Mbit/s' -> extra delay A -> B ms -> ROLLED BACK after X s`
- One line on how to reproduce it: `sudo python3 run_experiment.py drop` (fully scripted, open tools).
- Footer: "ISP line emulated with Linux netem; wired only; single household".

---

## 9. Live demo commands (for screenshots or a video)

Run each of these inside the VM. Use two windows if you want to keep the controller visible.

```bash
sudo ./lab.sh up
sudo ./lab.sh mode veriqos
sudo ip netns exec vq-srv python3 veriqos/probe.py echo &
sudo ip netns exec vq-rtr python3 veriqos/controller.py --logdir results/manual &
sudo ./vq status                # what VeriQoS sees and its current speed limits
sudo ./vq intent 10.0.1.10 30   # "prioritise my call for 30 minutes"
sudo ./vq bad-change            # push a bad setting...
sleep 8; sudo ./vq log          # ...and see the receipt: it was undone automatically
sudo ./lab.sh down              # clean up (also stops the controller)
```

---

## 10. If something goes wrong

| Problem | Fix |
|---|---|
| `Please run with sudo` | Put `sudo` in front of the command. |
| `File exists` / `already exists` | Run `sudo ./lab.sh down`, then try again. |
| setup says CAKE or netem is missing | See step 3 (install `linux-generic`, then reboot). |
| A test stops halfway | Run `sudo ./lab.sh down`, then rerun the same command. |
| The Mac fan is loud / results look noisy | Close other apps; use the full run (4 repeats), not `--quick`. |
| `multipass` command not found | Reopen Terminal after installing Multipass. |

---

## 11. What is in the folder

| File | Job |
|---|---|
| `setup.sh` | Installs tools and checks the computer can run the lab |
| `lab.sh` | Builds and resets the pretend network; sets the fake internet speed; sets the router mode |
| `veriqos/controller.py` | **VeriQoS itself**: speed checker, traffic control, intent, self-checker |
| `veriqos/probe.py` | Measurement tools: call-like probe, video-call-like stream, download counter |
| `run_experiment.py` | Runs a whole test story automatically, several times |
| `make_report.py` | Turns raw data into the graph and table |
| `vq` | Small remote control for VeriQoS (status, intent, demo) |

---

## 12. Who does what (3 people, about 1 week)

| Day | Task | Owner |
|---|---|---|
| 1 | Steps 2–4 on one Mac (or every laptop, to learn) | Everyone |
| 2 | Step 5A + 5B; check the graph makes sense | CS member |
| 3 | Step 5C + 5D; collect the receipts | EE member |
| 4 | Read the code of `controller.py` until each of you can explain the 4 jobs | Everyone |
| 5–6 | Build the slide from real numbers | Abhi |
| 7 | Rerun everything from a fresh VM to prove it is reproducible | CS member |

---

## 13. Honest limits (put the short version on the slide)

- The ISP line is **emulated** (netem): fixed delay, fixed buffer. Real fibre, cable and 4G/5G behave differently.
- The test is **wired only**. Wi-Fi effects are not included.
- Everything runs on **one VM**, so CPU numbers come from a laptop, not a real router.
- The "call" is a **call-like test stream**, not a real Zoom or Teams call.
- The speed checker bounces packets off our own test server. A real router would use public servers on the internet.
- This is a Round 1 prototype. Traffic-type detection (calls vs downloads, using packet timing only) is the next step.
