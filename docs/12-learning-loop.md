# 12 — Learning loop

Research §9.8, §10 (L5). Module `delphi.learning`.

## 1. What learns and what does not

| Learns | How |
|---|---|
| Likelihood rows (Dirichlet α) | Bayesian count updates from labelled sessions and cases (§2) |
| Sensing models | Periodic retrain on available labels (doc 13 §7) |
| The hypothesis set | Scout + FDE typology lifecycle (doc 11) |

| Does not learn automatically | Why |
|---|---|
| Loss tables, costs, guardrails | Business and regulatory policy: they change only by human edit in a new KB version |
| Probe catalogue | Probes are code |

## 2. Likelihood update (`RUN_LEARNING` job)

**Input:** all sessions and cases with `kb_version_id` in the lineage of the current ACTIVE
version that (a) have a label known at run time, and (b) are not already counted (tracked in
`learning_contributions`, keyed by subject id + source key, so the job is idempotent).

For each labelled subject with hypothesis h* (`UNEXPLAINED` is never a label) and each completed
observation (source a, outcome o) on it, where a has a row for h*:

```
α_new[a][h*][o] = decay · α_old[a][h*][o] + w
w = 1.0  (all label sources; configurable per label_source)
decay = 1.0 by default (no forgetting); 0.98 available for drift experiments
```

Then cap and floor the row together. Its total is S = Σ α_new[a][h*] held in the validator's
ESS bounds [2, max_ess (500)]. The
floor is α ≥ 0.01, raised to `PROB_FLOOR` (1e-4, doc 07) × S where that is higher: at an ESS of
500, α = 0.01 would be a probability of 2e-5, which the KB validator refuses. An α below the floor
is set to it, and the other α share what is left of S in proportion to their values, repeated
until none is below. So a learned row's ESS stays within [2, max_ess] (an extreme decay or a tiny
label weight cannot shrink it below 2) and every probability is on or above the floor; flooring after rescaling would push the total past the cap
(`delphi.learning.dirichlet`, #120).

**Output:** a new KB version with status `CANDIDATE`, `change_summary` = "Learning run {id}:
{n} labelled subjects, {m} observations", and an attached **diff report**:

- per (source, hypothesis) row: old mean, new mean, KL(new ‖ old) in bits, observations added;
- the 20 rows that changed most;
- **held-out log loss**: the last 20% of labelled subjects by time are excluded from the update
  and scored. Score = mean −log P(h* | observations) under parent vs candidate, both using the
  stored prior components. Lower is better.

**Promotion:** manual, FDE_ENGINEER/ADMIN. CANDIDATE → ACTIVE directly is allowed for learning
runs; shadow is optional. Guard: promotion is blocked if the held-out log loss is worse than the
parent's by more than 0.02 nats, unless the promoter adds an override reason.

**Implementation (#120).** `delphi.learning.dirichlet` holds the update and the log loss;
`delphi.learning.run` the job (`RUN_LEARNING`, `POST /learning/runs`).

- **What a run reads.** The decided sessions and the cases of ACTIVE's lineage that stored their
  prior, have a completed observation, have a label other than `UNEXPLAINED` known by the run's
  time, and that no earlier run learned from or skipped under the current ACTIVE. The filters
  run in SQL, oldest first in keyset batches, up to
  `DELPHI_LEARNING_MAX_SUBJECTS` sessions and as many cases per run, so each run moves on through
  the backlog. Each subject takes its label by docs/05 §8's precedence among the labels known by
  then (a session's and a payment case's subject is the payment, an account review's the
  account).
- **What a run records.** Each observation the update counted goes in `learning_contributions`
  as (subject, source), so no later run reads that subject again. An observation the update skips
  (no row for the hypothesis, an unknown outcome) is not recorded as learned. A subject whose
  label names a hypothesis ACTIVE lacks neither trains nor takes a held-out place. A subject that
  taught nothing goes in `learning_skips` under the current ACTIVE, so later runs move on past it
  and read it again only once ACTIVE changes (a new typology, say). The held-out subjects are
  not recorded, so the next run learns from them.
- **Runs accumulate.** A run updates the **base**: the newest learning candidate still
  `CANDIDATE` or `SHADOW` whose parent is ACTIVE, or ACTIVE when there is none. So run 2 adds to run 1's
  learning, and promoting the newest candidate carries all of it. Every candidate's parent is
  ACTIVE, and the held-out loss compares it with ACTIVE.
- **Cases.** A payment case's evidence counts under the case and its session's probes under the
  session. A payment case is not scored in the hold-out: its belief opens from its session's
  posterior under another profile.
- **Nothing new.** A run with nothing new to learn stores its report and no version.
- **Safety.** A candidate that fails `validate_kb` fails the run and stores nothing. The run takes
  advisory lock 61 and its request lock 60 (doc 17), and bounds each statement
  (`statement_timeout`, `work_mem`, set after the run lock). A job stores at most one run
  (`learning_runs.job_id` is unique): a retried job returns the run it already stored.
  `learning_runs`, `learning_contributions` and `learning_skips` are migration 0026 (#120).

**Promotion (#120).** `POST /kb/versions/{id}/promote` takes a learning run's CANDIDATE straight
to ACTIVE (`delphi.learning.promotion`, `kb.lifecycle.activate_candidate`). The guard compares the
run's held-out log loss under the candidate with its parent's (ACTIVE when the run ran). It refuses
with `409 LEARNING_GUARD` unless the body has an `override_reason` in two cases:
- the candidate is worse by more than `DELPHI_LEARNING_PROMOTION_MAX_LOSS_INCREASE` (0.02 nats);
- the run scored no held-out subject: it held nothing out, or held out only payment cases, which
  are not scored, so both losses are null.

An increase of exactly the limit passes. The stale-parent rule applies (`KB_STALE_PARENT`) and is
checked first, under the lifecycle lock, so a stale candidate is refused as stale rather than
asked for a reason. Like every promotion, it is refused with `422 KB_VALIDATION_FAILED` when it
breaks docs/06 §11's open-mass sum. The audit entry records the run, both losses and the
override reason whenever one is given, needed or not (null when none is). A learning candidate put in shadow is promoted the usual way, on its shadow
evidence. Any other CANDIDATE still goes through shadow.

**Known limits.**
- **A later label is not re-learned.** A subject learned under a weak early label, such as the
  60-day no-complaint maturity label, keeps it: if a label of higher precedence arrives later,
  that subject is not learned again.
- **A late observation is not learned.** "Already learned" is checked per subject: once a
  subject has a contribution, an observation that arrives for it later is not read.
- **Rejected learning is dropped.** Rejecting the newest candidate drops its own observations;
  the next run builds on the newest candidate still pending.
- **Pending learning stops at a new ACTIVE.** When another version becomes ACTIVE (a typology
  promotion, say), the pending learning candidates no longer have ACTIVE as their parent. Their
  learning is not carried into the next run.
- **On `demo`, the candidate's held-out loss is higher (TD-16, #516).** The nightly check
  (`tests/integration/test_learning_on_demo.py`) seeds `demo`, has the worker's Guardian decide
  4,000 background draws, labels them by docs/14 §7's model and runs `RUN_LEARNING`. Every
  held-out subject is GENUINE, and learning sharpens KB v1's GENUINE rows (ESS 20) to the
  background traffic's outcome mix. The few genuine payments with a less common outcome (a
  CLEAN_UNKNOWN payee) then score worse, by more than the common ones gain. The candidate was
  about 0.002 nats worse, inside the promotion guard's 0.02. The check is `xfail(strict=True)`.

**Selection-bias note (shown in the diff report):** likelihoods are conditional on h, so the
probe-selection policy does not bias them. *Which* subjects get labels does depend on the
decisions taken. Label coverage on held decisions (§4) is what keeps that bias small.

## 3. Exploration logs and off-policy evaluation (OPE)

Every Guardian phase-B probe run logs `selected_by`, `propensity` and the exploration set `E`
(doc 06 §10; `probe_runs.exploration_set` since migration 0036, #319).

OPE scope: the **first active probe** of each session (a contextual-bandit view).

```
context x_i: the session state just before the first active probe (belief, eligible set)
action a_i: the probe chosen; propensity π0(a_i | x_i)
reward r_i: true_gain of that probe = log2 p'(h_true) − log2 p(h_true)   (labelled sessions only)
target policies π:
  deterministic: "greedy under candidate KB", "myopic VoI greedy", "OTP-first (if eligible) else greedy"
  stochastic:    "uniform over E"  (π(a|x) = 1/|E_i|)
w_i = π(a_i | x_i) / π0(a_i | x_i)
SNIPS estimate V̂(π) = Σ w_i r_i / Σ w_i
effective sample size = (Σ w_i)² / Σ w_i²
```

**Support.** π0 is positive only on the logged exploration set E_i. A deterministic target
whose choice lies outside E_i has no support in that session: the session gets w_i = 0 and
counts in `support_gap`. The report shows `support_coverage` = 1 − support_gap / n. If
coverage < 50%, or Σ w_i = 0, the estimate is shown as "unsupported by logged data" instead of a
number. "OTP-first" will often be unsupported, because OTP is rarely in E. The report says so
rather than hiding it.

The Learning page reports V̂ for the logged policy (on-policy mean) and for each target policy,
with ESS and a 95% bootstrap CI (1,000 resamples). An ESS < 30 is shown as "insufficient data".
The resamples, the ESS minimum and the 50% coverage minimum are settings
(`DELPHI_OPE_*`, doc 23 §4).

**Rows.** E_i is rebuilt from the logged candidates table as doc 06 §10 defines it (eligible,
net ≥ 0, tier ≤ tier(a*)), with tiers from the session's pinned KB. Sessions whose first active
probe has no propensity (no exploration configured) are left out. Only a first active probe run
that ended COMPLETED or TIMED_OUT counts: a TIMED_OUT run stores the belief unchanged, so its
reward is 0, while a PENDING or AWAITING_CUSTOMER run hasn't ended and an ERROR run observed
nothing.

The stored candidates' nets are rounded to the paise, so the rebuilt E_i and a* can differ from
the planner's: a net of −0.4 is stored as 0 and joins E, and 100.6 against 99.5 becomes a tie
that the tie-break may settle the other way. Each row is therefore checked against its own log,
with the session's pinned ε: a GREEDY row's action must be the rebuilt a*, and the logged
propensity must equal (1 − ε)·[a = a*] + ε / |E_i|. A row that disagrees is left out and counted
as `rebuild_mismatch` in the report, and so is a row whose rebuilt E is empty (a lower-tier net
rounded down to −1 becomes the rebuilt a* while the planner's own nets round to 0, #333). Runs
since migration 0036 store the planner's E (#319), and the report reads it as it is (#521): such
a row's propensity must be ε / |E| or 1 − ε + ε / |E|, or it counts as `rebuild_mismatch` too.
The rebuild is kept only for runs from before 0036.

**Where it runs (#521).** Each `RUN_LEARNING` builds the table in the worker and stores it in the
run's report (`ope`), so the bootstrap never runs inside a request; `GET /learning/ope` serves the
newest run's table. It reads the labelled, decided sessions' first active probes, newest first, at
most `DELPHI_LEARNING_MAX_SUBJECTS` of them. A session whose first active probe has no propensity,
hasn't ended COMPLETED or TIMED_OUT, or whose label the stored posterior lacks (or gives zero) is
counted as `left_out`, as is any other row that can't be evaluated (say, no eligible candidate
stored): one bad old row never fails the run's KB learning. The bootstrap is seeded from the
run's id, so a run's interval can be recomputed, and it resamples 50 at a time, so its memory is
50 × n whatever `DELPHI_OPE_BOOTSTRAP_RESAMPLES` says (the interval is the same as one draw's).
The table has the logged policy and the four targets: "greedy under candidate KB", "myopic VoI
greedy", "OTP-first (if eligible) else greedy" and "uniform over E".

**Greedy under candidate KB (#521).** The run re-plans each round's context with the KB it
learned (the candidate's content, or the base's when it learned nothing): the belief and the
eligible set the run logged, the payment's amount and the payer's vulnerability (as stored now),
and the budgets after the sources the log shows as already observed. The planner's greedy
choice, without exploration, is the target's, so a source the session couldn't run then is never
chosen. Where the candidate stops, or the context can't be re-planned (no payment or payer, or a
belief over other hypotheses), the target chooses STOP, which is outside E_i: no support in that
session. Identical contexts are planned once. `pending_targets` stays in the report, empty.

## 4. Label coverage (selective-labels fix)

```
label_coverage(held) = # sessions decided HOLD_FOR_REVIEW / PROTECTIVE_HOLD / DECLINE that have
                       a label known within 7 days ÷ # such sessions
```

Labels on held items come from `OUTREACH_CONFIRMED` and `INVESTIGATOR_DISPOSITION` (DELPHI
resolves holds), versus complaint-only labelling in the baselines. Reported per policy in the
evaluation (doc 22).

## 5. Probe yield drift ("coaching adaptation" detector)

For each source, daily mean `info_yield_bits` over completed observations. Alert
`PROBE_YIELD_DEGRADED` when the rolling 7-day mean < 0.7 × the rolling previous-28-day mean and
the 7-day count ≥ 30. Alerts appear on the Learning page and in the metrics endpoint
(`delphi_probe_yield_degraded{source}`). The FDE response (rotate variants, re-elicit) is manual.
The simulator can inject coaching adaptation (doc 14 §5.3), so the detector can be demonstrated.

**Implementation (#121).** `delphi.learning.drift` is pure: `daily_yields` gives the
`probe_yield_daily` rows, and `drift_alerts` raises `PROBE_YIELD_DEGRADED` per source and day.
- The 7-day and 28-day means are weighted by observations.
- The 28 days end where the 7 begin, and need at least `DELPHI_YIELD_MIN_BASELINE_COUNT` (30)
  observations, as the 7 days need `DELPHI_YIELD_MIN_RECENT_COUNT` (30).
- A day is a UTC calendar day (ADR-0014).
- The numbers are settings (`DELPHI_YIELD_*`, doc 23 §4).
- **Acceptance (#121, option (c)).** `tests/integration/test_yield_drift_coaching.py` feeds the
  detector a deterministic stream of DA spell-breaker answers from the frozen response model,
  each scored by its KB v1 update, with coaching (doc 14 §5.3) from day N:
  - with shift 1.0 over 7 days, the alert comes by day N + 7;
  - with the §5.3 default (shift 0.5 over 14 days), w is only 0.25 on day N + 7 and the 7-day
    mean is still about 0.9 of the baseline. The alert comes on day N + 15, the day after the
    ramp completes. "By day N + 7" therefore holds only for the faster ramp;
  - the yield falls only for sessions whose prior leans GENUINE. Where the prior already leans
    DA, a coached answer is a surprise, and the yield rises.

**The job and its readers (#356).**
- **Which observations count:** Guardian's COMPLETED `probe_runs`, passive and active, each
  under its `probe_key`. The Navigator's `evidence_records` don't count. They have other sources
  and another population; if needed, they get their own source keys later.
- **Which day:** the UTC calendar day of the run's `completed_at`, which the platform clock
  stamps (the sim clock in DEMO time mode). "Today" comes from the same clock, so coaching shows
  up within sim-days in DEMO.
- **`PROBE_YIELD_DAILY`** (daily, 00:15 IST, doc 04 §5.4) rebuilds two
  `recent_days + baseline_days` (35-day) windows of UTC days up to today, 70 days. That is the
  window `drift_alerts` reads for today, and the one before it, which holds the baselines of the
  window's earlier days. It replaces those `probe_yield_daily` rows in one transaction, so a
  re-run changes nothing and a deleted run leaves no row behind. It deletes the rows older than
  those 70 days too: nothing reads them, so the table holds at most one row per source and day
  of the range, and its reads by `day` stay small without an index (#406).
  - It reads the runs already aggregated by source and day in SQL: at most one row per source
    and day, however many runs a backlog holds.
  - One refresh runs at a time. It tries `PROBE_YIELD_LOCK_KEY` and, if another refresh holds
    it, returns `{"skipped": ...}` without waiting. After the lock, its statements are bounded by
    `statement_timeout` (30 s) and `work_mem` (16 MB), like the other recurring jobs' (#263).
  - Then, still holding the lock, it sets `delphi_probe_yield_degraded{source_key}` (doc 20) to
    1 for each source degraded today, and to 0 for the other sources with rows in today's
    window. So refreshes set the gauge in the order they write, and an earlier one can't
    overwrite a later one's. Each source's series is set in place and only the sources that are
    gone are removed, so a scrape never finds the series missing (#406).
  - The gauge is the worker process's own. When a worker starts, it sets it from the stored
    rows, under the same lock (a refresh holding the lock sets it itself), so a restart doesn't
    leave it empty until the next day's run (#406).
  - Runs completed after the day's refresh reach the rows at the next one: the Overview's alert
    reads the stored rows, so it lags the runs by up to a day.
- **Alerts are not stored.** `drift_alerts` recomputes them from the rows when they are read:
  - the Overview raises `PROBE_YIELD_DEGRADED` for the sources degraded today (doc 20 §4);
  - `GET /learning/probe-yield` (doc 16) returns the window's rows and every alert day in it.
    It evaluates each calendar day of the window, including a day with no completed runs,
    since that day's 7 days may still hold enough.
  A re-run or a demo reset can't leave a stale alert behind.
- **The demo reset** deletes the rows from its marker's UTC day on. In the same transaction it
  queues a `PROBE_YIELD_DAILY` run, which rebuilds the range from the runs the reset kept (a
  deleted day older than the range stays deleted, as the refresh would delete it anyway) and
  resets the gauge once the reset has committed. Before its table locks, the reset waits on
  `PROBE_YIELD_LOCK_KEY` (within its statement timeout): a refresh in flight finishes first, and
  none starts until the reset commits, so no refresh writes aggregates of runs the reset
  deleted. The queued run can only skip on a refresh that started after the commit, which reads
  the kept runs too.

## 6. Investigator trace analytics

Doc 09 §5 metrics are computed on page load (cached 60 s). The `RUN_LEARNING` job (#120) does
not compute them yet. Page load is `GET /learning/trace-analytics` (doc 16, #122): `trace_analytics` in the
Navigator's facade, which owns the trace tables, cached per api process. One refresh runs at a
time per process, whatever its window. A request that finds no fresh view waits for the refresh
in progress in the event loop, holding neither a worker thread nor a database connection. It
takes the view for its window as soon as a refresh has cached one, checked on each attempt at the
lock (#358), or else runs the next refresh. After `DELPHI_TRACE_ANALYTICS_WAIT_S` (10 s) it gets
429 `RATE_LIMITED` with `Retry-After`. Refreshes run on one dedicated thread, which releases the
refresh lock when the refresh ends, even if its client has gone; a refresh cancelled before it
starts releases the lock too. Each of a refresh's statements is cut off after
`DELPHI_TRACE_ANALYTICS_STATEMENT_TIMEOUT_MS` (5000) and sorts in at most 16 MB of `work_mem`. A
refresh that fails (cut off, or the database away) serves the window's last view, with its own
`as_of`, and keeps it another 60 s from the failure, so the next attempt waits that long; with no view yet, the
request fails (#358). The window is any of 1 to 365 days and the cache is per window, so a viewer
cycling the window refreshes on each request: one refresh at a time per process, each statement
cut off, is what bounds that. A figure that is not a finite number (a source whose
`expected_minutes` is near zero) is null (#358). So the analytics can't tie up the workers or the connections
that sign-in and cases need. The timeout bounds each statement, not the whole refresh: the
uncertainty figure streams the window's requested evidence records 500 at a time, so its time
grows with the number of records in the window (up to 365 days). A refresh reads one snapshot (a
read-only REPEATABLE READ transaction), so its figures always agree with each other.
**Imitation learning from traces is out of scope** for the PoC (doc 01 §4). The traces are
stored in a form that supports it later (ordered events with the shown ranks).
