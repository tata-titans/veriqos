# ml/: recording data and training the traffic classifier

These scripts run on a training laptop (and `record_session.py` on the gateway). The gateway itself only loads the
exported JSON model with the Python standard library (`veriqos/ml_classifier.py`). The full story, with results:
[docs/DATASET_AND_MODEL.md](../docs/DATASET_AND_MODEL.md).

```sh
python3 -m venv .venv-ml && . .venv-ml/bin/activate
pip install -r ml/requirements-ml.txt
python ml/check_env.py                     # libraries + a tiny self-test
python -m pytest -q ml/tests               # tests for features, splits and leak guards
```

## The shipped model (`veriqos/models/own_gw2.json.gz`): our own recordings

| Step | Command | Script |
|---|---|---|
| 1. Record sessions on the gateway | dashboard `/dataset`, or `sudo python3 ml/record_session.py --plan ml/plans/day1.csv ...` | `record_session.py`, `veriqos/datarec.py` |
| 2. Check labels | `python ml/prepare_own.py --rec ~/veriqos-data/<days> --out features/own.parquet --qa results/own_labels.md` | `prepare_own.py` |
| 3. Build per-second training rows, as the gateway scores them | `python ml/own_steps.py --rec ~/veriqos-data/2026-12-0* --out features/own_steps_v2 --clean-labels --include-lockbox` | `own_steps.py` |
| 4. Session-grouped cross-validation, choose the gate | `python ml/own_cv.py --steps features/own_steps_v2 --out results/own_cv_v2 --seeds 4` | `own_cv.py` |
| 5. Train the final file and score held-out sessions once | `python ml/own_cv.py --steps ... --out ... --final --rec <held-out sessions> --lockbox-list <csv>` | `own_cv.py`, `eval_own.py` |
| Live check | `python ml/score_live.py ...` on the controller's `flows.jsonl` | `score_live.py` |

Raw recordings (`~/veriqos-data/`) and feature files never go in Git.

## All files

| File | What it does |
|---|---|
| `features.py` | Header-only features per flow window; the gateway's `veriqos/ml_classifier.py` holds a pure-Python copy of `window_features()` |
| `record_session.py`, `plans/` | Gateway recorder for a planned day (header-only, remote addresses keyed-hashed) and the four day plans |
| `prepare_own.py` | Our recordings → labelled feature rows, a separate lockbox file, and a label check report |
| `own_steps.py` | Our recordings → rows for every 1 s half of every 2 s gateway step; `--clean-labels` keeps only the flows that carry the activity |
| `own_cv.py` | Session-grouped CV of candidate models and confidence gates; `--final` writes the model file and replays held-out sessions |
| `eval_own.py` | Replays held-out flows through the gateway's own `FlowWatch` for the rules, the current file and a candidate |
| `score_live.py` | Scores a live session from the controller's `flows.jsonl` (`docs/ML_LIVE_TEST.md`) |
| `gateway_windows.py` | Replays labelled flows through the gateway's 2 s rules and the ML switch's 1 s halves |
| `train.py` | Compares baselines, trees, forests, LightGBM, XGBoost and k-NN on session-grouped splits |
| `export_model.py` | `tree_json()`: exports a scikit-learn forest as plain JSON for the gateway (and the old VNAT recipe) |
| `make_parity.py` | Builds the parity test fixture from synthetic traffic (`tests/data/ml_parity.json`, `parity_model.json.gz`) |
| `prepare_vnat.py`, `prepare_purdue.py`, `eval_purdue.py`, `compare_cv.py`, `replay_gateway.py` | Early experiments with public datasets (VNAT, Purdue VCA). No data is included; those datasets' licences allow research use only, so no model trained on them is shipped ([docs/ML_CLASSIFIER.md](../docs/ML_CLASSIFIER.md), [docs/ML_SHIP_RULE.md](../docs/ML_SHIP_RULE.md)) |
| `DATASETS.md` | Public dataset audit: sources, licences, what each may be used for |
| `tests/` | pytest tests (`python -m pytest -q ml/tests`) |

Rebuild the parity fixture after changing the features or the exporter:

```sh
python ml/make_parity.py && make test
```
