# Run VeriQoS on your Mac's Ubuntu VM (copy-paste steps)

Time: about 15 minutes the first time, plus test run time.
Every command below is meant to be copied exactly. `#` lines are comments.

## 1. On your Mac: make sure the VM exists

Open **Terminal** on the Mac.

```bash
multipass list
```

- If you see a VM called `veriqos` with state `Running`, go to step 2.
- If it says `Stopped`: `multipass start veriqos`
- If there is no `veriqos` VM, create one (2-5 minutes):
  ```bash
  multipass launch 24.04 --name veriqos --cpus 4 --memory 4G --disk 20G
  ```

## 2. On your Mac: copy the code into the VM

The code is in `~/Documents/hacks/tata elxis s4/veriqos.zip` (the quotes matter because the folder name has spaces).

```bash
multipass transfer "$HOME/Documents/hacks/tata elxis s4/veriqos.zip" veriqos:/home/ubuntu/
multipass shell veriqos
```

Your prompt now looks like `ubuntu@veriqos:~$`. **Everything from here on runs inside the VM.**

## 3. In the VM: unpack and set up (once)

```bash
sudo apt-get update && sudo apt-get install -y unzip make git
rm -rf ~/veriqos && unzip -q ~/veriqos.zip -d ~ && cd ~/veriqos
sudo ./setup.sh
```

You must see `ALL CHECKS PASSED`. If it says CAKE or netem is missing:

```bash
sudo apt-get install -y linux-generic && sudo reboot
# wait 1 minute, then on the Mac:  multipass shell veriqos   and then:  cd ~/veriqos && sudo ./setup.sh
```

`setup.sh` also downloads cake-autorate (the open-source rival, used only by the `h2h` test).
If that one step fails, everything else still works.

## 4. Check the code (2 seconds, no sudo)

```bash
make test
```

Expected: `Ran 15 tests ... OK`.

## 5. First demo (about 5 minutes)

```bash
make demo
```

This runs the speed-drop story once for a normal router and for VeriQoS, then the self-check
(a bad setting gets undone). At the end it prints tables. Results go to `results/`.

## 6. Check every test once (about 35 minutes)

```bash
make quick
```

One run of: busy evening, rollback, auto-detect, late call, crash + watchdog, IPv6, real-router
mode, cake-autorate head-to-head. One run is only a smoke test - **do not put 1-run numbers on slides.**

## 7. The real evidence for the deck (about 4.5 hours, run it overnight)

Keep the Mac plugged in and stop it from sleeping, then:

```bash
caffeinate -i multipass exec veriqos -- bash -c "cd ~/veriqos && make evidence" 2>&1 | tee ~/veriqos-evidence.log
```

(Run that line in the **Mac** Terminal, not inside the VM: `caffeinate` keeps the Mac awake.)

Each test writes its own folder `results/<test>_<date>/` with a graph (`.png`), `summary.md`
(the table), `summary.csv` (median, quartiles, min, max), `versions.txt` and all raw data.

## 8. Copy results back to the Mac

In the VM:

```bash
cd ~/veriqos && zip -qr ~/results.zip results && exit
```

On the Mac:

```bash
multipass transfer veriqos:/home/ubuntu/results.zip ~/Downloads/
```

## 9. Live demo by hand (for the video)

Two VM windows (open a second Mac Terminal, run `multipass shell veriqos`, `cd ~/veriqos`).

Window 1 - build the lab and start everything:

```bash
sudo ./lab.sh up && sudo ./lab.sh mode veriqos
sudo ip netns exec vq-srv python3 veriqos/probe.py echo &
sudo ip netns exec vq-srv iperf3 -s -D
sudo ip netns exec vq-rtr python3 veriqos/controller.py --config configs/lab.json --logdir results/manual --state-dir results/manual &
sudo ip netns exec vq-rtr python3 veriqos/watchdog.py --config configs/lab.json --state-dir results/manual --logdir results/manual &
sudo ip netns exec vq-home ping 198.51.100.10        # the "call": watch time=
```

Window 2 - make trouble and watch VeriQoS react:

```bash
sudo ip netns exec vq-home iperf3 -c 198.51.100.10 -B 10.0.1.20 -R -P 8 -t 120 > /dev/null &   # big download
sudo ./lab.sh wan 20 20      # the internet slows down: ping jumps, then VeriQoS brings it back
sudo ./vq status             # what VeriQoS sees and its speed limits
sudo ./vq flows              # every flow, its label (call / game / bulk), confidence and why
sudo ./vq correct 10.0.1.20 bulk   # a user correction (saved, always wins)
sudo ./vq bad-change; sleep 8; sudo ./vq log   # push a bad setting -> receipt shows it was undone
sudo pkill -9 -f veriqos/controller.py; sleep 3; cat results/manual/watchdog.jsonl   # pull the plug -> safe mode
sudo ./lab.sh down           # clean up everything
```

## If something goes wrong

| Problem | Fix |
|---|---|
| `File exists` / a test stopped halfway | `make reset`, then run the same command again |
| `cake-autorate not found` | `./tools/get_cake_autorate.sh` (needs internet), then `sudo apt-get install -y fping` |
| setup says CAKE / netem missing | step 3, the `linux-generic` + reboot line |
| results look noisy | close other Mac apps; use the full runs (`make evidence`), not `--quick` |
