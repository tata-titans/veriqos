# Datasets used (checked 27 Nov 2026)

Rule: use only datasets from an official source, free to download with no
registration. Everything below was read off the official pages on that date.
**Re-check each page yourself before use. Licence terms can change.**

| # | Dataset | Official page | Licence / terms as stated | Role |
|---|---------|---------------|---------------------------|------|
| 1 | ISCX VPN-nonVPN 2016 (UNB CIC) | https://unb.ca/cic/datasets/vpn.html | No formal licence. "Publicly available for researchers" and you must cite the paper. | Main training set (non-VPN PCAPs) |
| 2 | VNAT (MIT Lincoln Laboratory) | https://www.ll.mit.edu/r-d/datasets/vpnnonvpn-network-application-traffic-dataset-vnat | No licence stated on the page. Download is free with no registration. | Second, independent set; cross-dataset test |
| 3 | CESNET-QUIC22 (optional) | https://zenodo.org/records/10728760 | **CC BY 4.0** (attribution required) | Optional QUIC streaming test |

Dropped:
- **Purdue VCA**: source could not be verified.
- **MIRAGE-COVID-CCMA-2022**: non-commercial, no-derivatives licence.

## Downloads
- ISCX: http://cicresearch.ca/CICDataset/ISCX-VPN-NonVPN-2016/ (28 GB total; we take only the non-VPN PCAPs)
- VNAT (from the page's "Download Instructions"):
  - `VNAT_release_1.zip`, 36 GB, raw PCAPs: https://archive.ll.mit.edu/datasets/vnat/VNAT_release_1.zip
  - `VNAT_Dataframe_release_1.h5`, 1.05 GB, packet timestamps/sizes/directions per connection: https://archive.ll.mit.edu/datasets/vnat/VNAT_Dataframe_release_1.h5
  - Labels come from the file names: `nonvpn_<keyword>_capture<#>.pcap`
- CESNET-QUIC22: `cesnet-quic22.zip`, 21 GB (89 GB unzipped, 4 weeks inside). The page recommends loading it with the `cesnet-datazoo` library.

## Citations
1. G. Draper-Gil, A. H. Lashkari, M. Mamun, A. A. Ghorbani, "Characterization of Encrypted and VPN Traffic Using Time-Related Features", ICISSP 2016, pp. 407-414.
2. VNAT: the page gives no citation format and links to its paper: https://ieeexplore.ieee.org/abstract/document/10044382. Copy the exact citation from there.
3. J. Luxemburk et al., "CESNET-QUIC22: A large one-month QUIC network traffic dataset from backbone lines", Data in Brief, 2023, 108888, doi:10.1016/j.dib.2023.108888.
