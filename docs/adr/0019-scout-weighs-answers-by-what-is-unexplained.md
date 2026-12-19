# ADR-0019: The Scout weighs each answer by how strongly it points to ∅

- **Status:** Accepted (2026-12-19)
- **Date:** 2026-12-15
- **Amends:** [ADR-0018](0018-scout-clusters-on-how-a-session-unfolded.md), point 3
  (`cluster_selection_epsilon`)

## Context

ADR-0018 took the payment features out of the Scout's distance. On the CI stack, 10 of S-4's
15 victims then reached the queue, and the Scout still found no cluster (#119). The victims'
answers differ:

| Source | Answers among the 10 queued victims |
|---|---|
| DEVICE_POSTURE | KNOWN_DEVICE ×10 |
| PURPOSE_QUESTION | BELIEVES_RECEIVING_MONEY ×7, not asked ×3 |
| BENEFICIARY_INTEL | CLEAN_KNOWN_ENTITY ×6, LISTED_SUSPECT ×2, HIGH_MULE_SCORE ×1, CLEAN_UNKNOWN ×1 |
| COUNTERPARTY_PHONE_RISK | VERY_HIGH ×6, MEDIUM_HIGH ×4 |
| SESSION_BEHAVIOUR | NORMAL ×5, HESITANT_OR_PASTED ×4, CADENCE_MISMATCH ×1 |
| CALL_STATUS | NOT_ON_CALL ×4, ON_CALL_UNKNOWN_NUMBER ×3, not asked ×3 |

Every answer counted √2 against `cluster_selection_epsilon` (1.0). With a queue holding one
pattern, HDBSCAN's single-cluster mode treats ε as a hard radius, so a member needed
`min_samples` neighbours that answered identically on every source. Only two victims did. The
Scout could only find a scam whose victims answer alike everywhere, and no real one does: the
payee, the phone risk and the session vary from victim to victim.

What the victims share is what made them unexplained: BELIEVES_RECEIVING_MONEY, which has a
likelihood of 0.01 under every KB v1 hypothesis and 1/4 under ∅. The answers that vary are
ones some known typology already explains.

## Decision

1. For each answer `o` of a source with outcomes `O`, let
   `r(o) = (1/|O|) / max_h P(o | h)` over the ACTIVE KB's hypotheses. ∅'s row is uniform
   (docs/06 §2), so `r` is how much more likely the answer is under ∅ than under the
   hypothesis that explains it best. The answer weighs `w(o) = ln r(o)` if
   `r(o) ≥ scout.min_unexplained_ratio` (2.0, a KB model default), else 0 (`novelty_weights`).
   In KB v1, BELIEVES_RECEIVING_MONEY weighs 3.22, EXPECTS_TO_RECEIVE 1.61,
   ON_CALL_KNOWN_CONTACT 1.02 and SPELL_BREAKER_DIGITAL_ARREST's YES 0.80. Every other answer
   weighs 0, including LISTED_SUSPECT, HIGH_MULE_SCORE, the phone risks, session behaviour,
   NOT_ON_CALL and KNOWN_DEVICE.
2. HDBSCAN clusters on the answer one-hots scaled by `w`. `not_observed` weighs 0, because a
   question the Guardian didn't ask says nothing about the scam. Channel and F3 stages weigh 1.
3. No `cluster_selection_epsilon` is passed. Weighted distances fall below 1.0, and
   scikit-learn 1.9.1's epsilon search raises a `TypeError` when two clusters closer than ε
   merge at the root (minimal case: two groups of 5 identical points 0.105 apart). The KB key
   stays a model default, unused, so a stored version that sets it still loads.
4. A cluster is a candidate only if at least half its members gave the same answer with
   `w > 0`. A cluster that shares nothing unexplained has nothing new to name, and its members
   stay in the queue, like noise.
5. The run stores the weights it used (`scout_runs.params.answer_weights`, the answers above 0).

KB v1's hash is unchanged: the new key is a model default, left out of the canonical content
unless a version sets it.

## Evidence

On `eval`'s full queue (1,461 sessions with P(UNEXPLAINED) ≥ 0.35, from the harness on main:
913 ATO, 221 digital arrest, 148 genuine-unusual, 96 collect-refund, 61 genuine-routine and 22
investment), run through `delphi.scout.clustering.scout` on outcomes and channel:

| | Equal weights, ε 1.0 (ADR-0018) | Weighted, no ratio floor | Weighted, ratio ≥ 2 |
|---|---|---|---|
| Clusters | 66 | 14 | **5** |
| Collect-refund | largest 15 of 96 | largest 49 of 96 | **one cluster, 62 of 96, 100% refund** |
| Clustered sessions in ≥ 90%-pure clusters | 60% | 19% | **91%** |

With the floor, the five clusters are collect-refund (62, pure), three digital-arrest clusters
(31 at 94%, 13 and 5 at 100%) and one genuine-unusual cluster (11, 55%). The rest, mostly ATO and
genuine sessions queued on the anomaly percentile, share nothing unexplained and stay in the
queue. Without the floor, answers about 1.1× as likely under ∅ (a VERY_HIGH phone risk)
counted. They kept a 263-session mixed cluster (60% ATO) alive through rule 4. Floors from 1.5
to 2 give the same five clusters. At 3, the digital-arrest clusters go too.

On E2E-S4's 10 queued victims, the Scout finds one cluster of 7: every victim who answered
BELIEVES_RECEIVING_MONEY. The other 3 weren't asked the question and stay in the queue.

## Alternatives considered

- **A larger ε** (2 or 3 differing answers). This loses ADR-0018's meaning, and on `eval` it
  merges typologies that differ in a few answers.
- **Script S-4's victims to answer alike.** The demo passes, but it shows only that the Scout
  groups identical sessions.
- **No floor on the ratio.** See the evidence: near-explained answers hold mixed clusters
  together.
- **Weigh by `1 − max_h P(o | h)`.** This gives LISTED_SUSPECT 0.75 and VERY_HIGH 0.70, because
  no single typology expects them strongly. The context that varies within a scam would still
  split it.
- **Weigh by the answer's rarity among the reference sessions.** Right after a demo reset the
  reference is close to empty, and the weights would depend on what else happened to be
  decided.

## Consequences

- The Scout groups unexplained sessions by what was unexplained. Context that a known typology
  explains no longer splits a pattern.
- When a draft is promoted, its answers become explained (APP_COLLECT_REFUND with
  EXPECTS_TO_RECEIVE at 0.85), so the next run's weights stop drawing those sessions together.
- A victim the Guardian didn't ask the telling question has nothing unexplained to share, and
  stays in the queue. That limits S-4: with 15 victims, 7 to 11 queued and about 70% of those
  asked, the Scout's cluster is about 5 to 8, below docs/11 §7's "one cluster of ≥ 10".
  E2E-S4 stays `test.fail`, and the bar is the owner's call.
- Equal weights (`answer_weights=None`) remain for unit tests of HDBSCAN's mechanics. Every
  `RUN_SCOUT` passes the KB's weights.
