# 11 — Typology Scout and the typology lifecycle

Research §9.7. Module `delphi.scout`. This is how DELPHI finds **previously unknown** fraud and
turns it into a versioned typology, with FDE engineers and investigators in the loop.

## 1. Input: the unexplained queue

A Guardian session or case enters the unexplained queue when its **terminal** posterior has
P(UNEXPLAINED) ≥ `unexplained_routing_threshold` (0.35). It stays there until it is assigned to
a promoted typology, or dismissed by an FDE engineer.

**Implementation (#117).** The queue is one SQL query (`delphi.scout.queue`), bounded by every
caller (a page, a count, one item):
- The sources are `guardian.api.unexplained_sessions_query` (decided sessions flagged
  `unexplained`, partial index on `decided_at`) and `navigator.api.unexplained_reviews_query`
  (disposed ACCOUNT_REVIEW cases, with the P(UNEXPLAINED) threshold applied in SQL).
- Dismissed items and members of promoted clusters are excluded with `NOT EXISTS`, the latter
  through a GIN index on `scout_clusters.member_refs`.
- Items are ordered by `(entered_at, subject_id)`, with a keyset cursor.

## 2. Scout run (`RUN_SCOUT` job)

Triggered manually (`POST /scout/runs`) or automatically when ≥ 10 new items have entered the
queue since the last run.

**Feature vector per item:**

- probe/evidence outcomes, one-hot per source, plus one `not_observed` indicator per source;
- every payment feature in doc 13 §3 marked `scout` ✔ (including the ones excluded from the
  prior model, and `amount_log10`, the amount band), z-scored with the means and standard
  deviations of the run's items (its queue items and the reference sessions);
- payment channel one-hot;
- F3 stage indicators of the customer's last 24 h of events.

**Clustering:** scikit-learn `HDBSCAN(min_cluster_size=5, min_samples=3, metric="euclidean",
allow_single_cluster=True)` on the queue items from the last 30 days, over the columns that
say how the session unfolded, weighted by what in them is unexplained:

- **Payment features** are left out of the distance
  ([ADR-0018](adr/0018-scout-clusters-on-how-a-session-unfolded.md)). They describe who paid
  what (age, amount, device age), which varies within one scam. They still feed each cluster's
  distinguishing features below.
- **Each answer** counts by how strongly it points to ∅
  ([ADR-0019](adr/0019-scout-weighs-answers-by-what-is-unexplained.md)). With
  `r(o) = (1/|O|) / max_h P(o | h)` over the ACTIVE KB's hypotheses (∅'s row is uniform,
  doc 06 §2), `w(o) = ln r(o)` when `r(o) ≥ scout.min_unexplained_ratio` (2.0, a KB model
  default), else 0. In KB v1:
  - BELIEVES_RECEIVING_MONEY weighs ln 25 ≈ 3.2;
  - an answer some hypothesis explains, or nearly does, weighs 0. Context that varies within
    one scam (the payee's listing, phone risk, session behaviour, call status) drops out.

  A promoted typology's answers stop drawing the Scout. `not_observed` weighs 0: a question
  not asked says nothing about the scam.
- **Channel and F3 stages** count 1.

A queue holding one pattern (the Scout's main case: in S-4, collect-refund scams dominate the
queue) is one cluster, not all noise. No `cluster_selection_epsilon` is passed (ADR-0019): the
weighted distances fall below it, and scikit-learn's epsilon search fails when two clusters
closer than it merge at the root. `scout.cluster_selection_epsilon` stays a KB model default
only so a stored version that sets it still loads. **A cluster is a candidate only if at least
half its members gave the same answer with a weight above 0.** A cluster that shares nothing
unexplained (sessions queued on the anomaly percentile alone) has nothing new to name. Its
members, like the points labelled noise, stay in the queue.

**For each cluster:**

- `size`, the time span, and the member ids.
- **Distinguishing features**: the top 8 features by absolute standardised mean difference
  between the cluster and the known-typology-attributed sessions of the same period.
- **Outcome profile**: for each observed source, the cluster's empirical outcome frequencies.
- **Draft likelihood rows**: for each source, (counts + 1) / (n + |O|), i.e. Laplace smoothing,
  with ESS = min(n + |O|, 20). Sources the cluster never observed get no row (uniform by doc 06
  §2 rule 3).
- **Suggested name and description**: `LLM_TYPOLOGY_DESCRIPTION` job (doc 15). The template
  fallback is "Candidate pattern {n}: {top 3 distinguishing features}".

The output is `scout_clusters` rows plus one `typology_drafts` row per cluster, with status
`CANDIDATE`. A run also marks, in the same transaction, the earlier runs' drafts that are still
`CANDIDATE` as `SUPERSEDED` (the owner's decision on #255), so only the latest run's candidates
are open. A draft past `CANDIDATE` (edited, backtested, in shadow, promoted or rejected) is never
touched. A `SUPERSEDED` draft is final: it cannot be edited, and the draft list shows
`CANDIDATE` drafts unless asked for another status. The run audits the transition once, listing
the drafts it superseded (`scout.drafts.superseded`, by the system, on the run). A run that finds
no cluster supersedes the earlier candidates too: it read the newer queue, and a candidate it no
longer finds is stale.

**Implementation** (#117): the clustering core is `delphi.scout.clustering` (pure functions):
`matrix`, `cluster_labels`, `distinguishing_features` (absolute standardised mean difference,
`(mean_c − mean_r) / sqrt((var_c + var_r) / 2)`; a column constant in both groups at different
values separates them perfectly and ranks first, reported as `smd: null, separates: true`; a
column with no difference beyond float noise is left out; with no known-typology items to
compare against there are no distinguishing features),
`outcome_profile`, `draft_likelihoods` (ESS capped at `elicitation.default_ess`) and
`template_name`, composed by `scout()`. Its numbers are the KB's `scout:` section. A feature
missing from an item sits at its training mean (z = 0).

**The queue** (`delphi.scout.queue`, #117):
- **Items:** decided Guardian sessions with the `unexplained` flag, and disposed ACCOUNT_REVIEW
  cases whose posterior at disposition is ≥ `unexplained_routing_threshold`. A PAYMENT_HOLD case
  is not a second item, because its session already is.
- **Leaving the queue:** an item leaves when an FDE engineer dismisses it
  (`scout_queue_dismissals`, one row per item, audited), or when it is a member of a cluster
  whose typology draft is PROMOTED. Members are stored as `{subject_type, subject_id}` refs.
- **The run** (`delphi.scout.run`): `RUN_SCOUT` (`POST /scout/runs`, or `SCOUT_AUTO_TRIGGER`
  once `auto_trigger_new_items` items have entered since the last run) loads the queue items of
  the last `lookback_days`.
  - It is bounded (after #263): at most `DELPHI_SCOUT_MAX_ITEMS` (500) queue items, the newest
    of the lookback, and as many reference sessions (newest first, served by a partial index
    on `guardian_sessions (decided_at DESC, id) WHERE NOT unexplained`). The sensing config is
    parsed once per run. The run's transaction has `SET LOCAL statement_timeout` (30 s) and
    `work_mem` (16 MB).
  - Runs are serialised: a run takes `pg_try_advisory_xact_lock(55)` and, while another holds
    it, skips and says so in its result (a manual and an automatic run, or two manual ones).
  - It is idempotent: a retried job (a lost lease) finds its run by `scout_runs.job_id` (unique)
    and returns it.
  - The auto-trigger enqueues nothing while a `RUN_SCOUT` is QUEUED or RUNNING, nor for
    `DELPHI_SCOUT_FAILURE_BACKOFF_MIN` (60) after the latest one FAILED. It counts the items
    that entered since the last run started (before any run, or after a run that saw ACTIVE
    change mid-run, §6: within the lookback) only up to `auto_trigger_new_items`, so the count
    stays bounded.
  - The reference set is that period's sessions attributed to a known typology: not flagged
    unexplained, with an argmax (taken in SQL) that is neither GENUINE nor UNEXPLAINED.
  - Each item's outcomes are a session's completed probe runs or a case's current evidence
    records. Its features are the doc 13 §3 payment features (none for an account review).
  - Each cluster is stored with its size, members and time span (`first_at`/`last_at`, next to
    its features), plus a CANDIDATE `typology_drafts` row. The draft's spec holds the suggested
    name, the draft likelihood rows and the outcome profile.
  - Each cluster queues `LLM_TYPOLOGY_DESCRIPTION` in the run's transaction, keyed by the
    cluster, with its template name (#530, `delphi.scout.descriptions`). The worker sends
    `{record_id: <cluster id>, suggested_name, stats: {cases: <size>, traits}}` (doc 15 §7), one
    trait per stored distinguishing feature ("<feature>: <cluster mean> in the cluster against
    <reference mean> in known typologies"). It stores the name, the description and their
    source (`LLM` or `TEMPLATE`) on the cluster (`described_name`, `description`,
    `description_source`) and publishes `scout.cluster.updated`. The suggestion changes no
    draft: the draft keeps the run's name until the FDE edits it. A queueing failure is logged
    and never fails the run. A job that ends without text leaves the columns NULL, and the
    Scout screen shows the template name.
- **F3 stage indicators** (the owner's mapping on #255, `delphi.scout.f3`): the customer's
  events in the `scout.f3_window_h` (24 h, a KB model default) before the item's payment, from
  the event types the simulator emits. Each stage is a 0/1 column of the matrix:
  - `INITIAL_ACCESS`: a login from a device first seen in the window, a reported SIM swap
    (`crm_events` `SIM_SWAP_REPORTED`), or remote access or screen sharing active in one of the
    customer's payment sessions in the window (the item's own included). A reported lost device
    is not mapped.
  - `POSITIONING`: a payee added in the window. Limit and profile/contact changes would count
    too, but the simulator emits none yet.
  - `EXECUTION`: an outgoing payment; every item with a payment has its own.
  - `MONETIZATION`: onward movement from the payee, which the bank sees only for its own
    accounts: an executed payment out of a home-bank payee account within the window after the
    item's payment. Otherwise 0.
  - An item without a payment (an account review) has none set.
  - Each check is a bounded existence query on an index; about four per item, so at most about
    2,000 in a run of 500 items. Making them set-based is a later optimisation.
- **Gap fill:** z-scores use the run's own items, because the sensing artifacts store no feature
  means.

## 3. FDE drafting (`DRAFT`)

An FDE_ENGINEER opens a candidate and edits:

- `key` (UPPER_SNAKE_CASE, unique), display name, description, colour, F3 stages, contexts.
- Likelihood rows: accept the empirical rows, or edit them with an elicitation helper. The
  helper takes probabilities plus a confidence (LOW/MEDIUM/HIGH → ESS 10/20/50).
- `open_mass_share` (default 0.5). This is required because the sensing model is not trained on
  the new typology (doc 06 §11).
- The loss block for each decision profile column. The default is copied from
  `APP_INVESTMENT`.
- **Enable existing but disabled sources** (e.g. `COLLECT_INTENT_CHECK`) and set their rows for
  *all* hypotheses (the editor pre-fills KB values for the known hypotheses).

Every save increments `revision` (with an optimistic lock) and returns the draft to `DRAFT`.

**Implementation (#118).** `delphi.scout.drafts` and `GET`/`PATCH /typology-drafts`:
- **The spec.** A draft's `spec` holds:
  - `name` (the display name), `key`, `description`, `color`, `f3_stages` and `contexts`;
  - `likelihoods`: the new hypothesis's rows, starting from the cluster's;
  - `open_mass_share` (0.5), and `loss` (null means `APP_INVESTMENT`'s block);
  - `enabled_sources`: each source ACTIVE has disabled, with a row for every hypothesis;
  - the cluster's `outcome_profile`.
- **Validation.** Every save builds the candidate KB, ACTIVE plus the new hypothesis appended to
  the order and its enabled sources switched on, and runs the KB's own rules (`kb.validate`).
  - A draft that breaks one is a 422 listing the issues in `errors`, and nothing is saved.
  - A draft that is valid but unsaved shows its issues in `GET` (a CANDIDATE lacks a key and a
    colour).
- **A save** needs `If-Match` with the draft's `version` (412 when stale). It is the next
  `revision`, the status returns to DRAFT, and the editor is added to `editors`; it is audited.
- **Not editable:** a draft that is IN_SHADOW, PROMOTED, REJECTED or SUPERSEDED (409).
- **Rows.** An enabled source needs a row for every hypothesis, the new key included; a missing
  or unknown hypothesis is an issue. When `likelihoods` (which starts with the cluster's
  empirical rows, for every source it observed, disabled ones included) and `enabled_sources`
  both give the new hypothesis's row for a source, the `enabled_sources` row wins: enabling a
  source is where the engineer sets it deliberately. A draft with no `loss` copies `APP_INVESTMENT`'s; with no `APP_INVESTMENT` in ACTIVE,
  that is an issue too.
- **Keys.** A draft's key must not be a hypothesis in ACTIVE. Two open drafts may claim the same
  key; promotion enforces uniqueness (§6), because the KB it builds is validated then.
- **Stored specs are read leniently** (unknown fields kept, no length limit on the name), so a
  later field or a long suggested name never breaks a read; an edit is validated strictly.

## 4. Backtest (`RUN_BACKTEST` job) → `BACKTESTED`

Replays, under candidate KB = (ACTIVE + draft), every Guardian session and case from the last 30
days that has stored prior components and observations:

- rebuild the prior (doc 06 §11) and re-apply the stored observations in their original order;
- recompute the terminal decision.

A replay cannot run probes that were never run. The report states this limitation.

**Report:**

| Metric | Definition |
|---|---|
| attributed | # queue items whose argmax is now the new typology |
| attributed_labelled_precision | among attributed items with a label, the share labelled as fraud (any fraud hypothesis) |
| genuine_disturbed | # sessions labelled GENUINE whose decision changed |
| decision_changes | a table of old decision → new decision counts |
| unexplained_rate | before vs after |

There is no automatic pass/fail. The FDE engineer judges, and the report is attached to the
draft.

**Implementation** (#118, `delphi.scout.backtest`):
- `POST /typology-drafts/{id}/backtest` queues `RUN_BACKTEST` for the draft's current revision:
  404 for an unknown draft, 409 unless it is DRAFT or BACKTESTED, 422 with the issues while
  ACTIVE + the draft breaks a KB rule. One live job per revision: asking again returns that job
  (`created: false`, with its `status`) while it is queued, running or has written its report.
  Once it FAILED, was cancelled or ended skipped (no report), asking again queues a new attempt
  (job key `RUN_BACKTEST:{draft}:{revision}:{n}`), so a failed run never blocks its revision.
- The replay covers the sessions decided (status DECIDED: a cancelled session has a
  `decided_at` too, but no decision) in the last `scout.lookback_days` (30) and the cases
  opened in them that stored their prior components (`p_model`, the anomaly percentile), the
  newest `DELPHI_SCOUT_BACKTEST_MAX_ITEMS` (5,000) of each, in one transaction with `SET LOCAL`
  limits (after #263). That transaction is read-only and REPEATABLE READ, so every read sees one
  snapshot: a write that commits during the replay (an outreach label refreshed by
  `replace_label`, which deletes and re-inserts it) is wholly outside it, never half-seen.
  The job's own transaction keeps the lock, the checks and the report's write, under the same
  `SET LOCAL` limits, so the write never waits without bound while it holds lock 57 (#309 review).
  Sessions are read in two branches, the unexplained ones and the rest, so each is served by one
  of `0020_scout`'s partial indexes on `decided_at`; cases without a stored prior are filtered
  out in SQL. Probe runs, evidence, payments, labels and queue dismissals are
  loaded through the Guardian and Navigator facades in chunks of 1,000 ids (`= ANY(:ids)`), never
  one query per item. One backtest replays at a time (advisory lock 57): while another holds it,
  the job raises and is retried with the platform's backoff, rather than skipping. It gets
  `DELPHI_SCOUT_BACKTEST_MAX_ATTEMPTS` (6) attempts, not the platform's 3, so the retries wait
  about 15 minutes in all (30 s doubling), longer than a bounded replay takes. If they run out
  the job ends FAILED, and asking again starts a new one. Each is replayed twice, under ACTIVE and under ACTIVE + the draft, with
  the live Guardian's own steps (`observe`, `final_decision`): comparing the two isolates the
  draft's effect. A session's observations are its completed probe runs. A payment case opens
  the way the live case does (doc 09 §2): its session's prior and probe outcomes under the
  Guardian profile, that posterior carried into the case profile, then its current evidence
  records under the case profile (#300 review). An account review starts from its own prior and
  evidence. An observation the
  profile has no source or outcome for is skipped, and an item whose stored prior fits neither
  profile is counted as `skipped`; any other error in a replay fails the job.
- Labels are the bank's observed labels (`delphi.labels`) for the item's payment (or account),
  chosen by doc 05 §8's precedence (INVESTIGATOR_DISPOSITION > OUTREACH_CONFIRMED >
  CUSTOMER_COMPLAINT > REGISTRY_LISTING > NO_COMPLAINT_60D, the sensing config's
  `label_precedence`), not by which became known last: an investigator's GENUINE outranks a later
  registry listing. "Fraud" is any label but GENUINE. `attributed` counts queue items: the items in
  the Scout's queue as it stands, by its own rules (§1: flagged sessions and disposed account
  reviews at the threshold, less dismissals and promoted clusters). A payment case is never a
  queue item, since its session is (#300 review). The report also gives the numbers of
  sessions, cases and skipped items, the
  revision and ACTIVE's version id, and the limitation above.
- A job whose revision already has a report ends without replaying it again
  (`already_backtested`, not `skipped`), so a second attempt (a retry after the report
  committed, say) does no duplicate work, and asking again reuses that job (#300 review).
- A report is only as fresh as the ACTIVE it compared the draft with. Once ACTIVE has moved
  (a promotion or a rollback since), the report is stale: asking again queues a new attempt,
  which replays against the new ACTIVE, and the job's result names the version it ran on so
  the reuse rule above can tell (#119). Only a revision's latest attempt is ever reused, so an
  older success is never handed back in place of a newer run.
- The job writes the report only if the draft is still at that revision (and DRAFT or
  BACKTESTED): then `backtest_report`, `backtested_revision` and BACKTESTED, audited
  (`scout.draft.backtested`). An edit since makes the report stale, so nothing is written.

## 5. Shadow (`IN_SHADOW`)

- Creates a KB version (parent = ACTIVE + draft) with status `SHADOW`. The draft's backtest
  must be of its current revision and against the current ACTIVE; one against an older ACTIVE
  is `KB_STALE_PARENT` (409), and the engineer backtests again (#119).
- For every new Guardian session and every case update, the shadow KB is evaluated **on the
  same observations** (it cannot choose its own probes). The engine also records which probe the
  shadow *would* have chosen first. The result is stored in `shadow_evaluations`
  `{session_or_case_id, kb_version_id, posterior, decision, would_select_first}`.
- **Case updates** (each evidence record and the disposition, #119): the case starts where the
  shadow left its Guardian session, from that session's own shadow evaluation, and each of the
  case's current evidence outcomes updates it under the shadow's case profile. The row stores
  the decision the shadow would recommend, the evidence source it would fetch next (none once
  it holds the evidence sufficient), and whether it agrees with ACTIVE's recommendation after
  the same update. A case with no Guardian session, or whose session was decided before the
  version went into shadow, is not evaluated. The Navigator reads the stored row, so it needs
  nothing from the Guardian (doc 04 §4.1).
- Exception for sources that are disabled in ACTIVE but enabled in SHADOW (like
  `COLLECT_INTENT_CHECK`): they are never shown to customers while in shadow, so their effect is
  only visible in the backtest and after promotion. The shadow report says so.
- Shadow report: decision agreement rate with ACTIVE, the list of disagreements, new-typology
  attribution count, over each subject's latest evaluation; the counts of sessions and cases
  are also given apart.

## 6. Promotion (`PROMOTED`) — four-eyes

- Requires ≥ `shadow_min_sessions` Guardian sessions evaluated in shadow (default 200; **10
  when `DELPHI_ENV=demo`**, `shadow_min_sessions_demo`). Case evaluations don't count: a case
  follows its own session, so counting both would count one payment twice.
- Requires an approver with role FDE_ENGINEER or ADMIN who has **never edited any revision** of
  the draft (`typology_drafts.editors`).
- Requires the shadow KB version's `parent_id` to still be the current ACTIVE (stale-parent
  rule, doc 07 §1).
- The shadow KB version becomes `ACTIVE`, and the previous ACTIVE becomes `RETIRED`. This
  happens in one transaction, with an audit entry.
- Queue items attributed to the new typology under the new ACTIVE version leave the unexplained
  queue.
- Rollback: an ADMIN/FDE can re-activate the previous version (doc 07 §1) with a reason. Only a
  version that was once ACTIVE: a SHADOW the demo reset retired was never promoted.
- After a rollback to a version without the typology, **the draft's assignment is removed**.
  The rule is that a promoted draft's cluster is taken out of the queue only while the
  typology's key is a hypothesis of the ACTIVE version. So a cluster member returns to the
  unexplained queue unless something else still keeps it out: an FDE dismissed it, or another
  promoted draft's cluster holds it under a key ACTIVE has. A later promotion that keeps the
  typology keeps the assignment, and rolling forward again restores it. The draft stays PROMOTED
  (it was promoted, and the audit trail says so), and its read says `rolled_back: true`.
- A Scout run reads ACTIVE once, without the lifecycle lock. It reads ACTIVE again just before
  it writes its drafts, and it leaves a cluster to the next run if a promotion in between took
  any of its members out of the queue. So a run writes no CANDIDATE for a typology that a
  promotion the re-check observes gave ACTIVE. A promotion that commits after the re-check and
  before the draft insert can still leave a duplicate CANDIDATE, and the next run supersedes it
  (§2).
- A run whose re-check found ACTIVE's hypotheses changed records `active_changed: true` in
  `scout_runs.params`. It is no checkpoint for the auto-trigger (§2): the trigger then counts
  the items within the lookback, as before any run. Such a run may have left a mixed cluster to
  the next run, or missed members a rollback put back in the queue after its read. Those items
  entered before the run started, so they would otherwise never count toward an automatic run.

**Implementation (#119, part A).** `delphi.kb.lifecycle` holds the version transitions
(`promote`, `rollback`, `reject`) and the `shadow_evaluations` table (migration 0025);
`delphi.scout.drafts` the draft's (`shadow_draft`, `promote_draft`, `reject_draft`), each in one
transaction with its audit entries. Entering shadow needs a backtest of the draft's current
revision and no other version in shadow, and it names the draft version the engineer reviewed
(`If-Match`): if anyone edited or backtested the draft since, the request is a 412
`VERSION_CONFLICT`, so a click never shadows a revision the engineer did not see (#362).
Promotion checks, in order: the draft is IN_SHADOW, the approver never edited it
(`FOUR_EYES_REQUIRED`), the parent is still ACTIVE (`KB_STALE_PARENT`), and the shadow minimum (`SHADOW_INSUFFICIENT`; `scout.shadow_min_sessions_demo` when
`DELPHI_ENV=demo`). Rejecting a draft in shadow rejects its SHADOW version too.

**A stale shadow (#352).** A promotion or rollback while a draft is IN_SHADOW leaves its SHADOW
version on a parent that is no longer ACTIVE, and promotion refuses it (`KB_STALE_PARENT`).
"Recreate on current ACTIVE" (doc 07 §1, `POST /typology-drafts/{id}/rebase`) applies the
draft's revision to ACTIVE again as a new SHADOW version and rejects the stale one with the
reason `superseded by rebase`, in one transaction under the lifecycle lock. The draft stays
IN_SHADOW, and its new version's shadow evaluations start from none, so the shadow minimum is
met on the new ACTIVE. It needs no new backtest: the shadow compares the draft with the new
ACTIVE on live sessions. The demo reset (doc 14 §10) retires or deletes every version but v1,
so it returns a draft IN_SHADOW to BACKTESTED, without its shadow version; its backtest ran
against an older ACTIVE, so it is backtested again before it enters shadow again.

**Implementation (#119, part B).**

- **What is stored.** With a version in shadow, every Guardian decision stores one
  `shadow_evaluations` row (`delphi.guardian.shadow`). That covers fast-path sessions too, but
  not the fail-safe (`ENGINE_ERROR`), which decides without running the engine.
- **How the shadow decides.** Its prior is built from the session's stored `p_model` and `q`
  under the shadow profile. Each completed probe's outcome updates it in order, and a source or
  outcome the shadow lacks is skipped. Its decision is d*(posterior).
- **`would_select_first`** is the shadow's greedy plan after the passive phase, `null` if it
  would stop. The plan uses the shadow version's question bank and fairness cap.
- **`agrees`** is exact equality with ACTIVE's decision, so `HOLD_FOR_REVIEW` against
  `PROTECTIVE_HOLD` is a disagreement.
- **Cost.** About five queries and one `plan_step`, in a savepoint inside the decision's
  transaction. It runs before the payment, case and audit writes, so it holds none of their
  locks. A failure rolls back only the savepoint and never blocks the decision. With nothing in
  shadow it costs one indexed query.
- **The shadow minimum** counts distinct subjects, so a subject evaluated twice counts once.
- **The report.** `GET /typology-drafts/{id}/shadow-report` gives the report
  (`kb.lifecycle.shadow_report`), aggregated in SQL over each subject's latest evaluation:
  - the agreement rate;
  - the latest disagreements;
  - how many subjects the new typology explains (its hypothesis is the most probable, and a tie
    goes to the first key alphabetically);
  - the sources enabled only in the shadow. Evaluating cases on their updates is still to come; the page buttons
are part C.

## 7. Demo story S-4 ("the reveal")

The demo dataset's live window contains ~15 `UPI_COLLECT_REFUND` scam payments (doc 14 §6).
Their pattern: channel `UPI_COLLECT_APPROVAL`; purpose answer `BELIEVES_RECEIVING_MONEY`; on a
call with an unknown number in 60% of cases; clean known device; a new payee that looks like a
merchant; amounts ₹2,000–₹50,000. KB v1 has no typology for it, so these sessions end with a
high P(UNEXPLAINED), because `BELIEVES_RECEIVING_MONEY` has likelihood 0.01 under every known
hypothesis and 0.25 under ∅.

**Known failure ([TD-6](tech-debt.md)).** In the ENG-S4 calibration harness
(`backend/tests/golden/test_s4_calibration.py`), 3 of 15 sessions reach P(UNEXPLAINED) ≥ 0.35
(ENG-S4 wants 70%). That is a harness measurement, not one of the live demo. It uses 15
synthetic collect-refund payments, scored with the sensing models trained on `demo`. The answers
are drawn from the response model. It does not run the passive BENEFICIARY_INTEL and
COUNTERPARTY_PHONE_RISK probes that the Guardian can run. Most payments score an anomaly
percentile q below doc 06 §11's ramp, so the prior opens almost no UNEXPLAINED mass. Until
that is fixed (#359), the demo must not promise that the collect-refund sessions reach the
Scout queue, nor a cluster of ≥ 10 in step 1.

Script:

1. Run Scout → one cluster of ≥ 10 → candidate "Customer believes they are receiving money
   (collect request)".
2. The FDE engineer sets key `APP_COLLECT_REFUND` and enables `COLLECT_INTENT_CHECK` with row
   EXPECTS_TO_RECEIVE 0.85 for the new typology.
3. Backtest → attributed ≥ 80% of the cluster.
4. Shadow → autoplay generates ≥ 10 sessions.
5. A second user approves → ACTIVE.
6. A fresh collect-refund payment gets `COLLECT_INTENT_CHECK`, is attributed to
   `APP_COLLECT_REFUND`, and is held.

Acceptance: e2e test E2E-S4 (doc 21).
