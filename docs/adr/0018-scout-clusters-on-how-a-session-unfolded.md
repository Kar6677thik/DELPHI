# ADR-0018: The Scout clusters on how a session unfolded, not on the payment's features

- **Status:** Accepted (2026-12-19)
- **Date:** 2026-12-14

## Context

The Scout (docs/11 §2) clusters its queue with HDBSCAN on one vector per item: the outcome
one-hots (with `not_observed`), the z-scored `scout` payment features, the channel and the F3
stages. `cluster_selection_epsilon` is 1.0, approved on #117 because it sits below the √2
distance of one differing answer. So a pattern keeps its members, and a pattern one answer
apart stays separate. #197 measured it on fixtures whose payment features barely varied
(amounts within σ 0.05).

Live, the Scout finds nothing. After ADR-0017, 7 to 11 of S-4's 15 victims reach the queue on
the CI stack, and the Scout returns 0 clusters (#119). Measured on a real database seeded with
`demo`, with the victims' payments built as `RUN_SCOUT` builds them:

- 14 of the 23 payment features vary among the victims: age, amount, device age, payee account
  age, session duration and others. They are z-scored over the run's own items, so each
  varying feature adds about √2 to a typical pair. Two victims are a median 5.3 apart. Each
  victim's 3rd-nearest neighbour (what `min_samples=3` uses) is 2.6 to 6.6 away. At ε = 1.0
  every victim is noise, and only ε ≥ 6 keeps them together.
- Scaling by the genuine payments' spread instead of the run's (what docs/11 §2 said) leaves
  a median of 4.1.

Within one scam, these features describe who the victim is and what they paid, and that
varies by design. On `eval`'s full queue (1,461 sessions at P(UNEXPLAINED) ≥ 0.35, from the
harness on main), clustering the outcome and channel columns alone gives 66 clusters, most of
them pure by true scenario. Collect-refund sessions form clusters that are 100% refund.

## Decision

1. HDBSCAN clusters on the outcome, `not_observed`, channel and F3 columns
   (`FeatureSpace.clustering_columns`). The payment features are left out of the distance.
2. The payment features stay in the matrix for each cluster's distinguishing features (the
   standardised mean difference against the reference), which is where an FDE reads them.
3. `cluster_selection_epsilon` keeps its value and its meaning: one differing answer (√2)
   separates two patterns.

docs/11 §2 also now says what the code does: the payment features are z-scored over the run's
items (queue and reference), not with training statistics.

## Alternatives considered

- **Raise ε to about 6.** This keeps S-4's victims together, but at that distance three
  differing answers no longer separate two patterns, so the approved meaning is lost.
- **Scale the payment block by 1/√k** (k features) so it counts like about one answer. On S-4
  this still leaves typical pairs near ε, so the result depends on how many features vary. It
  adds a tuning choice for no gain over leaving them out.
- **Z-score with training statistics**, as docs/11 said. The median drops from 5.3 to 4.1:
  still all noise.
- **Drop ε** (HDBSCAN's default). One pattern then keeps only its densest core: 5 of S-4's 15.

## Consequences

- A pattern whose members answer alike now clusters, whatever their ages and amounts.
- Two patterns that differ only in their payment features (the same answers and channel, but
  different amounts) are one cluster. The distinguishing features still show the difference,
  and the FDE can split the draft when editing it.
- S-4 is not settled by this alone. With this change, 10 of 15 victims reached the queue on
  the CI stack and the Scout still found no cluster, because their answers differ too (#493
  logs them). All 10 were KNOWN_DEVICE, and all 7 asked the purpose question answered
  BELIEVES_RECEIVING_MONEY. But BENEFICIARY_INTEL took four values, COUNTERPARTY_PHONE_RISK
  and SESSION_BEHAVIOUR two or three each, and CALL_STATUS was on a call for some and not for
  others. Only two victims gave the same answers on every source. When the queue holds one
  pattern, HDBSCAN is in its single-cluster mode, where ε is a hard radius: a member needs
  `min_samples` neighbours with identical answers. What "one pattern" should mean for answers
  that vary within a scam is the open question on #119.
