# VeriQoS Lab

A reproducible prototype of **VeriQoS** (Tata Elxsi TELIPORT S4, Case Study 3): an adaptive,
self-checking home QoS controller built only on open Linux tools (tc, CAKE, netem).

**Start here: open `GUIDE.md`**. It is a beginner, step-by-step guide.

Quick version (inside an Ubuntu 24.04 machine or VM):

```bash
sudo ./setup.sh                                   # install + check
sudo python3 run_experiment.py household          # MAIN TEST: call + game + 3 TVs + download + speed drop
python3 slide_graph.py results/household_<date>   # slide version of the household graph
sudo python3 run_experiment.py drop               # older test: call + download + speed drop
sudo python3 run_experiment.py rollback --repeats 3   # self-checker undoes a bad change
sudo python3 run_experiment.py intent --repeats 2     # "prioritise my call"
```

Other tests: `guard`, `greedy`, `greedy_up`, `classify`, `idle` (see the top of `run_experiment.py`).
Results (graphs, tables, raw data, versions) are written to `results/`.
What changed on 31 Oct 2026 (household test + controller fixes): `CHANGES_household.md`.

| File | Job |
|---|---|
| `setup.sh` | installs tools, loads CAKE/netem, self-test |
| `lab.sh` | builds the pretend network (home, router, ISP line, server); sets line speed and router mode |
| `veriqos/controller.py` | VeriQoS itself: speed checker, CAKE control, intent, self-checker, guards |
| `veriqos/classifier.py` | header-only traffic classifier (rules + small learned model), tested offline |
| `veriqos/probe.py` | traffic and measurement tools: call, game, video call, TV player, counters |
| `run_experiment.py` | runs a whole test story many times from a clean lab |
| `make_report.py` | turns raw data into graphs and tables |
| `slide_graph.py` | slide version of the household graph |
| `vq` | small remote control for a running VeriQoS |

- The ISP line is EMULATED with Linux netem.
- No packet contents are read; only timing and byte counters are used.
- Licences: this code uses Linux kernel features (GPL-2.0) and iperf3 (BSD-3-Clause) as
  external tools only, plus Python's standard library and matplotlib. No third-party code
  is copied into this folder.
