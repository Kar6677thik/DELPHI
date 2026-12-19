# ADR-0017: A value the anomaly forest never saw in training gets q = 1

- **Status:** Accepted (2026-12-19)
- **Date:** 2026-12-14

## Context

The anomaly percentile `q` (docs/13 §5) opens the prior's UNEXPLAINED mass above a knee of
0.90 (docs/06 §11). Demo story S-4 relies on it: a new fraud pattern (UPI_COLLECT_REFUND,
hidden from the KB) should look unexplained, so that its sessions reach the Scout queue. They
don't (TD-6). The spike in #359 measured why, on the full `eval` profile:

- Only 29.7% of collect-refund payments reach q ≥ 0.90, with a median q of 0.825. The knee
  isn't the limit: at a knee of 0.80, 10.8% of refund payments reach P(UNEXPLAINED) ≥ 0.35,
  against 10.1% at 0.90. The #134 double-count guard isn't either: adding the probe inputs to
  the forest gives 11.1%. Both raise the genuine-hold rate.
- One feature separates the refunds perfectly: `channel_UPI_COLLECT_APPROVAL` is 1 on every
  refund payment and 0 on every genuine one. But the forest is trained on GENUINE payments
  only. In those rows the column is constant, and an isolation tree only splits on a feature
  whose values differ within its node. So the forest is structurally blind to a value that
  training never had. On `eval`, three columns are constant in training: `limit_change_24h`,
  `channel_UPI_COLLECT_APPROVAL` and `channel_CASH_OUT`.

The value is new, and that is the signal. "A payment no genuine payment in training
resembled on this feature" is exactly what the open mass is for.

## Decision

1. When the anomaly model is trained, it records each feature column whose value is the same
   in every training row, along with that value. It stores them in the artifact
   (`constant`, blob format 2).
2. A payment that differs on any recorded column gets `q = 1`. Otherwise `q` is the
   percentile of its forest score, as before.
3. Every path that computes `q` applies the rule: `AnomalyModel.percentile`, `percentiles` (the
   batch path) and `percentile_of_row` (the Guardian's flat-forest inference).
4. Format-1 artifacts still load. They have no recorded columns, so they score as before until
   the next `TRAIN_SENSING` replaces them.

The engine is unchanged. `q`'s range, the knee and the KB numbers stay as they are.

## Alternatives considered

- **Lower the knee to 0.80.** +0.7 points of refund coverage, and the genuine-hold rate goes
  from 0.166% to 0.194%. It moves every payment's open mass, not the novel ones.
- **Train the forest on the probe inputs too** (drop the #134 guard). +1.0 point, and a 0.205%
  genuine-hold rate. It double-counts device and mule evidence, and refund payments look
  normal on those features anyway.
- **Raise `open_mass_slope` from 0.18 to 0.38 on top of this rule.** 34.6% of refunds reach
  0.35, but the genuine-hold rate doubles to 0.327%, the median hold resolution goes from 2,406
  to 4,559 min, and attribution accuracy falls from 0.339 to 0.279. It is a KB number (owner's
  call), and it isn't proposed.
- **Train on a one-class model that handles categorical novelty natively** (for example, a
  per-feature frequency model next to the forest). This is a second model to train, store and
  explain, for what a stored list of constant columns already gives.
- **Rule on any value outside the training range of every feature.** Continuous features such
  as amounts would fire on ordinary large payments. Restricting the rule to columns that were
  constant targets the blind spot without overlapping what the forest already sees.

## Consequences

- On `eval` (#359, main at `bd80e64`):

  | | KB v1 | This ADR |
  |---|---|---|
  | Genuine payments the rule fires on | n/a | 0 of 424,687 |
  | Collect-refund payments, P(UNEXPLAINED) ≥ 0.35 | 10.1% | 22.1% |
  | Genuine-hold rate | 0.166% | 0.166% |
  | Fraud recall (count) | 50.9% | 52.4% |
  | Median hold resolution | 2,108 min | 2,406 min |

  The median hold resolution rises because more refund payments are held, not genuine ones.
- This alone doesn't make S-4 pass. KB v1 opens at most u = 0.20, and while MULE has no mule
  scorer it is KB-only and takes half of u. A collect-refund session therefore starts near
  P(UNEXPLAINED) = 0.10 and has to rely on its probes. TD-6 stays open: re-measure E2E-S4 live,
  then look at the collect-refund answers.
- A genuine payment on a channel no training payment used also gets q = 1. That is the intent,
  but a new legitimate channel would raise UNEXPLAINED until retraining sees it. The artifact's
  `n_constant_features` metric shows how many columns the rule watches.
- The rule compares exact values. Features are computed the same way online and offline
  (docs/13 §3), so a constant column's value is exactly reproducible.
