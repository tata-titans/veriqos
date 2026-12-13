# Run VeriQoS in a Linux VM (Mac or Windows)

The lab and the Evaluator need Linux with root, because each test builds a pretend home network out of network
namespaces. On a Mac or Windows PC, a Linux VM does the job. This page is the copy-paste version; the full guide is
[docs/HOW_TO_USE.md](docs/HOW_TO_USE.md).

Time: about 15 minutes the first time.

## 1. Create the VM (on your computer)

With [Multipass](https://multipass.run) (Mac, Windows, Linux):

```bash
multipass launch 24.04 --name veriqos --cpus 4 --memory 4G --disk 20G
multipass shell veriqos
```

Your prompt is now `ubuntu@veriqos:~$`. Everything below runs **inside the VM**. UTM, VirtualBox, VMware or a
cloud VM with a current Linux work the same way (the commands below use Ubuntu's `apt`; we tested Ubuntu 22.04
and 24.04). WSL2 and containers usually lack the CAKE and netem kernel
modules: use a full VM.

## 2. Get the code and set up (once)

```bash
sudo apt-get update && sudo apt-get install -y git make
git clone https://github.com/tata-titans/veriqos.git && cd veriqos
sudo ./setup.sh
```

You must see `ALL CHECKS PASSED`. If it says CAKE or netem is missing:

```bash
sudo apt-get install -y linux-generic && sudo reboot
# then: multipass shell veriqos ; cd ~/veriqos && sudo ./setup.sh
```

`setup.sh` also tries to download cake-autorate (only for the `h2h` comparison test). If that one step fails,
everything else still works.

## 3. Check the code (no sudo)

```bash
make test          # about 5 minutes, ends with OK
```

## 4. Run the brief's three tests in a browser

```bash
sudo ./evaluate.sh
```

On your computer, open `http://<VM address>:8080/evaluate` (`multipass info veriqos` shows the address). Pick a test,
keep LAB, press Start. See [docs/EVALUATOR.md](docs/EVALUATOR.md).

## 5. Or from the command line

```bash
make demo          # about 5 min: line drop, normal router vs VeriQoS, then a bad setting that rolls itself back
make quick         # about 35 min: one run of every test (a smoke test, not evidence)
make evidence      # about 4.5 h: 10 runs of the main tests
```

On a Mac, keep it awake for the long run by starting it from the Mac's Terminal:

```bash
caffeinate -i multipass exec veriqos -- bash -c "cd ~/veriqos && make evidence" 2>&1 | tee ~/veriqos-evidence.log
```

Each test writes `results/<test>_<date>/` with a graph, `summary.md`, `summary.csv`, `versions.txt` and the raw data.

## 6. Copy results to your computer

```bash
multipass exec veriqos -- bash -c "cd ~/veriqos && tar czf ~/results.tgz results"
multipass transfer veriqos:/home/ubuntu/results.tgz .
```

## If something goes wrong

| Problem | Fix |
|---|---|
| `File exists` or a test stopped halfway | `make reset`, then run it again |
| setup says CAKE / netem missing | the `linux-generic` + reboot line in step 2 |
| `cake-autorate not found` | `./tools/get_cake_autorate.sh` (needs internet), then `sudo apt-get install -y fping` |
| results look noisy | close other apps on the host; use several rounds, not one |
