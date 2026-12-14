# Evaluation report, 2026-12-14

## Results

Value [95% cluster-bootstrap CI over customers].

| Metric | B1 | B2 | DELPHI |
|---|---|---|---|
| Fraud ₹ prevented | ₹203,589,356 [₹187,896,338, ₹220,881,708] | ₹56,684,028 [₹49,275,653, ₹63,927,873] | ₹177,729,854 [₹163,318,761, ₹192,340,200] |
| Fraud recall (count) | 60.9% [58.2%, 63.2%] | 14.7% [13.3%, 15.9%] | 50.9% [48.8%, 53.0%] |
| Fraud recall (₹) | 88.1% [86.3%, 89.9%] | 24.5% [21.9%, 27.0%] | 76.9% [74.5%, 79.3%] |
| Coercion catch rate | 48.6% [44.7%, 52.2%] | 3.4% [2.7%, 4.2%] | 38.8% [36.1%, 41.4%] |
| Genuine-hold rate | 1.1% [1.1%, 1.1%] | 0.0% [0.0%, 0.0%] | 0.2% [0.2%, 0.2%] |
| Genuine-hold rate (vulnerable) | 1.0% [1.0%, 1.1%] | 0.0% [0.0%, 0.0%] | 0.2% [0.2%, 0.3%] |
| Median hold resolution time | ∞ [∞, ∞] | 361.7 min [317.8 min, 402.5 min] | 2,108.5 min [2,031.8 min, 2,219.3 min] |
| p90 hold resolution time | ∞ [∞, ∞] | 899.9 min [876.7 min, 918.3 min] | 2,876.0 min [2,857.0 min, 2,901.7 min] |
| Friction cost per fraud ₹ prevented | 0 [0, 0] | 0.00225 [0.00201, 0.00256] | 0.00472 [0.00436, 0.00514] |
| Active probes per genuine payment | 0 [0, 0] | 0.00449 [0.00427, 0.0047] | 0.0199 [0.0194, 0.0205] |
| Label coverage (held, 7 days) | 6.7% [6.1%, 7.3%] | 98.9% [97.8%, 99.8%] | 91.7% [90.6%, 92.9%] |
| Uncertainty reduced per investigator minute (bits) | 0.0488 [0.0474, 0.0504] | 0.0522 [0.0488, 0.0552] | 0.0836 [0.0791, 0.0884] |
| Due-diligence completeness | n/a | n/a | n/a |
| Golden-hour recovery ratio (Chase) | 64.6% [59.0%, 69.2%] | 83.1% [80.5%, 85.6%] | 75.4% [70.8%, 79.9%] |
| Golden-hour recovery ratio (manual baseline) | 70.8% [64.9%, 75.8%] | 72.6% [69.0%, 75.8%] | 70.7% [65.4%, 75.9%] |
| Median tracing delay (Chase) | ∞ [∞, ∞] | ∞ [112.4 min, ∞] | ∞ [∞, ∞] |
| Median tracing delay (manual baseline) | 42.8 min [40.7 min, 44.9 min] | 42.4 min [41.2 min, 43.8 min] | 43.0 min [41.1 min, 45.0 min] |
| Wrongful liens (Chase) | 0 [0, 0] | 0 [0, 0] | 0 [0, 0] |
| Wrongful liens (manual baseline) | 0 [0, 0] | 0 [0, 0] | 0 [0, 0] |
| Typology attribution accuracy | 0.0% [0.0%, 0.0%] | 0.0% [0.0%, 0.0%] | 33.9% [30.9%, 36.7%] |

### Ablations

| Metric | DELPHI-myopic | DELPHI-no-active |
|---|---|---|
| Fraud ₹ prevented | ₹188,022,991 [₹173,509,221, ₹204,717,959] | ₹156,741,881 [₹143,393,657, ₹170,680,824] |
| Fraud recall (count) | 56.3% [54.0%, 58.4%] | 44.2% [42.1%, 46.1%] |
| Fraud recall (₹) | 81.4% [79.2%, 83.5%] | 67.8% [65.1%, 70.7%] |
| Coercion catch rate | 45.4% [42.2%, 48.0%] | 32.5% [29.8%, 35.1%] |
| Genuine-hold rate | 0.2% [0.2%, 0.3%] | 0.3% [0.3%, 0.3%] |
| Genuine-hold rate (vulnerable) | 0.3% [0.3%, 0.4%] | 0.4% [0.4%, 0.5%] |
| Median hold resolution time | 344.0 min [309.7 min, 398.2 min] | 2,086.6 min [2,028.7 min, 2,164.1 min] |
| p90 hold resolution time | 947.5 min [941.3 min, 954.0 min] | 2,911.2 min [2,896.7 min, 2,941.3 min] |
| Friction cost per fraud ₹ prevented | 0.00263 [0.00243, 0.00287] | 0 [0, 0] |
| Active probes per genuine payment | 0.0125 [0.012, 0.0129] | 0 [0, 0] |
| Label coverage (held, 7 days) | 92.5% [91.4%, 93.6%] | 92.8% [91.8%, 93.8%] |
| Uncertainty reduced per investigator minute (bits) | 0.0567 [0.052, 0.0619] | 0.103 [0.0979, 0.109] |
| Due-diligence completeness | n/a | n/a |
| Golden-hour recovery ratio (Chase) | 75.9% [71.3%, 80.0%] | 77.5% [73.3%, 81.5%] |
| Golden-hour recovery ratio (manual baseline) | 72.5% [67.2%, 77.4%] | 72.5% [67.7%, 77.2%] |
| Median tracing delay (Chase) | ∞ [∞, ∞] | ∞ [∞, ∞] |
| Median tracing delay (manual baseline) | 42.9 min [40.9 min, 44.9 min] | 42.6 min [40.8 min, 44.2 min] |
| Wrongful liens (Chase) | 0 [0, 0] | 0 [0, 0] |
| Wrongful liens (manual baseline) | 0 [0, 0] | 0 [0, 0] |
| Typology attribution accuracy | 33.1% [30.3%, 35.8%] | 31.1% [28.0%, 34.1%] |

### Information yield per probe (DELPHI)

| Probe | Bits |
|---|---|
| BENEFICIARY_INTEL | 0.0982 [0.0943, 0.102] |
| BIOMETRIC_STEP_UP | 0.112 [0.0971, 0.126] |
| CALL_STATUS | 0.0117 [0.0111, 0.0123] |
| COOLING_OFF | 0.106 [0.0882, 0.123] |
| COUNTERPARTY_PHONE_RISK | 0.0236 [0.0226, 0.0246] |
| DEVICE_POSTURE | 0.0284 [0.0272, 0.0296] |
| OTP_STEP_UP | 0.0807 [0.0619, 0.102] |
| PURPOSE_QUESTION | 0.0964 [0.0919, 0.101] |
| SESSION_BEHAVIOUR | 0.028 [0.0268, 0.0292] |
| SPELL_BREAKER_DIGITAL_ARREST | 0.183 [0.163, 0.203] |
| SPELL_BREAKER_INVESTMENT | 0.206 [0.181, 0.234] |

Not measured in this run:

- Due-diligence completeness: the replay opens no cases, so there is no DD pack to check (docs/09 §7).

## Pre-registered targets (docs/22 §5)

| Target | Threshold | Verdict |
|---|---|---|
| Genuine-hold rate | ≥ 50% lower than B1, at fraud ₹ prevented ≥ B1 | Missed |
| Coercion catch rate | ≥ 2× B2 | Met |
| Median hold resolution time | ≤ 1/10 of B1 | Met |
| Label coverage (held) | ≥ 80.0% | Met |
| Golden-hour recovery ratio | ≥ 2× the manual baseline | Missed |
| Due-diligence completeness | 100.0% | Not measured |

- **Genuine-hold rate.** Missed: DELPHI prevents less fraud than B1 (DELPHI prevents ₹177,729,854 of fraud, B1 ₹203,589,356).
- **Coercion catch rate.** Met. DELPHI catches 38.8% of coercion payments whose OTP passes, B2 3.4%.
- **Median hold resolution time.** Met. DELPHI's median is 2,108.5 min, B1's ∞. B1 leaves at least half its holds unresolved, so its median is unbounded and any finite median meets this target: it says little on its own.
- **Label coverage (held).** Met. DELPHI's label coverage is 91.7% (B1 6.7%). DELPHI's in-session declines count as held but never reach the queue, so they have no label here, which counts against DELPHI; every policy's other holds are labelled through the same queue, so the baselines are not complaint-only as in docs/12 §4.
- **Golden-hour recovery ratio.** Missed: on the frauds DELPHI let through, its Chase recovers 75.4% of the reported loss in the golden hour, the manual baseline 70.7%, below 2× the manual.
- **Due-diligence completeness.** Not measured: the replay opens no cases, so there is no DD pack to check (docs/09 §7).

## Caveats

- The data is synthetic, and fraud is oversampled.
- The response models are perturbations of KB v1, so the KB is roughly right by construction. A real deployment must elicit its own numbers.
- The engine assumes naive Bayes: observations are independent given the hypothesis.
- Unresolved holds count as +∞ in the hold resolution times (docs/22 §4).
- Evidence is read from one reference bank in which nothing is stopped (docs/22 §3). A fraud's earlier payments went through there, so a later one can show a payee relationship that hides it, and its mule's account shows inbound fan-in, fast dwell and shared devices that expose it. Either can favour or count against the policy that stops more; the net direction is mixed.
- Chase ranks every candidate with the fallback mule score (docs/13 §6): the harness has no mule scorer, so a lien's expected wrongful cost is high and small losses are not worth one. A lien does not hold back later transfers in the harness's ledger, which counts against Chase and the manual baseline alike (docs/22 §4).

## Reproducibility

- Dataset: `eval profile, generated in memory` (generator 17)
- Seeds: bootstrap 7, dataset 7, replay 7
- KB: DELPHI KB v1, sha256 `7ae6bb224979b840b54730ca9734dacb727dabf0314a86fbd9f84c0456b28cb3`
- Code: `46d7b4f`

## Statements on the pre-registered targets (#124)

Added on review. Everything above is the report `delphi evaluate` wrote, unchanged. Three targets
are met, one of them only because B1's median is unbounded; two are missed; one is not measured.

- **Genuine-hold rate: missed.** DELPHI holds far fewer genuine payments than B1: 0.2% [0.2%,
  0.2%] against 1.1% [1.1%, 1.1%]. The target also asks it to stop at least as much fraud as B1,
  and it does not: ₹177,729,854 [₹163,318,761, ₹192,340,200] against ₹203,589,356
  [₹187,896,338, ₹220,881,708], about 13% less. It catches fewer frauds too (recall 50.9%
  against 60.9%). The intervals overlap, but the estimate is below B1's, so this run doesn't show
  DELPHI giving fewer false alarms at the same protection. DELPHI-myopic prevents more
  (₹188,022,991) and is still below B1.
- **Coercion catch rate: met.** DELPHI stops 38.8% [36.1%, 41.4%] of the coercion payments whose
  OTP would pass, against B2's 3.4% [2.7%, 4.2%], over ten times B2's, far past the 2× asked.
  B2 is the target's comparison; B1 catches more than DELPHI here (48.6% [44.7%, 52.2%]).
- **Median hold resolution time: met, but this says little.** B1 leaves at least half its holds
  unresolved, so its median is ∞, and any finite median is under a tenth of it. DELPHI's own median
  is 2,108.5 min (about 35 hours), almost six times B2's 361.7 min. DELPHI-no-active's (2,086.6 min)
  is about the same, so the active probes are not what makes it slow; DELPHI-myopic's is 344.0 min.
- **Label coverage (held): met.** DELPHI's is 91.7% [90.6%, 92.9%], above 80%, and B1's is 6.7%,
  below the 30% the spec expected. B2 reaches 98.9%, higher than DELPHI: every policy's holds go
  through the same simulated queue, and DELPHI's in-session declines never reach it (the report's
  note above).
- **Golden-hour recovery ratio: missed, and out of reach as written.** On the frauds DELPHI let
  through, Chase recovers 75.4% [70.8%, 79.9%] of the reported loss in the golden hour, and the
  manual baseline 70.7% [65.4%, 75.9%]. That is about 1.07 times the manual, and the intervals
  overlap, so this run doesn't show Chase recovering more. A ratio of 2× the manual's 70.7% would
  mean recovering more than 141% of the loss, which can't happen, so the target needs restating
  before a run can meet it. Chase's median tracing delay is ∞ under every policy: a chase that
  places no lien counts as +∞ (docs/22 §4), so at least half the chased complaints got no lien,
  while the manual baseline traces in about 43 min. The caveat above gives the likely cause: the
  harness has no mule scorer, so every lien carries the fallback score's high expected wrongful
  cost.
- **Due-diligence completeness: not measured.** The replay opens no cases, so there is no
  due-diligence pack to check (docs/09 §7). This run says nothing about the target either way.
