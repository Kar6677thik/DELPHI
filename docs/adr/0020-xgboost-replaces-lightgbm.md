# ADR-0020: XGBoost replaces LightGBM for the sensing classifiers

- **Status:** Accepted (2026-12-23)
- **Date:** 2026-12-23

## Context

The prior model (docs/13 §4) and the mule scorer (docs/13 §6) were LightGBM boosters.
CVE-2026-92786 (GHSA-fhjh-xqqj-cjf5, high) is an out-of-bounds write in LightGBM ≤ 4.7.0: a
crafted text model corrupts memory when it is used for SHAP prediction. DELPHI does both
things: it loads text models from `model_artifacts` and asks for contributions on every
payment (`top_features`). The exposure is small, because a blob is only loaded after its SHA-256
check and only DELPHI writes that table, but the CI `security` job rightly fails on it, and
nothing merges while it is red (#567).

No fixed LightGBM exists: 4.7.0 is the latest release, and the upstream fix
(lightgbm-org/LightGBM#7366) is an open pull request with no date. The owner decided against
waiving the advisory.

## Decision

1. Both classifiers use **XGBoost** (`delphi.sensing.boosting`): histogram trees grown leaf by
   leaf, so `num_leaves`, the learning rate, the number of rounds, early stopping and the seed
   keep their meaning. Everything around the trees is unchanged: features, labels, splits, class
   weights, prior shift, temperature, isotonic calibration, metrics and gates.
2. The dependency is `xgboost-cpu`, the CPU-only build (the server has no GPU). It has no macOS
   wheel, so a Mac gets `xgboost`: the same code and version.
3. Two settings are new, in `sensing/config.yaml`: `min_child_weight` and `reg_lambda`. LightGBM's
   default of at least 20 rows per leaf has no equivalent in XGBoost, which bounds a leaf by its
   summed hessian instead. They were chosen on the validation split only (below).
4. Boosters are stored in XGBoost's binary JSON: PRIOR blob format 3 and MULE format 2. Older
   formats raise `ObsoleteArtifactError`. The worker queues one `TRAIN_SENSING` for them when it
   starts, and until it finishes the bank behaves as before its first training (docs/13 §7).

## Alternatives considered

- **Wait for the upstream fix, or waive the advisory.** Waiting blocks every merge for an
  unknown time. A waiver was the owner's call, and the owner said no.
- **Stop asking LightGBM for contributions.** The vulnerable path would be unused, but the
  library, and so the failing check, would remain. The DD pack and the monitor need the top
  features (docs/13 §1).
- **CatBoost.** About 97 MB, and it brings matplotlib and plotly into the image.
- **scikit-learn's `HistGradientBoostingClassifier`.** Already installed, but it has no
  per-feature contributions, so it would need `shap` as well.
- **Convert the stored LightGBM trees.** A parser and a second scoring path, kept for a few
  minutes between a deploy and its retrain.

## Consequences

- _The comparison with LightGBM on `demo` and `eval` is running; its numbers go here._
- **Deploying this has a gap.** From the api's rollout until the retrain finishes, a payment that
  needs a model gets `NOT_INITIALISED` (503) and the mule score is the 0.10 fallback. Deploy it
  outside a demo.
- **Rolling back past this release needs a retrain too** (docs/23 §9): the older code can't read
  XGBoost blobs.
- A stored model is still trusted input: the SHA-256 check stays, and blobs are loaded only from
  `model_artifacts`.
