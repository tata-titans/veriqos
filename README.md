# VeriQoS

VeriQoS is Team Titans’ adaptive home-network QoS prototype. On a Linux gateway, it adjusts CAKE shaping and can grant temporary priority to selected traffic. The controller checks eligible changes against observed delay and loss and records decisions on the dashboard. The dashboard shows throughput, latency, queues, observed fairness, traffic estimates, and SQLite history. See [current validation and next steps](NEXT.md) and the [CTRL-01 live test runbook](docs/CTRL01_LIVE_TEST.md). Whether "Prioritise my call" helps on real networks is tested with [INTENT_AB_TEST.md](docs/INTENT_AB_TEST.md). The dashboard's devices, queue, priority and diagnostics views are mapped to their sources in [DASHBOARD_METRICS.md](docs/DASHBOARD_METRICS.md) and tested with [DASHBOARD_TESTING.md](docs/DASHBOARD_TESTING.md).

The private team repository is [tata-titans/veriqos](https://github.com/tata-titans/veriqos), owned by the `tata-titans` organization. It is the single source of truth: the Ubuntu gateway updates with `git pull`.

## Components

| Path | Purpose |
| --- | --- |
| `veriqos/controller.py`, `marker.py`, `watchdog.py` | Apply CAKE limits and priority, verify changes, and provide fail-safe limits. These components change gateway shaping. |
| `veriqos/linemon.py` | Standalone line monitor. It measures traffic and can send pings and optional speed tests. It does not change CAKE or priority. |
| `veriqos/flowwatch.py`, `classifier.py` | Observe header metadata and estimate traffic categories from sizes, timing, and direction. |
| `veriqos/ml_classifier.py`, `veriqos/models/`, `ml/` | Experimental ML classifier (random forest trained on VNAT) that can be switched on live beside the rules, and its training scripts. See `docs/ML_CLASSIFIER.md`. |
| `veriqos/dashboard.html`, `queueview.py`, `history.py` | Dashboard, queue inspection, and local SQLite history. The dashboard also exposes controller actions. |
| `veriqos/dashboard-v2.js`, `inventory.py`, `qtelemetry.py`, `priority.py`, `clientprobe.py`, `runctx.py` | Devices, per-device detail and queue view, Queue & Prioritization panel, priority ledger, diagnostics, run context and export. |
| `tools/dashboard_lab_check.sh`, `dashboard_record.py`, `dashboard_check_report.py`, `dashboard_replay.py`, `vq_client_probe.py` | Dashboard lab check, recorder, PASS/FAIL report, replay for browser checks, and the opt-in client probe. |
| `router/`, `configs/`, `tools/make_laptop_config.py` | Gateway lifecycle, example configurations, and local configuration generation. |
| `lab.sh`, `run_experiment.py`, `make_report.py`, `tests/` | Lab experiments, reports, and regression tests. |

## Offline development

Install Git, Python 3, and Make. The offline suite runs without sudo or traffic shaping. Its report test uses Matplotlib. Install the development requirements in a virtual environment if it is missing.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
make test
python3 -m compileall -q veriqos tools tests line
sh -n router/veriqos-router.sh
```

On Ubuntu, install the gateway prerequisites with `sudo ./setup.sh` during a maintenance window. It installs Linux tools including iproute2/CAKE, nftables, conntrack, iperf3 and Python dependencies, loads modules, and runs a privileged self-test. Lab experiments and the real-router A/B harness are separate from CI.

## Ubuntu gateway

Use a separate deployment checkout and keep the active WAN and LAN configured in NetworkManager. During an agreed maintenance window, generate a host-specific configuration with `python3 tools/make_laptop_config.py --wan WAN_IFACE --lan LAN_IFACE --down DOWN_MBPS --up UP_MBPS`, replacing the interface names and measured rates. The script writes the ignored `configs/laptop-router.json`. [Laptop router guide](docs/LAPTOP_ROUTER.md)

```sh
sudo ./router/veriqos-router.sh preflight configs/laptop-router.json
sudo ./router/veriqos-router.sh start configs/laptop-router.json
sudo ./router/veriqos-router.sh status configs/laptop-router.json
```

Use the URL printed at startup. Check `api_bind` and `api_port` in the local config and confirm that address appears in `ip -br addr`. The usual NetworkManager hotspot address is `http://10.42.0.1:8080/`. The laptop and hotspot clients need a route to that address. The dashboard and its controls have no built-in authentication. Keep them on the trusted LAN. The standalone monitor defaults to `http://127.0.0.1:8081/` when launched with `python3 veriqos/linemon.py`.

Stop the gateway controller and remove its shaping with `sudo ./router/veriqos-router.sh reset configs/laptop-router.json` during an agreed window. The separate monitor stops with Ctrl+C in its terminal. The GitHub repository shares source. Live dashboard access depends on the gateway’s network and binding.

Traffic labels are heuristic. UDP downloads can resemble calls. Router-to-device pings measure LAN RTT, and CAKE reports class-level queue statistics. The real mobile-link smoke run reached the minimum download limit after a traffic burst. See [limitations](LIMITATIONS.md), [validation](NEXT.md), and [licenses](LICENSES.md).

## Team development

See [team workflow](docs/TEAM_WORKFLOW.md) for invitations, fresh clones, feature branches, pull requests, and Live Share.
