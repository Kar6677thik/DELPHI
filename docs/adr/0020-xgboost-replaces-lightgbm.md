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

- **Quality.** On `eval` both models are a little better. On `demo` the prior is level, and the
  mule scorer ranks its 8 test mules worse. Same rows and splits, test split (#567, 23 Dec):

  | | LightGBM | XGBoost |
  |---|---|---|
  | Prior on `eval`: log loss / macro AUC / ECE | 0.01326 / 0.9856 / 0.0006 | 0.01251 / 0.9881 / 0.0005 |
  | Prior on `demo`: log loss / macro AUC / ECE | 0.02294 / 0.9603 / 0.0021 | 0.02237 / 0.9586 / 0.0021 |
  | Mules on `eval`: AUC / log loss | 0.934 / 0.0363 | 0.950 / 0.0337 |
  | Mules on `demo`: AUC / log loss (8 test mules) | 0.788 / 0.0532 | 0.625 / 0.0573 |

  The `demo` mule split has 8 mules, so its AUC says little; its gate is not enforced (docs/13
  §6).
- **How the two settings were chosen.** `min_child_weight` in {1, 5, 20, 100} (no 100 for mules)
  and `reg_lambda` in {0, 1, 10}, on validation log loss over both profiles. For the prior, all 12
  pairs are within 0.0005 of each other, so the choice of 20 and 10 is for stability: on small
  data a lower `min_child_weight` fits single rows. For the mules, 5 and 10 is the best on `demo`
  and within 0.0002 of the best on `eval`; at 20 the scorer learns nothing on `demo`.
- Training the prior on `eval` takes about half as long (98 s against 199 s).
- **Deploying this has a gap.** From the api's rollout until the retrain finishes, a payment that
  needs a model gets `NOT_INITIALISED` (503), the mule score is the 0.10 fallback, and `GET /status`
  says the models are not ready. Deploy it outside a demo. If the retrain fails, a manual one is
  needed (docs/23 §9).
- **Rolling back past this release needs a retrain too** (docs/23 §9): the older code can't read
  XGBoost blobs.
- **pip-audit matches by name,** so an advisory filed against `xgboost` would miss `xgboost-cpu`. CI
  audits `xgboost` at the `xgboost-cpu` version as well.
- A stored model is still trusted input: the SHA-256 check stays, and blobs are loaded only from
  `model_artifacts`.
