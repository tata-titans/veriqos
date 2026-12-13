# Licences and data

## This repository

VeriQoS was written by Team Titans for the Tata Elxsi TELIPORT Season 4 competition. No third-party source code is
copied into it. No open-source licence has been chosen yet, so all rights are reserved by the authors; the code is
shared for evaluation in the competition. (The competition terms say submitted ideas may become Tata Elxsi's property;
a licence will be chosen with the organisers.)

## Programs VeriQoS uses (separate programs, not bundled)

| Program | Used for | Licence |
|---|---|---|
| Linux kernel: CAKE, IFB, netem, fq_codel, u32, skbedit, nftables, conntrack, namespaces | shaping, marking, lab | GPL-2.0 |
| iproute2 (`ip`, `tc`) | configuring the kernel | GPL-2.0 |
| nftables (`nft`), conntrack-tools | priority marking, NAT mapping | GPL-2.0 |
| iperf3 | download/upload traffic in tests | BSD-3-Clause |
| Python 3 and its standard library | controller, detector, dashboard, tests | PSF |
| matplotlib | report graphs (tests and lab only, not on the gateway) | matplotlib licence (PSF-based, BSD-compatible) |
| numpy, pandas, scikit-learn | training scripts in `ml/` only (not on the gateway) | BSD-3-Clause |
| cake-autorate (optional, `tools/get_cake_autorate.sh`) | head-to-head comparison only; downloaded into git-ignored `third_party/` at a pinned commit | GPL-2.0 |
| fping (optional) | needed by cake-autorate | BSD-style |

Running GPL programs as separate tools does not put VeriQoS under the GPL. No cake-autorate code is copied here.

## Data and models

| Item | In this repository? | Source and licence |
|---|---|---|
| `veriqos/models/own_gw2.json.gz` (ML model, default ML file) | Yes | Trained only on our own recordings (team devices, team members who agreed). Ours |
| `veriqos/models/own_gw.json.gz` (earlier model) | Yes | Same, earlier subset |
| Our raw recordings (`~/veriqos-data`) | **No** | Header fields only, remote addresses hashed; kept on team laptops (see [docs/DATASET_AND_MODEL.md](docs/DATASET_AND_MODEL.md)) |
| Test fixtures in `tests/data/` | Yes | Synthetic or made-up values (MAC and IP addresses are examples) |
| VNAT (MIT Lincoln Laboratory), Purdue VCA, ISCX VPN 2016, UC Davis QUIC, MIRAGE | **No** | Non-commercial or no licence stated. Used only for early experiments; models trained on them were removed. The scripts in `ml/` that read them (`prepare_vnat.py`, `prepare_purdue.py`, `eval_purdue.py`) contain no data; anyone using them must download the datasets under the datasets' own terms |
| CESNET QUIC22 / TLS22, VLC Data | **No** | CC BY 4.0; audited as usable, not used in the shipped model |

Dataset audit (27 Nov 2026): [ml/DATASETS.md](ml/DATASETS.md).
