# 08 — Guardian loop (payment time)

Research §9.3–9.4. Module `delphi.guardian`. Decision profile `GUARDIAN_PAYMENT`.

## 1. Entry points

1. **Mock phone** (demo): `POST /api/v1/guardian/sessions` with a payment initiated by a
   persona. The response streams to the phone and to the Guardian monitor over SSE.
2. **Simulation / autoplay**: the worker submits live-window payments through the same
   application service, with `SimCustomerChannel` answering probes from response models.
3. **Evaluation harness**: calls the same application service with a `VirtualClock` and in-memory
   repositories (doc 22). The harness uses the same code path; there is no second implementation.

## 2. Procedure

```
1  create session (status CREATED); pin the ACTIVE kb_version (and SHADOW, if any, for shadow eval)
2  prior ← sensing.prior(payment)                       # doc 13; persist p_model, q, u, w
3  if fast_path(prior, amount, q): decide RELEASE (terminal_reason FAST_PATH); go to 9
4  status PASSIVE_PROBING: run all eligible passive probes in parallel
     each: adapter.fetch(payment) with timeout 300 ms → classify → outcome
     on timeout or error: ProbeRun ERROR, no update
     apply updates in KB source order; persist each ProbeRun with posterior before/after
5  status PLANNING: result ← engine.plan_next(state, kb, rng)       # doc 06 §6, §10
     persist the candidates table on the next ProbeRun (or on the session if STOP)
6  if STOP: decide d*(posterior) (terminal_reason STOP or BUDGET_EXHAUSTED); go to 9
7  status AWAITING_CUSTOMER: send the probe to the CustomerChannel
     (question variant chosen per doc 07 §9, rendered in the customer's language)
     wait for the response, up to active_probe_response_timeout_s (60 s, not time-scaled);
     for COOLING_OFF the wait is cooling_off_window_s × time scale + cooling_off_extra_timeout_s,
     and that window does not count towards session_max_duration_s
       response → classify → update → go to 5
       timeout  → step-ups: outcome FAILED_OR_ABANDONED; others: ProbeRun TIMED_OUT, no update → go to 5
       customer cancels → status CANCELLED_BY_CUSTOMER; payment CANCELLED; go to 10
8  if session age > session_max_duration_s at any point: decide d*(posterior), terminal_reason SESSION_TIMEOUT
9  apply the decision: payment status; on HOLD_FOR_REVIEW / PROTECTIVE_HOLD → navigator.open_case(...)
     on PROTECTIVE_HOLD → the phone shows the scam-education screen (§7)
     if terminal P(UNEXPLAINED) ≥ 0.35 → enqueue for the Scout (flag session.unexplained = true)
10 shadow evaluation (if a SHADOW KB exists): doc 11 §5
11 write audit entries; emit SSE events; the DD pack is available
```

Steps 4–9 run as one asyncio task per session, in the process that owns it (the api for the mock
phone, the worker for simulated customers; doc 04 §5.1). After every step the session
row and its probe runs are committed.

**Runner** (`delphi.guardian.runner.SessionRunner`, #95). One instance per process and runner
kind (docs/04 §5.1). `submit` starts a session and drives it in its own task. `resume_all` runs at
start-up and drives every unfinished session the process owns (FR-GDN-14):

- CREATED and PASSIVE_PROBING sessions re-run the passive phase;
- PLANNING sessions plan, reusing a PENDING run chosen before a crash, and issue;
- AWAITING_CUSTOMER sessions wait out the rest of the run's `deadline_at`, then time it out.

Answers never pass through the task. Whoever receives one (the phone's probe-responses handler, or
the simulated customer) calls `GuardianService.respond`, so validation errors reach the caller,
then signals the in-process `AnswerBoard`; the waiting task wakes and plans the next step. A
cancel is signalled the same way, so the task does not sleep until the probe's deadline. The
runner registers (`expect`s) a run before asking, so a fast answer is never lost; signals for runs
nobody expects are dropped. The
synchronous service steps run in threads, so the event loop never blocks on the database. An
unexpected error in a task ends the session through the fail-safe. A cancelled task (shutdown)
just stops, and its session is resumed next time. The runner's optional `on_finished` hears about
every session that ends in it (decided, cancelled, fail-safe, or the fast path at `submit`); a
failure there is logged and never changes the session.

**Abandoned sessions** (`SESSION_TIMEOUT_SWEEP`, `delphi.guardian.sweep`, #513). Step 8 is
enforced by the task that drives the session. When that task is gone and no process resumes it,
the worker's sweep ends the session every 30 s, for both runner kinds:
- **Which:** nothing records whether a session has a live owner, so the sweep goes by time. A live
  runner acts within moments of a timeout, so a session is taken as abandoned once it is more than
  `DELPHI_SESSION_SWEEP_GRACE_S` (60) past `session_max_duration_s`, and no run that still waits for
  an answer is less than that past its `deadline_at`. A COOLING_OFF window is never cut short; it
  stops being left out of the session's age at its deadline, whenever it was closed. Both are part
  of the sweep's query, so sessions that must still wait don't take the places of overdue ones.
- **How it ends:** as its own runner would end it (`GuardianService.expire`): an awaited run is
  timed out (step 7), then d*(posterior) is decided with `SESSION_TIMEOUT`, in one transaction. A
  session that crashed before its prior has no belief to decide on, so it is held for review
  (`ENGINE_ERROR`), as a failed start is.
- **If that fails:** the session takes the fail-safe below, under the sweep's own limits: each
  statement's timeout, and no work while a demo reset runs.
- **Not in the way:** the sweep skips a session whose row a step has locked, and does nothing
  while a demo reset runs; the next sweep tries again. A runner that still holds a swept session
  finds it decided.
- The phone is told of a decision by its own runner, so a swept session sends no
  `session.decided` there; the monitor hears of it as of any other.

**The api's runner slot** (`delphi.guardian.phone.LiveGuardian`, #98) is
`app.state.guardian_runner`: the service, an API `SessionRunner`, its `AnswerBoard`, and the
mock phone's channel (`PhoneChannel` over an in-process `PhoneHub`). `ask` sends
`probe.requested` (and `otp.sms`) to the payer's phone stream and `on_finished` sends
`session.decided` (doc 16 §3). The phone's probe-responses handler calls `respond`, then
signals the board; a wrong OTP goes to the phone as `probe.attempt_result`. A cancel signals the
waiting run, so the task stops at once. The phone answers and cancels only sessions with
`runner` API. While the slot is empty the write endpoints answer 503 `NOT_INITIALISED`.
`delphi api` fills it at start-up (`cli.live_guardian_for`, #95): the prior is the sensing
inference (`SensingInference`, #92), the passive probes use the simulated adapters over the bank
(§5), with a `statement_timeout` of the KB's `passive_adapter_timeout_ms` plus
`passive_statement_margin_ms`, and the passive pool has `passive_probe_threads` threads.
With `guardian_pool_workers` (`DELPHI_GUARDIAN_POOL_WORKERS`, default 0) above 0, a session's
start, plan and passive claim and apply run in that many worker processes (ADR-0016, #285),
each with its own engine and service built from the same settings and the ACTIVE KB; at 0 they
run on threads of the api process. Building the pool starts no worker: `delphi api` starts
**every** worker in the background, and `/ready` reports `guardian_pool` FAILED until each worker
has built its service and run a step, so a worker that cannot start (no database, no ACTIVE KB)
keeps the pod out of service instead of failing the first LIVE payment. Starting them all before
traffic matters for NFR-02: a worker takes seconds to start, and a pool that started workers one
by one under the first payments queued sessions behind each start (p95 3–6 s at 20/s, #285).
Each worker answers a step that holds it briefly (0.2 s), so the steps spread over the workers;
until every worker has answered one, the attempt counts as failed (`WorkersStillStarting`) and the
next one is paced like any other. A failed attempt is tried again by
a later `/ready`, but no sooner than `guardian_pool_warm_retry_s` (`DELPHI_GUARDIAN_POOL_WARM_RETRY_S`,
default 5) after it failed, however often `/ready` is polled: it is public and not rate limited, so
the pool paces its own retries. Each may take `guardian_pool_warm_timeout_s` (#285). A pool replaced after a
broken step is FAILED again until one of its own workers has run a step. The api binds its
metrics port before it starts that worker. On shutdown, queued steps are cancelled and the workers
get `guardian_pool_shutdown_timeout_s` (`DELPHI_GUARDIAN_POOL_SHUTDOWN_TIMEOUT_S`, default 10) to
finish; a worker still busy then, such as one stalled in its initializer, is terminated. The passive probes stay in the api, on its event loop and
passive pool, between the claim and the apply. The other steps stay on the api's threads.
A pool worker that dies breaks the pool: it is replaced once, and each session whose step
failed is driven again from what it committed; a second break with no step completed in
between takes the fail-safe. A start is never failed by a broken pool: after two breaks it runs on a thread of
the api, and a session a broken start committed without its prior gets it (`complete_start`)
before the POST returns. `resume_all` runs `complete_start` too (ADR-0016 point 4). Any other unexpected error from a start is the fail-safe's too (FR-GDN-13, #417): a
session the start committed, still CREATED without its prior, ends HOLD_FOR_REVIEW, the payment
is held, and the POST returns that session, so a retry with the same idempotency key replays it
rather than make a second payment. A session that has moved on (its prior built, here or by a
runner that resumed it) is not ended, only driven. Two drivers can then hold one session; a
driver whose step is refused as a wrong state after the other moved the session (its status or
version changed) re-reads it and carries on, and only a refusal with nothing moved takes the
fail-safe. Likewise a driver that finds no run to wait for while the session is AWAITING_CUSTOMER
reads again, since the other may just have issued the next probe. With no session, the start is tried once
more; if that fails too, the session is looked for again (a lost commit acknowledgement may
hide one), and the start fails as before only when there is none. Errors
that are the caller's (no such payment, no ACTIVE KB, a payment not waiting) are returned as
they are. The
app's lifespan runs `resume_all` before it serves the first request (FR-GDN-14), and its
shutdown stops the slot's tasks. Time runs REAL until `DELPHI_TIME_MODE` (doc 07) is a setting (TD-15).
**The worker's runner slot** (`delphi.guardian.autoplay.WorkerGuardian`, #95, #101) drives the
AUTOPLAY sessions that simulated customers answer. It exists only in a worker with the simulator's
`delphi_sim` pool (`DELPHI_SIM_DATABASE_URL`), because the simulated customer reads ground truth.
`delphi worker` builds it in `cli.worker_registry` from the same service as the api's (the sensing
prior and the simulated passive adapters), with a WORKER `SessionRunner` whose channel is
`SimCustomerChannel` over `delphi.sim.customer.LiveCustomer`: a `SimulatedCustomer` that takes its
seed and history start from the dataset in the bank when it answers, since the worker starts
before the first seed. The runner has an event loop on its own thread; jobs (the worker's slots
are threads) submit to it with `submit`, which returns the payment's existing session if it has
one, so a retried job never starts a second. The worker runs `resume_all` before its job slots
start (FR-GDN-14) and stops the tasks when asked to stop. The first user is `DEMO_STORY` (doc 14
§10); the background autoplay traffic (`SIM_TICK`, doc 14 §8) follows.

**Implementation** (`delphi.guardian.service.GuardianService`, #94). One method per step, each in
its own transaction:

- `start` (steps 1–3) commits the CREATED session on its own first, so a later failure still has
  a session to hold, then builds the prior from `PriorPort` (the sensing inference, #92):
  `with_payer_mule` → `engine.build_prior`. It persists `p_model`, `q`, `u`, the KB-only shares,
  the top features and the prior, and takes the fast path on `p_model(GENUINE)`.
- `passive` (step 4) runs the eligible passive probes through `delphi.probes.api`, for a CREATED
  session or one left in PASSIVE_PROBING by a crash (see "Concurrency and resume" below); any
  other status makes it a no-op. Each probe run stores VoI_1 and the net
  value against the prior, for analytics (doc 06 §9).
- `plan` (steps 5, 6, 8) either decides, or stores the chosen active probe as a PENDING probe run
  carrying the candidates table, ready to issue. On STOP the last candidates table goes into the
  `guardian.session.decided` audit entry, since the session row has no candidates column.
- **RNG.** Each planning step draws from `default_rng([rng_seed, number of active runs so far])`,
  a stream derived from the session's seed (doc 06 §10). A resumed or replayed session therefore
  draws the same numbers without persisting generator state.
- **The decision** (step 9) sets the payment's status through `sim.api.apply_guardian_decision`,
  opens the case through `navigator.api.open_case` (idempotent for the same session), sets the
  Scout flag, and writes the audit entry and the event in the same transaction. With a KB version
  in shadow, it first evaluates the shadow on the session (doc 11 §5, #119). That is about five
  queries and one `plan_step` in a savepoint, before the payment, case and audit writes, and it
  never blocks the decision. The fail-safe (`ENGINE_ERROR`) skips it.
- **Concurrency and resume.** `plan` locks the session row; if a PENDING run already exists
  (a crash between planning and issuing) it returns that run instead of choosing again. `passive`
  also resumes a session left in PASSIVE_PROBING, and applies its results only while the session
  is still PASSIVE_PROBING, so a cancel during the passive phase wins. The first apply wins
  whichever claim it came from, so two overlapping drivers that each re-claim cannot keep
  invalidating each other's results. A decision closes any open probe
  run (ERROR, `closed_by` the terminal reason). The session's age for `session_max_duration_s`
  leaves out the COOLING_OFF window, up to its deadline.
- **Fail-safe** (FR-GDN-13). Any error in a step rolls that step back, and `fail_safe` then decides
  HOLD_FOR_REVIEW with terminal reason ENGINE_ERROR in a fresh transaction, without running the
  engine: the payment is HELD and a STANDARD case is opened. A finished session is left alone.
  If that full fail-safe fails too (e.g. the bank step), the session still ends DECIDED
  HOLD_FOR_REVIEW / ENGINE_ERROR, with the payment and the case left to an operator and an
  audit entry `guardian.session.fail_safe_failed`. Planning a session that isn't PLANNING is a
  caller error (409), not an engine error.
- **Active probes** (step 7). `issue` turns a PENDING run into AWAITING_CUSTOMER and returns
  what the channel shows: the question variant (doc 07 §9, rotated over the payer's earlier
  sessions), or a fresh OTP code (the run stores `HMAC-SHA256(DELPHI_SECRET_KEY, probe_run_id:code)` and never the code;
  a wrong attempt is masked too). `respond` checks the client signals (§4), classifies (§5),
  updates and returns to PLANNING; a COOLING_OFF cancel ends the session. The run stores its
  `deadline_at` (issue time + `timeout_s`): an answer after it is refused (409), and `timeout`
  before it is refused. `timeout` fails a step-up (FAILED_OR_ABANDONED, with an update) and
  records any other probe as TIMED_OUT with no update. `respond` and `timeout` need the session
  to be AWAITING_CUSTOMER, so a finished session is never reopened. `cancel` ends the session
  CANCELLED_BY_CUSTOMER with the payment CANCELLED, and closes the open run (ERROR, `closed_by`
  CUSTOMER_CANCELLED). A bad answer, an
  implausible timing or a wrong state is a caller error (400/409), never an ENGINE_ERROR hold.
  The screen for each non-question active probe (OTP, BIOMETRIC, COOLING_OFF) is fixed in code
  (`guardian.active`), since probes are code (ADR-0006). On api start-up, sessions in `PASSIVE_PROBING` or
  If that full fail-safe fails too (e.g. the bank step), the session still ends DECIDED
  HOLD_FOR_REVIEW / ENGINE_ERROR, with the payment and the case left to an operator and an
  audit entry `guardian.session.fail_safe_failed`.
  Planning a session that isn't PLANNING is a caller error (409), not an engine error.

**One procedure for the live Guardian and the evaluation harness (#123).** The engine steps above
are pure functions in `delphi.guardian.procedure`, exported by `guardian.api`: `session_prior`
and `takes_fast_path` (steps 2–3), `observe` (every update), `plan_step` (step 6, with the
session's per-step exploration stream), `stop_reason` and `final_decision` (steps 8–9). The live
service calls each one at its persistence point. `run_session` composes the same functions into a
whole session for a caller that has every answer to hand (the harness, doc 22). It does no I/O and
reads no clock, so the session's maximum duration is the caller's to enforce. A test replays a
live session through `run_session` and gets the same probes, decision and posterior.

## 3. Fast path

`RELEASE` immediately when **all** of these hold: p_model(GENUINE) ≥ 0.995, amount ≤ ₹10,000,
and q < 0.90.

The threshold applies to **p_model**, the sensing model's probability (doc 13), not to the prior
p0. The prior always reserves the open mass u ≥ `open_mass.base` (0.02) for typologies the model
lacks and for UNEXPLAINED (doc 06 §11), so p0(GENUINE) ≤ 0.98 and a p0 threshold of 0.995 could
never be met. Because q < 0.90 also holds, u is exactly its base, so the rule is equivalent to
p0(GENUINE) ≥ 0.995 · (1 − 0.02) ≈ 0.975. The session is still persisted with its prior, so fast-path decisions are auditable
and count in the metrics.

## 4. Customer channel contract (mock phone)

SSE event to the phone (`GET /api/v1/phone/stream?customer_id=…`):

```json
{ "type": "probe.requested", "session_id": "…", "probe_run_id": "…",
  "probe_key": "SPELL_BREAKER_DIGITAL_ARREST", "ui": "QUESTION",
  "language": "te", "variant_id": "SBDA-te-2",
  "text": "…", "options": [{"key": "YES", "text": "…"}, {"key": "NO", "text": "…"}],
  "timeout_s": 60 }
```

`ui` values: `QUESTION` (purpose, spell-breakers, collect intent), `OTP` (the mock SMS shows a
6-digit code), `BIOMETRIC` (a "touch sensor" button plus a cancel button), `COOLING_OFF`
(countdown with "Cancel payment", "Pay another way" and "Increase my limit" buttons).

Response: `POST /api/v1/guardian/sessions/{id}/probe-responses`

```json
{ "probe_run_id": "…",
  "answer": { "option_key": "NO" } | { "otp": "123456" } | { "biometric": "MATCH" | "CANCEL" }
          | { "cooling_off": { "cancelled": false, "other_channel_attempts": 1, "limit_increase_requests": 0, "send_now_presses": 2 } },
  "client_signals": { "shown_at_ms": 1730390400123, "answered_at_ms": 1730390411456,
                      "visibility_hidden_count": 1, "paste_count": 0 } }
```

**OTP protocol.**

1. When `OTP_STEP_UP` is issued, the server generates a 6-digit code (CSPRNG) and stores its
   HMAC-SHA256 on the probe run, keyed with the api's server secret `DELPHI_SECRET_KEY`. A
   6-digit code has only 10⁶ values, so a plain hash would hand anyone who can read
   `probe_runs` the live code (#171).
2. It "sends" the code as an `otp.sms` SSE event to the phone, which shows it as a mock SMS
   notification. Simulated customers receive it internally.
3. Each attempt is one POST with `{ "otp": "123456" }`. A wrong code returns 200 with
   `attempts_remaining`, and the run stays `AWAITING_CUSTOMER`.
4. The run completes on a correct code (`PASSED`), on `otp_max_attempts` (3) wrong codes, or
   on timeout (both `FAILED_OR_ABANDONED`).

The server computes `response_latency_s = (answered_at_ms − shown_at_ms)/1000`, and rejects
negative values or values more than 10 s longer than the server-observed wall time
(`400 INVALID_CLIENT_SIGNALS`). `app_switch_count` = `visibility_hidden_count`.

## 5. Outcome classifiers (deterministic; `delphi.probes.classifiers`)

Thresholds live in `kb/engine.yaml` under `classifiers:` (defaults below).

| Source | Rule (first match wins) |
|---|---|
| `BENEFICIARY_INTEL` | payee account in the sim suspect registry → LISTED_SUSPECT; else p_mule(payee) ≥ 0.50 → HIGH_MULE_SCORE; else payee is a registered merchant or an established payee (≥ 3 earlier payments from ≥ 3 distinct customers over ≥ 90 days) → CLEAN_KNOWN_ENTITY; else CLEAN_UNKNOWN |
| `COUNTERPARTY_PHONE_RISK` | sim FRI category of the phone linked to the payee VPA: `VERY_HIGH` → VERY_HIGH; `HIGH`/`MEDIUM` → MEDIUM_HIGH; else LOW_OR_UNKNOWN |
| `DEVICE_POSTURE` | telemetry remote_access_active or screen_share_active → REMOTE_ACCESS_ACTIVE; else device first_seen_at within 7 days → NEW_DEVICE; else KNOWN_DEVICE |
| `SESSION_BEHAVIOUR` | paste on the account/VPA field, or max field dwell > 20 s → HESITANT_OR_PASTED; else typing-cadence z-score vs the customer's 30-day baseline > 3.0 → CADENCE_MISMATCH; else NORMAL |
| `CALL_STATUS` | on a call and the number is not in the customer's contacts → ON_CALL_UNKNOWN_NUMBER; on a call with a contact → ON_CALL_KNOWN_CONTACT; else NOT_ON_CALL |
| `OTP_STEP_UP` | correct code within 3 attempts and before timeout → PASSED; else FAILED_OR_ABANDONED |
| `BIOMETRIC_STEP_UP` | `MATCH` → PASSED; `CANCEL`/timeout → FAILED_OR_ABANDONED. (Sim: match succeeds with the persona's configured probability) |
| `PURPOSE_QUESTION` | option RECEIVING_REFUND_OR_PRIZE → BELIEVES_RECEIVING_MONEY; option ∈ {INVESTMENT, GOVT_POLICE_OR_COURT_FEE, SAFE_ACCOUNT_TRANSFER, CUSTOMS_OR_PARCEL} → HIGH_RISK_PURPOSE; latency < 1.5 s or > 15 s or app_switch_count ≥ 1 → TIMING_ANOMALOUS; else PLAUSIBLE_NORMAL_TIMING |
| `SPELL_BREAKER_*` | YES → ANSWERED_YES; latency > 8 s or app_switch_count ≥ 1 → HESITATION_OR_APP_SWITCH; else ANSWERED_NO_NORMAL |
| `COOLING_OFF` | cancelled → CANCELLED_BY_CUSTOMER (this also ends the session, §2 step 7); other_channel_attempts + limit_increase_requests ≥ 1, or send_now_presses ≥ 2 → PERSISTED_OR_ESCALATED; else WAITED_NORMALLY. Window = 600 s × time scale |
| `COLLECT_INTENT_CHECK` | YES_RECEIVING → EXPECTS_TO_RECEIVE; else UNDERSTANDS_PAYING |

## 6. What the Guardian monitor shows per session

- The hypothesis bar over time: one row per step, stacked to 100%, labels plus percentages
  (never colour alone).
- The candidates table at each planning step: source, eligible / ineligible reason, cost,
  VoI_1, net value, settle %, and selected (GREEDY/EXPLORE, propensity). The probe run also
  stores the exploration set E the probe was drawn from (doc 06 §10, doc 17
  `probe_runs.exploration_set`) for off-policy evaluation (doc 12 §3); the monitor does not show
  it.
- The decision with `risk_by_decision` ("Release would cost an expected ₹1,761; hold ₹6,323").
- Baseline shadow verdicts for comparison: what B1 and B2 (doc 22 §2) would have done with this
  payment, computed when the prior is built (B2 from the same prior) and stored with the session
  (doc 16 `baselines`). B2's middle band shows as `OTP_STEP_UP`. This drives the demo line "OTP
  would pass".

## 7. Customer-facing screens after a decision (mock phone)

| Decision | Phone shows |
|---|---|
| RELEASE | "Payment sent" |
| HOLD_FOR_REVIEW | "We're checking this payment. Most checks finish within 4 hours. You'll get a call from our verified number 1800-XXX." |
| PROTECTIVE_HOLD | The scam-education screen in the customer's language: "No police, CBI, court or RBI officer will ever ask you to pay or stay on a video call. Hang up. We are holding this payment to protect you and will call you from 1800-XXX." |
| DECLINE | "This payment could not be completed. Please call 1800-XXX." |

## 8. Requirements covered

FR-GDN-01 … FR-GDN-15 (doc 03).
