# ml/: training the experimental traffic classifier

These scripts run on a training laptop, not on the gateway. They need `requirements-ml.txt` (numpy, pandas, scikit-learn, LightGBM, XGBoost and others). The gateway only loads the exported JSON model (see `docs/ML_CLASSIFIER.md`).

```sh
python3 -m venv .venv-ml && . .venv-ml/bin/activate
pip install -r ml/requirements-ml.txt
python ml/check_env.py                     # libraries + a tiny self-test
```

| File | What it does |
|---|---|
| `DATASETS.md` | Datasets allowed (official source, free, no registration), licences, citations |
| `features.py` | Header-only features per flow window (first N packets, first T seconds); the gateway's `veriqos/ml_classifier.py` holds a pure-Python copy of `window_features()` |
| `prepare_vnat.py` | VNAT `.h5` → labelled feature rows (Parquet), with label cleaning |
| `prepare_purdue.py` | Purdue VCA `pam2026.zip` (or the unzipped folder) → labelled feature rows; prints a kept/dropped accounting table per app |
| `gateway_windows.py` | Replays labelled flows through the gateway's own 2 s rules and the ML switch's 1 s halves, so both are scored on the same steps |
| `eval_purdue.py` | VNAT + Purdue evaluation: repeated grouped CV, leave one app out, false alarms, shortcut check, calibration, rules vs ML |
| `replay_gateway.py` | The ship check (`docs/ML_SHIP_RULE.md`): replays every flow through the gateway's own `FlowWatch` with fold-trained forests |
| `score_live.py` | Scores a live session from the controller's `flows.jsonl` with the same rule (`docs/ML_LIVE_TEST.md`) |
| `train.py` | Compares port and rule baselines, decision trees, random forests, LightGBM, XGBoost and k-NN on session-grouped splits; reports macro-F1, calibration, coverage, speed, size and a cross-dataset test |
| `compare_cv.py` | Repeated grouped cross-validation across windows and feature sets |
| `export_model.py` | Trains the shipped forest and writes `veriqos/models/rf_t1.json.gz` + `tests/data/ml_parity.json` |
| `tests/` | pytest tests for the feature code and leak guards (`python -m pytest -q ml/tests`) |

## Reproduce the shipped model

```sh
python ml/prepare_vnat.py --h5 VNAT_Dataframe_release_1.h5 --out features/vnat.parquet
python ml/train.py --data features/vnat.parquet --query "vpn == 0" \
    --test-data features/vnat.parquet --test-query "vpn == 1" --main-window t1 --out results/vnat_t1
python ml/export_model.py --data features/vnat.parquet --h5 VNAT_Dataframe_release_1.h5 \
    --out veriqos/models/rf_t1.json.gz --parity tests/data/ml_parity.json
make test                                  # includes the parity test
```

## Reproduce the shipped model (VNAT + Purdue, since 28 Nov 2026)

```sh
python ml/export_model.py --data features/vnat.parquet features/purdue.parquet --equal-weight \
    --h5 VNAT_Dataframe_release_1.h5 --purdue-zip ~/Downloads/pam2026.zip \
    --out veriqos/models/rf_t1.json.gz --parity tests/data/ml_parity.json   # plus --trained-on/--validation/--warning text
python ml/replay_gateway.py --vnat features/vnat.parquet --purdue features/purdue.parquet \
    --h5 VNAT_Dataframe_release_1.h5 --zip ~/Downloads/pam2026.zip --out results/ship_check   # ~12 min, 8 cores
make test
```

## Purdue VCA video calls

```sh
python ml/prepare_vnat.py --h5 VNAT_Dataframe_release_1.h5 --out features/vnat.parquet --gateway-out features/vnat_gw
python ml/prepare_purdue.py --src ~/Downloads/pam2026.zip --out features/purdue.parquet --gateway-out features/purdue_gw
python ml/eval_purdue.py --vnat features/vnat.parquet --purdue features/purdue.parquet \
    --vnat-gw features/vnat_gw --purdue-gw features/purdue_gw --out results/purdue_eval
```

`prepare_purdue.py` reads the zip in place (nothing is extracted or executed) and takes about 1.5 minutes on
8 cores with `--gateway-out`; `eval_purdue.py` about 3 minutes. What it keeps and why is in the script's docstring
and in `docs/ML_CLASSIFIER.md`.

Keep data, feature files and results out of Git. They are large, and the dataset licences apply to them.

## Next step: our own dataset

The model's weakest class is the one VeriQoS needs most: **video calls**. VNAT has no video calls. To fix that:
1. On the gateway, record header-only sessions of real **Zoom, Meet and Teams calls**, YouTube or Netflix, games, and downloads, one activity per session. `veriqos/classifier.py capture` writes the same header fields the detector sees. Note what each session was. With the ML switch on, `flows.jsonl` also gives both classifiers' answers for each flow.
2. Convert the captures to rows with `features.segment_rows()`, labelling each row with the session's activity, and add them to the VNAT rows.
3. Rerun `train.py`. Session-grouped splits keep a call's windows out of its own test fold. Then rerun `export_model.py`, and compare against the rules live and with `make classify`.
