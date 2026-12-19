# 22 — Evaluation: baselines, metrics, protocol

Research §11 and §12 ("results table"). Module `delphi.evaluation`. This produces demo story S-5
and the numbers for the pitch.

## 1. Protocol

1. Generate the `eval` profile (seed 7): 20,000 customers, 150 days of history under the legacy
   policy, and a 30-day evaluation stream. The dataset is held in memory while it is generated
   and written, with a peak budget of < 4.5 GiB for generation (measured 3.77 GiB RSS, #58).
   The history keeps no `ledger_entries`: they are derived from its payments, in order, when
   they're read (`delphi.sim.history.HistoryLedger`, #302), which cut generation's peak
   committed memory by about 15% at 2,000 customers. The whole run has no fixed budget: it must
   fit the machine it runs on with `DELPHI_EVAL_WORKERS` workers (the notes below). Neither fits
   the home server (doc 23 §4), where `DELPHI_DATASET_PROFILES` excludes `eval`: evaluation
   runs on a laptop or in CI.
2. Train sensing on the history labels observed at day 150, over the matured window (doc 13 §4).
3. Replay the **identical** evaluation stream through each policy with a `VirtualClock`
   (discrete events, no waiting). Each policy gets its own copy of the bank state, because
   decisions change balances and downstream behaviour.
4. Customers answer probes from the response models (doc 14 §5), with RNG streams keyed by
   (payment id, probe key), so the same customer gives the same answer to the same probe under
   every policy (common random numbers, which reduces variance).
5. Held items go to a simulated investigation queue (§3).
6. Labels arrive according to doc 14 §7.
7. Compute the metrics (§4) from `sim_truth` (evaluation is allowed to read it), with 95%
   cluster-bootstrap CIs, resampling **customers** 1,000 times.
8. Persist to `evaluations.metrics`. Render the report page and export
   `docs/reports/evaluation-<profile>-<date>.md` (committed by the owner).

Runtime target: ≤ 40 minutes for `eval` on a 4-core Kaggle CPU notebook, with
`DELPHI_EVAL_WORKERS` at its default; ≤ 2 minutes for `test`. Kaggle is where `eval` is measured:
it doesn't fit the home server's memory (step 1), nor a standard GitHub runner's 16 GiB, so the
nightly skips `test_eval_runs_within_the_budget` there (#492) and the time comes from the Kaggle
run.
Engine work is parallelised with `multiprocessing` (4 workers). Results must not depend on the
number of workers (per-customer RNG streams). The harness splits the work **by policy**
(`delphi.evaluation.harness.run_policies`, #123), not by customer: within one policy, customers
share the bank (payees receive from many customers, balances move), so splitting a policy's
stream would change what it sees. Five policies on 4 workers. The pool's initializer hands each
worker the dataset and the trained sensing: inherited under `fork` (Linux, macOS), pickled under
`spawn` where `fork` does not exist (Windows). Both give the same outcomes. CPython's reference
counts still copy the pages a forked worker reads. Steps 5–7 (queue, labels, Chase rows, metrics)
run per policy in the parent as soon as that policy's replay ends, one policy at a time
(`delphi.evaluation.harness.run_and_finish`, #302), each with an evidence oracle over its own
holds. So the fast policies' steps run while DELPHI is still replaying. They run in the parent,
not the workers, because building each policy's index and Chase ledger in its worker, next to
the replay's pages, added about 8 GiB to the `eval` peak. A hold's evidence and outreach answer
depend only on that hold, so the results are those of one oracle over every policy's holds,
worked after all the replays. What every oracle reads alike, the reference window's transfers and
the devices' fingerprints (`evidence.ReferenceWindow`), is built once per run, not per policy
(#302).

**Measured (#261, 4 cores, 15 GiB).** RSS and PSS are summed over the parent and its workers,
sampled every 0.2 s during the replay.

| Profile, workers | Generate | Train sensing, score the stream | Replay | Peak RSS (PSS) in the replay |
|---|---|---|---|---|
| `test`, 1 | 1 s | 2 s | 1 s | 0.25 GiB (0.24) |
| `test`, 4 | 1 s | 2 s | < 1 s | 1.04 GiB (0.36) |
| `eval`, 1 | 537 s | 652 s | 1,739 s | 6.13 GiB (6.12) |
| `eval`, 4 | | | not run here | see below |

**Measured (#302, a Kaggle CPU notebook: 4 cores, 31 GiB).** PSS summed over the parent and its
workers, sampled every second; `eval` on 4 workers. Kaggle's cores are slower than the server's
(generation 914 s here against 537 s above, about 1.6×).

| Code | Generate | Train sensing, score the stream | Replay | Total | Peak PSS (stage) |
|---|---|---|---|---|---|
| `main` before #302 | 841 s | 958 s | 1,350 s | 57 min | 25.29 GiB (replay) |
| + `gc.freeze` before the fork | 899 s | 1,051 s | 1,562 s | 64 min | 19.57 GiB (replay) |
| + one shared `ReplayBase` | 914 s | 1,023 s | 1,479 s | 63 min | 18.80 GiB (replay) |
| `9c41d6c`, after #302's later PRs | 593 s | 549 s | 1,098 s | 37.7 min | 20.41 GiB (replay) |
| + the derived ledger, the id pass (#485, #486) | 561 s | 512 s | 1,244 s | 39.2 min | 18.87 GiB (replay) |
| + a shared reference window and OTP draws (#487) | 633 s | 570 s | 1,094 s | 39.8 min | 18.98 GiB (replay) |

In the first three rows training peaks at 9.24 GiB and generation at 4.64 GiB; in the last two,
8.16 GiB and 4.08 GiB. The last three ran on current Kaggle machines, sampled every 0.5 s, and
their times vary by about 10% between machines: #487 doesn't touch generation or training, yet
they took 72 s and 58 s longer in its row. The replay's workers still
grow while they run (about 12 GiB at the start to 18.6 at the end): each touches the per-payment
objects it reads (the stream items, the sensing inputs) and keeps its own outcomes, and touching
an inherited object copies its page.

- **Training peaks higher than the replay.** An earlier `eval` run peaked at 9.17 GiB during
  training (the in-memory bank frames, built from the dataset's records); the parent is back to
  6.13 GiB when the replay starts.
- **4 workers on `eval`** need about 19 GiB (the #302 table), not the 9 GiB once estimated from
  `test`: a forked worker copies most of what it reads. Before the replay forks, the parent
  freezes its objects (`gc.freeze`) and builds one `ReplayBase` (stream, truth, events and the
  bank's history) that every policy's bank forks from, so the workers no longer walk the history.
  It also holds each stream payment's OTP draw, the same for every policy, so no replay draws
  it again (#302). At a tenth of `eval` the draws take 1.5 MiB, and the reference window 7.6 MiB.
- **The runtime target is met:** `eval` took 37.7, 39.2 and 39.8 minutes in the last three runs,
  against ≤ 40 (#302). The stages are now spread evenly: about 10 minutes for generation and 9
  for training, both on one core before the replay starts, and 18 for the replays. Going under
  30 minutes would take a redesign, either overlapping training with the replays or changing the
  planner's memo, and the memo would change the numbers; the owner judged a runtime target not
  worth that. The 4.5 GiB budget in step 1 is the generation's, met at 4.08 GiB PSS once the
  ledger was derived (#485). Times are judged on Kaggle's 4 cores; the owner measures them.
- **Where evaluation runs.** The cluster's worker pod is limited to 1536Mi
  (`deploy/k8s/base/worker.yaml`), so an `eval` run never runs in it: it runs off-cluster or as its
  own Job sized for it (about 20 GiB for `eval` on 4 workers, #302). `DELPHI_EVAL_WORKERS` (default 4) sets the
  worker count; 1 trades time for memory.

Before batching, scoring the stream row by row took about 106 minutes.

**Running it (#124).** `delphi evaluate --profile eval` runs steps 1–7 in memory and writes
`docs/reports/evaluation-<profile>-<date>.md` (`delphi.evaluation.pipeline`), so a `test` run
never overwrites an `eval` report. It checks that it can write there before it starts (creating
the directory, or refusing with exit 2), and the report replaces any earlier one only once it is
written in full. It uses no database. The replay's seed is
`evaluation/config.yaml`'s `replay_seed` (7, as the `eval` profile's; `--seed` overrides it), and
the report's commit is `--git-sha`, else `DELPHI_VERSION`; an `eval` run refuses to start without
one, since its report is committed (a `test` run says `unknown`). Not measured
yet, and the report says why: due-diligence completeness (the replay opens no cases, so there is
no DD pack to check, docs/09 §7). The Chase rows are measured since #124's Chase part (§4). A relative target met on the point
estimates whose CIs do not separate from the baseline's is called not conclusive, and the
resolution target says when B1's median is unbounded, which makes it easy to meet.
`--workers` (default `DELPHI_EVAL_WORKERS`, 4) sets the replay's worker processes, and 1 uses the
least memory. `--profile test` runs in seconds, for checking the pipeline.

**Step 8 (#125).** `POST /evaluations` queues `RUN_EVALUATION` on a profile
(`delphi.evaluation.jobs`). As in step 1, the job generates the profile's dataset in memory (it
never touches the bank, so it runs on any deployment whatever dataset the bank holds), runs the
pipeline under KB v1 from the database, and stores one `evaluations` row: the profile and its
seed, the policies, the replay's seed, every policy's metrics with their CIs, and the markdown
report. A run fails rather than retries: it is deterministic. The job replays in the worker's
own process: the worker has several threads, and forking replay workers from it could copy a
lock another thread holds. `delphi evaluate` uses `DELPHI_EVAL_WORKERS`. `POST /evaluations` refuses a
profile outside `DELPHI_DATASET_PROFILES`, so the home server, which leaves `eval` out for its
memory (doc 23 §4), runs only `test`.
- **Retry (#341).** `POST /jobs/{id}/retry` on a FAILED `RUN_EVALUATION` takes the same lock (58)
  and passes the same checks as `POST /evaluations`, with the run's own params: 422 for a profile
  outside `DELPHI_DATASET_PROFILES` (or a policy this release does not know), 409
  `JOB_ALREADY_RUNNING` while another evaluation is queued or running.
- **Liveness during a long run (#341).** The replay runs synchronously in a worker slot, so the
  slot's loop cannot beat while it runs. The job's lease thread beats for the slot until the job
  returns (doc 04 §5.4), so `/health` stays 200 and the liveness probe does not restart the
  worker in the middle of an `eval` run (a restart would fail it: it has one attempt).
- **Across a rollback (#341).** A run queued before a rollback is claimed by the older worker.
  The job checks its params against what the running release knows before it generates
  anything: an unknown or missing param, a policy or profile it does not know, or a profile
  outside this deployment's `DELPHI_DATASET_PROFILES` fails the job at once, with the reasons
  and the release's git SHA in its `error`. It does not run something other than what was
  asked. Retry it once the release that queued it is back. Only releases from #341 on check
  this: a rollback to an older release runs the job with what that release understands.
- **Labels.** The label coverage the report states is over held payments (docs/12 §4), and a held
  payment's labels are those its case gives when it is disposed (§3). The simulator's later
  labels (doc 14 §7, complaints about executed payments) enter no reported metric, so the run
  uses only the queue's labels.

**Implementation (#123).**
- **Stream** (`delphi.evaluation.stream`): the window's sessions in initiation order (ties by
  payment id), each with its session telemetry. Every customer draw comes from
  `keyed_rng(seed, "eval", payment_id, what…)`, including "would the OTP pass"
  (`otp_would_pass`, the same draw for B2, DELPHI and the coercion-catch metric).
- **Replay** (`delphi.evaluation.replay`): a discrete-event loop over the stream's payments and
  the window's scheduled transfers (salaries, mule forwarding), in time order. Its `VirtualClock`
  keeps the replay's time; a policy reads the time from the view's `initiated_at`.
  - Mule forwarding covers only the transfers already scheduled when the history ends. A payment
    a policy releases into a mule account in the window starts no new forwarding.
  - The registry listings are fixed when the dataset is generated, whatever each policy decides:
    a hold does not delay a listing, and a release does not bring one forward.
  - A transfer at the same instant as a payment is booked first.
  - Each policy has its own `BankState`, starting from the history's end: balances, pairs already
    paid, saved payees, devices first seen and registry listings.
  - A policy is shown a `PolicyView` of bank-visible fields only, and returns its decision.
  - A release executes when the payer can fund it. An unfunded release moves no money but still
    counts as not stopped.
  - A hold is HELD from the decision time until the queue (§3, #124) settles it. A hold the
    queue releases executes at its `resolved_at`, if its payer can fund it then, as the
    policy's ledger books it (§4). The replay learns the releases from the queue, so they are
    handed back to it (`replay(…, releases=…)`): a release executes only if that run held the
    payment too, ordered among same-instant payments by its place in the stream.
- **Output:** one `PaymentOutcome` per stream payment (`delphi.evaluation.outcomes`).
- **Sensing** (`delphi.evaluation.sensing`, step 2): the prior and anomaly models are trained
  in memory through `TRAIN_SENSING`'s own `prior_data` core.
  - Labels: the history's labels due by its end, mapped as delivered (doc 14 §7).
  - Frames: the dataset's rows (`sensing.offline.frames_from_records`).
  - Every stream payment is scored once, as of its initiation; the scores are the same for every
    policy. There is no mule scorer, so MULE is KB-only (doc 06 §11).
- **Asking the customer:** a policy asks through the replay's `ask(probe)`. The outcome comes from
  the payment's own stream, `customer_rng(seed, payment, probe)`, so an OTP asked by B2 is the
  same draw as `otp_would_pass`.
- **B2:** `r = 1 − p0(GENUINE)` from the Guardian's `session_prior`, with `score_policy`'s bands.
  The OTP band records one OTP_STEP_UP probe (friction = the KB source's cost).
- **DELPHI** (`delphi.evaluation.delphi_policy`) runs the Guardian's own `run_session` (doc 08
  §2). The prior comes from the harness's sensing outputs.
  - **Passive probes:** classified by the live classifiers from the view's bank-visible facts:
    telemetry, device, registry, the payee's earlier released or executed payments, and the payee's
    phone FRI category. The mule score is doc 13 §6's fallback (`features.mule_score_fallback`).
    As in the live service, a probe the planner finds statically ineligible (CALL_STATUS without
    its consent) does not run and leaves no record, and a payment with no known device gets no
    DEVICE_POSTURE update (the live adapter fails).
  - **Active probes:** answered through `ask`.
  - **Guardrails:** channel, call-status consent, servable questions (customer's language or
    English), and the fairness cap counted per run, over the service's 30-day window. A
    `Delphi` instance replays one run.
  - **Variants:** `DELPHI-myopic` plans with lookahead depth 1; `DELPHI-no-active` stops after
    the passive probes.
  - **Probe records:** passive friction is 0, active friction is the source's cost, and the yield
    is the KL in bits.

## 2. Policies

| ID | Name | Rule |
|---|---|---|
| **B1** | Static rules (legacy) | DECLINE if the payee is LISTED_SUSPECT. HOLD (→ investigation) if amount ≥ ₹50,000 and the payee is new; or the device is new and amount ≥ ₹10,000; or channel `UPI_COLLECT_APPROVAL` and amount ≥ ₹25,000. Else RELEASE |
| **B2** | Score + fixed friction | r = 1 − p0(GENUINE) from the same sensing prior. r < 0.20 → RELEASE; 0.20 ≤ r < 0.60 → OTP_STEP_UP, then RELEASE if PASSED, else HOLD; r ≥ 0.60 → HOLD |
| **DELPHI** | This system | KB v1 (fixed during the run; no learning promotion inside the run, so the comparison stays fair) |
| DELPHI-myopic (ablation) | Myopic VoI selection (k = 1), in the Guardian and in the investigation of its holds | Shows why lookahead matters (ADR-0005) |
| DELPHI-no-active (ablation) | Passive probes only | Shows the value of active probes |

Wherever this table says HOLD, the decision recorded is `HOLD_FOR_REVIEW`. B1's DECLINE is
recorded as `DECLINE`. B1's thresholds are `legacy_policy` and B2's are `score_policy` in
`sim/config/generator.yaml`; both rules live in `delphi.sim.legacy_policy`, which the Guardian
monitor (doc 08 §6) and the harness use alike.

## 3. Simulated investigation queue (same capacity for every policy)

- 2 investigators × 8 h/day (09:00–17:00 IST), FIFO for B1/B2; DELPHI orders by
  `sla_due_at`, then expected loss.
- B1/B2 handling: a fixed checklist of all 9 evidence items (Σ 13.5 min) + 3 min to dispose.
  The outcomes are computed the same way, and the disposition is the Bayes decision under KB v1
  with all evidence (an idealised investigator).
- DELPHI handling: follow the top-ranked evidence until the planner says STOP, + 3 min to
  dispose. Accept the recommendation with probability 0.95, otherwise take the other decision
  (models human disagreement).
- `CUSTOMER_OUTREACH_CALL` answers come from the response model. They yield `OUTREACH_CONFIRMED`
  labels in every policy that runs it.

How the queue is run (`delphi.evaluation.queue`, #124). These settle gaps above; the numbers are
in `evaluation/config.yaml`:

- **What enters the queue:** HOLD_FOR_REVIEW and PROTECTIVE_HOLD, at the decision time. A
  DECLINE is final.
- **Working time:** a case runs only on shift. Work left at 17:00 continues at 09:00 the next day.
- **DELPHI's order:**
  - first `sla_due_at`: the hold time plus `case_sla` (protective 30 min, standard 240 min);
  - then the larger expected loss: the case's Bayes risk at the hold under `CASE_PAYMENT_HOLD`;
  - then FIFO.
  In the COERCION protocol the outreach call comes first, as the console pins it (doc 09 §2).
- **Where cases start, and where evidence comes from:**
  - every case opens with the posterior the harness hands it: the session's final posterior for
    DELPHI, the sensing prior for B1/B2;
  - evidence outcomes come from the harness's bank and response models, so they are the same
    under every policy (common random numbers).
  - **which bank** (`delphi.evaluation.evidence`, #124): each policy has its own bank, and what
    a policy stops changes what its bank later shows. Evidence is therefore read from one
    **reference bank**: the history, then the window as it runs when nothing is stopped (every
    stream payment executes when it is initiated, every scheduled transfer when it falls due,
    if its payer can fund it). The facts are the docs/09 §4 ones, counted as of the payment's
    initiation and classified by the same rules as the live adapters. A held payment's own
    credit is left out of its evidence. Caveat: in the reference bank a fraud's earlier
    payments went through, and that cuts both ways for the policy that stops more. A later
    payment of the same fraud can show a prior relationship (`PAYEE_RELATIONSHIP`) that a
    policy which stopped the earlier ones would not see, which counts against that policy. But
    the mule's account shows the earlier credits and their forwarding (`INBOUND_FAN_IN`,
    `PASS_THROUGH_DWELL`, `DEVICE_SHARING`), which a policy that stopped them would not see in
    its own bank either, and that evidence exposes the mule, which counts for it. The net
    direction is mixed, and the report says so;
  - `CUSTOMER_OUTREACH_CALL` is drawn from the response model on the payment's own stream.
- **The investigator's decision:** DELPHI's investigator overrules the recommendation from the
  payment's own stream, `keyed_rng(seed, "eval", payment_id, "investigator")`.
- **Outcomes:**
  - a RELEASE disposition executes the payment at `resolved_at`: it debits the payer then, if
    the payer can fund it, in the policy's replay and in its ledger alike (#124);
  - CONFIRM_FRAUD declines it;
  - a case not finished when the run ends stays HELD and unresolved.
- **Releases and the replay** (#124): the queue runs after a policy's replay, but a released
  hold's debit changes the payer's money from `resolved_at` on, and so what the replay meets
  later. How that is closed, from the options:
  - *the queue inside the replay* (each case worked as the replay reaches it): exact, but the
    evidence oracle would move into the replay workers, which #302 moved out for memory;
  - *replaying to a fixed point* (chosen): the releases are handed back to the replay, and the
    queue run again, until a replay with releases R gives a queue that releases R. Only a
    policy whose decisions read the bank's money (`Policy.reads_money`: B1, through the pairs
    already paid) can decide differently, so only it is replayed again, in the parent
    (`pipeline.settle_to_fixed_point`). B2 and DELPHI read neither a balance nor the pairs
    paid, so their first replay is final, and their ledger books the releases. More than
    `max_replay_passes` (`evaluation/config.yaml`) passes is an error, not a result;
  - *one feedback pass*: cheaper, but its decisions would not match its releases.

  Then a payer with a released hold and a later payment the balance can no longer fund is short
  in the replay and in the ledger alike.

  **A known gap, kept (#472).** A released hold adds nothing to the payee's earlier payments in
  later views (`payee_earlier_payments`, `payee_earlier_customers`), though the live adapter
  counts a RELEASED payment. Only DELPHI's BENEFICIARY_INTEL reads them. Counting them could only
  move a payee from `CLEAN_UNKNOWN` to `CLEAN_KNOWN_ENTITY`, and a cleaner payee only makes DELPHI
  more permissive. So the gap errs on the careful side: it never releases a payment that counting
  them would hold.

  Its size was measured on `eval`'s settings at 4,000 customers, on 5e94f26 (after #469). Each
  decision's payee history was recounted as the live adapter counts it: a released hold counts
  once its case released it, at its initiation time, and its payer counts once.
  - Of DELPHI's 85,091 decisions, 1,298 (1.5%) came after a released hold to the same payee.
  - On 2 of those (0.002% of all decisions), BENEFICIARY_INTEL's outcome would change.
  - Both were RELEASE decisions on `GENUINE_ROUTINE` payments, so no hold, decline or fraud
    outcome moves. At most, DELPHI is slightly more careful on a payment it releases anyway.

  The script is on #472. Closing the gap (option 1) means counting released holds in the
  replay's `paid_into` and setting `Delphi.reads_money`, which runs DELPHI's long replay to a
  fixed point too. That is the fix if the probe ever reads anything a payee's inflow can make
  less clean.
- **Labels:** every disposition gives an `INVESTIGATOR_DISPOSITION` label, and a coercion or
  denial answer gives an `OUTREACH_CONFIRMED` label. Both are known when the case is disposed,
  in every policy: the baselines' coverage is limited by their backlog.

## 4. Metrics (definitions are normative)

Let F be the fraud payments in the eval stream (sim truth; the `UPI_COLLECT_REFUND` scenario,
ground truth `APP_COLLECT_REFUND`, counts as fraud), G the genuine ones. "Stopped" = final payment status ≠ EXECUTED.

| Metric | Definition |
|---|---|
| Fraud ₹ prevented | Σ amount over F that were stopped |
| Fraud recall (count / ₹) | stopped F ÷ F (by count and by ₹) |
| **Coercion catch rate** | stopped ÷ total over APP_DIGITAL_ARREST + APP_INVESTMENT payments **whose OTP would pass** (determined from the response model, per payment) |
| **Genuine-hold rate** | G with any hold/decline ÷ G |
| Genuine-hold rate (vulnerable) | the same, restricted to vulnerable customers (fairness) |
| **Median hold resolution time** | median over held payments of (final disposition time − hold time). Guardian in-session resolution counts as 0 holds |
| p90 hold resolution time | |
| Friction cost per fraud ₹ prevented | Σ probe friction costs (₹, doc 07 §7) over all payments ÷ fraud ₹ prevented |
| Active probes per genuine payment | mean count |
| **Label coverage (held)** | doc 12 §4, within 7 days |
| **Information yield per probe** | mean info_yield_bits per probe key (DELPHI only) |
| **Uncertainty reduced per investigator minute** | Σ entropy reduction from evidence ÷ Σ evidence minutes |
| Due-diligence completeness | share of DELPHI decisions with `dd_pack_complete` |
| Golden-hour recovery ratio, tracing delay | Chase run on every *executed* fraud with a complaint, with automatic approval of recommended liens after 2 sim-minutes (DELPHI) vs a manual baseline: liens on first-hop accounts only, for the full reported amount, after 30 sim-minutes |
| Wrongful liens | liens on accounts with `is_mule = false` |
| Typology attribution accuracy | argmax hypothesis = true hypothesis, among stopped F (KB v1 hypotheses only) |

How the definitions are computed (`delphi.evaluation.metrics`, #124). These settle gaps the table
leaves open; they don't change any definition:

- **F and G.** F is every payment whose scenario enacts a hypothesis other than GENUINE (doc 14
  §4). G is the rest. "Any hold/decline" means any decision but RELEASE.
- **Held payments** (resolution time) are the ones that entered the investigation queue (§3).
  A hold the run ends on is still unresolved, so it counts as +∞: the conservative reading.
  Medians and percentiles use the inverted CDF (no interpolation), which stays defined with +∞.
- **An empty denominator** makes the metric undefined (shown as "n/a"), never 0.
- **DD completeness** counts only the decisions that build a DD pack (DELPHI's).
- **CIs:** each replicate draws customers with replacement, and a customer drawn k times weighs
  each of their payments k. The point estimate uses weight 1. The 95% interval is the
  inverted-CDF 2.5th and 97.5th percentile of the replicates. Every policy uses the same
  bootstrap seed, so replicate b resamples the same customers under each policy. The replicate
  count, level and seed are in `evaluation/config.yaml`.

How Chase is run for the Chase rows (`delphi.evaluation.chase`, #124). Every chased complaint is
chased twice on the policy's own ledger, in memory, with `delphi.chase`'s tracer, scorer and
per-operation metrics (docs/10 §3, §4, §6):

- **DELPHI's Chase:** at the report + `approve_after_minutes`, the trace as of
  `now − visibility_lag` (the `eval` lag), reading as the live loader does: only entries strictly
  before that time, and only a source executed before it (a payment executed at or after
  `reported_at + approve_after_minutes − visibility_lag` is not traced, so no lien); the dwell
  window ends there too. Then the
  candidates are scored and ranked, and the recommended
  ones approved, best first, up to `max_liens_per_round`: the default selection (docs/10 §5),
  approved once. Re-traces approve nothing more: an investigator approves each round, and
  docs/22 automates only the first. Each lien is `min(T_now, headroom)` at approval.
- **The manual baseline:** at the report + `manual_after_minutes`, one lien on the first-hop
  account for the full reported amount, capped at the account's headroom, since no lien holds
  more than the account has (docs/10 §5 step 3, FR-CHS-05).
- **Placing the liens** is the bank's, the same for both: a home-bank account's lien is placed
  at approval; any other waits for its CFCFRMS ticket, placed at acknowledgement for
  min(approved, headroom then), or never if the ticket expires (`ticket_expiry_min`). The ack
  latency is the simulator's (docs/14 §9), drawn per complaint and account, so both regimes
  meet the same latency on the same account. A lien placed for 0 fails.
- **The headroom** is the balance less the account's active liens (placed, or waiting on a
  ticket) from every earlier chase in the same regime, in time order. The ledger is the
  policy's run and stays fixed: a lien does not hold back the later transfers it would stop in
  the live bank, so a later lien can find less headroom than live. That counts against both
  regimes alike.
- **p_mule:** the harness has no mule scorer (as for the Guardian's passive probes), so every
  candidate is ranked with the docs/13 §6 `mule_score_fallback`, as the live Chase ranks an
  account the sweep has not scored yet. The dwell time is read as the live candidates read it:
  the last 30 days up to the visible end, at most the latest 1,000 entries.
- **Per complaint**, the golden-hour recovery and the tracing delay are docs/10 §6's; a chase
  that places no lien has a tracing delay of +∞ (the conservative reading, as for unresolved
  holds). A wrongful lien is a placed lien on an account with `is_mule = false`.
- **The policy's ledger** is its window as its money moved: from the history's balances, every
  stream payment the policy executed, when it executed (at the decision, or when its case
  released it, §3), and every scheduled transfer when due, if its payer can fund it. The dwell
  time also reads the history's last 30 days.
- **Which complaints:** every fraud (F) whose money moved under the policy and whose victim
  reports it, at the time docs/14 §7 draws: the report and delay draws on the payment's own
  stream, as the generator draws them, from when the money moved. So the same fraud, executed
  under two policies, is reported at the same delay under both. A report whose golden hour ends
  after the run is left out, under both regimes.
- **The rows**, each for DELPHI's Chase and for the manual baseline, every policy's column on
  that policy's own executed frauds: the golden-hour recovery ratio is Σ recovered in the golden
  hour ÷ Σ reported loss over the chased complaints; the tracing delay is their median
  (inverted CDF, with +∞); wrongful liens is the count. Each complaint weighs as its victim
  customer does in the bootstrap. No complaint leaves the ratio and the median undefined.
- **The §5 target** compares, in the DELPHI policy's column, its Chase with the manual baseline:
  the same complaints, so the comparison is paired. Met when the Chase's ratio is at least the
  multiple of the manual one and above 0 (nothing recovered by either is no multiple). When the
  Chase's lower CI end is below the multiple of the manual's upper end, the result is called
  not conclusive.

## 5. Pre-registered targets (DELPHI vs best baseline)

| Target | Threshold |
|---|---|
| Genuine-hold rate | ≥ 50% lower than B1, at fraud ₹ prevented ≥ B1 |
| Coercion catch rate | ≥ 2× B2 |
| Median hold resolution time | ≤ 1/10 of B1 |
| Label coverage (held) | ≥ 80% (vs B1 expected ≤ 30%) |
| Golden-hour recovery ratio | ≥ 2× the manual baseline |
| Due-diligence completeness | 100% |

Targets are hypotheses, not guarantees. The report MUST show the actual values, CIs, and a plain
statement for every target that is missed. KB v1 numbers MUST NOT be tuned on the evaluation
stream. Tuning is only allowed on a separate `eval` seed (8), and every change must be logged.

## 6. Report layout (`/evaluation` and the markdown export)

1. Headline results table: rows = metrics, columns = B1, B2, DELPHI (value [95% CI]); the
   ablations in a secondary table.
2. Charts: genuine-hold rate vs fraud recall (one point per policy), hold resolution time
   distribution, information yield per probe (bar), label coverage. The resolution time is
   shown by its median and p90 per policy (the stored §4 metrics); a policy whose quantile is
   ∞ (holds never resolved) gets no bar and is named under the chart. Every chart sits next to
   a table with the same figures (docs/18, accessibility).
3. Caveats box: synthetic data; oversampled fraud; the response models are perturbations of KB
   v1 (so the KB is "roughly right" by construction, and a real deployment must elicit); naive
   Bayes assumption.
4. Reproducibility block: dataset id, generator version, seeds, KB version + hash, git SHA. The
   page shows the profile and the seeds; the full block is in the markdown export, which the
   page downloads (#125).

## 7. Live KPIs (`GET /metrics/summary`, Overview page)

The same definitions computed over live demo data where truth is not available: decisions by
type, median Guardian session duration, hold resolution time, active probes per session,
information yield per probe, open cases and SLA breaches, label coverage (observed labels),
golden-hour ratio of the last chase, DD-pack completeness.

**The last chase (#527)** is the one started last, open or closed, whatever the window. While its
golden hour is running, the ratio is what has been recovered so far (docs/10 §6), and the Overview
says so (`golden_hour_running`). With no chase, the ratio is null.
