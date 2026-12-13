# Ship rule for the Purdue-trained forest (fixed 28 Nov 2026, before the check was run)

> **History note (13 Dec 2026).** The VNAT/Purdue-trained model this page talks about (`rf_t1.json.gz`) was removed
> from the repository because those datasets' licences do not allow shipping a model trained on them. The ML
> option now uses `veriqos/models/own_gw2.json.gz`, trained only on our own recordings: see
> [DATASET_AND_MODEL.md](DATASET_AND_MODEL.md). This page is kept as the record of the earlier experiment.

This rule was written and published (in the pull request description) **before** any of the numbers below were computed. It will not be changed after seeing results.

## What is compared
- **Candidate:** random forest, the shipped recipe (100 trees, `max_depth` 12, `min_samples_leaf` 2, `balanced_subsample`, seed 42), trained on t1 windows of VNAT + Purdue with **equal total weight per dataset**.
- **Current:** the same recipe trained on VNAT only (the shipped model's setting).
- **Fairness:** in every test, neither model has seen the test sessions. Five session folds on VNAT + Purdue (`StratifiedGroupKFold`, shuffle, `random_state=0`, as in `ml/eval_purdue.py` repeat 0). For VNAT flows in fold *k*, both models are trained without fold *k*. The shipped file `rf_t1.json.gz` has seen every VNAT flow, so it is only reported as a reference.
- **Rules** (`rules_classify`) are also replayed as a reference; they are not part of the pass/fail rule.

## How a flow is judged (the gateway's own logic)
- Each kept flow is replayed alone through a fresh `veriqos/flowwatch.py` `FlowWatch`, switched to `"ml"` with the model under test. The model is exported to the gateway's JSON format and loaded with `ml_classifier.Forest`.
- Steps are 2 s, starting at the flow's first packet: `classifier.flow_windows_rows` then `FlowWatch.update` (the ML gets the 1-second halves; when the ML has no answer, the rules answer, as live). Empty steps are skipped, but a gap of more than 10 s forgets the flow, as live. No user corrections.
- **Protected** means the flow is in `FlowWatch.protect_candidates()` after a step. That needs `interactive` or `video_call` at confidence ≥ 0.60 in 2 steps in a row, after which the verdict is sticky.
- **Protected for most of the call** means protected in ≥ 50% of the flow's non-empty steps.
- **Packets:** VNAT from `VNAT_Dataframe_release_1.h5` (direction: the flow's first packet = up), using the same flows `prepare_vnat.py` keeps. Purdue: the same flows and packets `prepare_purdue.py` keeps.

## Ship only if ALL hold
- **A.** VNAT streaming + bulk flows that are ever protected: candidate count **≤** current count (share also reported).
- **B.** VNAT call + interactive flows that are ever protected: candidate count **≥** current count − 1.
- **C.** Leave one app out (candidate trained on VNAT + the other three Purdue apps): Purdue call flows protected for most of the call **≥ 95%**, pooled over the four held-out apps (each app also reported).
- **D.** VNAT macro-F1 per t1 window, repeated grouped CV (3 repeats × 5 folds, `ml/eval_purdue.py`): candidate **≥** current − 0.02. (Already measured in the 27 Nov retry: 0.927 vs 0.943. It is re-run here unchanged.)
- **E.** On the final exported model (trained on all data): `make test` parity tests pass with **0** label differences, with Purdue call windows in the parity file; the model file is **< 1 MB**; and the median `ml_classifier` time per 1-second window, features included, is **< 1 ms** on the training Mac.

An extra run with the `no_proto_strict` feature set (no `proto_udp`, no minimum sizes) is reported to show how much the model relies on "UDP = call". It explains the result and does not change the rule.
