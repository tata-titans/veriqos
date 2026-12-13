# Datasets used (checked 27 Nov 2026)

Rule: use only datasets from an official source, free to download with no
registration. Everything below was read off the official pages on that date.
**Re-check each page yourself before use. Licence terms can change.**

**Status 13 Dec 2026:** the shipped model (`veriqos/models/own_gw2.json.gz`) is trained only on row 0, our own
recordings. Rows 1-4 were used in early experiments; no data from them and no model trained on them is in this
repository. The "Role" column below describes that early plan.

| # | Dataset | Official page | Licence / terms as stated | Role |
|---|---------|---------------|---------------------------|------|
| 1 | ISCX VPN-nonVPN 2016 (UNB CIC) | https://unb.ca/cic/datasets/vpn.html | No formal licence. "Publicly available for researchers" and you must cite the paper. | Main training set (non-VPN PCAPs) |
| 2 | VNAT (MIT Lincoln Laboratory) | https://www.ll.mit.edu/r-d/datasets/vpnnonvpn-network-application-traffic-dataset-vnat | No licence stated on the page. Download is free with no registration. | Second, independent set; cross-dataset test |
| 3 | CESNET-QUIC22 (optional) | https://zenodo.org/records/10728760 | **CC BY 4.0** (attribution required) | Optional QUIC streaming test |
| 0 | Own gateway recordings (`docs/OWN_DATASET.md`) | recorded by the team on the VeriQoS gateway | **Ours.** Team devices only, with consent; header fields only, remote addresses hashed; raw files never in Git | Training + the lockbox test |
| 4 | Purdue VCA (PAM 2026) | https://www.cs.purdue.edu/homes/fahmy/datasets/VCAPurdue/ | **No licence or terms of use stated** on the page or its parent folder (checked 27 Nov 2026). Free download, no registration. Used for research and testing only, with the paper cited; questions go to the contact author named on the page. | Video calls (Zoom, Meet, Teams, Webex) for the `call` class |

Dropped:
- **MIRAGE-COVID-CCMA-2022**: non-commercial, no-derivatives licence.

## Downloads
- ISCX: http://cicresearch.ca/CICDataset/ISCX-VPN-NonVPN-2016/ (28 GB total; we take only the non-VPN PCAPs)
- VNAT (from the page's "Download Instructions"):
  - `VNAT_release_1.zip`, 36 GB, raw PCAPs: https://archive.ll.mit.edu/datasets/vnat/VNAT_release_1.zip
  - `VNAT_Dataframe_release_1.h5`, 1.05 GB, packet timestamps/sizes/directions per connection: https://archive.ll.mit.edu/datasets/vnat/VNAT_Dataframe_release_1.h5
  - Labels come from the file names: `nonvpn_<keyword>_capture<#>.pcap`
- Purdue VCA: `pam2026.zip`, 2,586,764,061 bytes (22 GB unzipped), from the page's download link
  http://www.cs.purdue.edu/homes/fahmy/datasets/VCAPurdue/pam2026.zip. sha256 of our copy:
  `f2e7f56a5fbc55c2013fceae6849099acac0f4b41a3dc49c756412a0508842d6`. No PCAPs: each call is a folder of
  tcpdump-derived CSVs (time, 5-tuple, frame size, RTP header fields) plus buffer logs and `qoe.csv`.
- CESNET-QUIC22: `cesnet-quic22.zip`, 21 GB (89 GB unzipped, 4 weeks inside). The page recommends loading it with the `cesnet-datazoo` library.

## Citations
1. G. Draper-Gil, A. H. Lashkari, M. Mamun, A. A. Ghorbani, "Characterization of Encrypted and VPN Traffic Using Time-Related Features", ICISSP 2016, pp. 407-414.
2. VNAT: the page gives no citation format and links to its paper: https://ieeexplore.ieee.org/abstract/document/10044382. Copy the exact citation from there.
3. J. Luxemburk et al., "CESNET-QUIC22: A large one-month QUIC network traffic dataset from backbone lines", Data in Brief, 2023, 108888, doi:10.1016/j.dib.2023.108888.
4. N. Cherian, A. Prasad, S. Fahmy, "A Microscopic View of Congestion Control Behavior in Video Conferencing Applications", Proc. Passive and Active Measurement Conference (PAM), March 2026. (Citation as given on the dataset page.)
