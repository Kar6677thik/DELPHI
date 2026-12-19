# ADR-0016 — Run the Guardian's synchronous steps in a process pool

- **Status:** Accepted (2026-12-19)
- **Date:** 2026-12-08

## Context

NFR-02 asks for a Guardian p95 of at most 400 ms from session creation to first response, at
20 sessions/s. The api is one Python process. Each session runs as one asyncio task (docs/04
§5.1, `guardian/runner.py`). The service's synchronous steps (start, the passive claim and
apply, plan, issue, decide) run in threads through `asyncio.to_thread`. Threads keep the event
loop free while the database answers, but the scoring and planning in those steps is
CPU-bound Python and numpy. Threads share one GIL, so all the steps together use about one
core.

The measurements in #285, on `main` with #339 and #340, locally:
- At 8 sessions/s, p50 is 263 ms and p95 is 1,513 ms, so the process is near saturation.
- The CPU time is spread thin: sensing `prior_inputs` takes 14.5% of busy samples, the
  decision's DD-pack check 4.6% and `_load` 7.6%. Each further code fix is worth a few
  percent.
- One process tops out at about 8 sessions/s.

On the server, `deploy/k8s/base/api.yaml` limits the api to `cpu: "1"`. So 20/s needs more
than one core for the Guardian's work, whatever the code does.

The api process also holds state that assumes it is the only one: the phone's SSE fan-out
(`/phone/stream`), each session's asyncio task (`runner = API`), the `AnswerBoard` that wakes
a task when its probe is answered, and the per-session rate limiter.

## Decision

1. **Steps go to a pool of worker processes; sessions stay in the api.** The api keeps one
   process, with its event loop, session tasks, SSE streams, `AnswerBoard` and rate limiter.
   A `concurrent.futures.ProcessPoolExecutor` runs the CPU-bound synchronous steps: start,
   the passive claim and apply, plan, and decide. The pool is called where
   `asyncio.to_thread` is called today: the runner's `_off_loop`, and the passive phase's
   claim and apply inside `GuardianService.passive`. The passive probes themselves stay
   async on the event loop. What crosses the process boundary is plain, picklable data:
   - `start`: in, the payment id, `mode` and `runner`; out, the `GuardianSessionRecord`.
   - the passive claim: in, the session id; out, either the record (a session past the
     phase) or the record, the probe keys, the `PassiveRequest` and the pinned KB's
     version id. The KB itself does not cross: the api resolves it by version id from its
     own cache, as it reads any pinned version.
   - the passive apply: in, a request carrying the session id, the claim's
     `probing.version` and the probe results (they exist only in the api until apply writes
     them); out, the record. It keeps today's check that refuses a stale claim.
   - `plan`: in, the session id; out, `Decided` (the record) or `NextProbe` (the record,
     the probe-run id the runner issues next, the probe key and the `PlanResult`, which is
     `None` on a resume, when a PENDING probe run was already chosen and is reused).
   - decide and `complete_start` (point 4): in, the session id; out, the record.

   Steps that only read or write a row (`_session`, `_awaited`, `issue`, `timeout`) stay on
   threads.
2. **Each pool worker builds its own service.** At start-up a worker loads its own settings,
   database engine (its own small pool), ACTIVE KB and sensing models, and builds its own
   `GuardianService`. Nothing is shared in memory between processes; every step commits, as
   it does today, so the database stays the hand-off. A KB promotion or a model switch
   reaches the workers the same way it reaches the api now: by version on the next read.
3. **Size and switch.** `DELPHI_GUARDIAN_POOL_WORKERS` sets the pool's size. At 0 the steps
   run on threads exactly as now, which is the default for tests and for the worker
   process's AUTOPLAY runner. The api's deployment sets it to the number of extra cores it
   is given.
4. **A crashed pool worker costs a retry, not the sessions.** When a worker dies, CPython
   fails every pending future with `BrokenProcessPool` and stops the other workers, so
   several sessions' steps fail at once, through no fault of their own. Every step commits
   before it returns, so each one can be re-driven from the database, as `resume_all` does at
   start-up. The rules:
   - **Rebuild first.** The runner replaces the broken executor once, under a lock; steps
     submitted meanwhile wait for the new one.
   - **Re-drive, don't fail.** A session task whose step failed with `BrokenProcessPool`
     re-reads its session and continues from its stored state (CREATED or PASSIVE_PROBING:
     the passive phase again; PLANNING: plan, which reuses a PENDING run; AWAITING_CUSTOMER:
     wait). Only a second `BrokenProcessPool` for the same step falls back to `fail_safe`.
   - **Finish the prior first.** `start` commits the CREATED session before it builds the
     prior, so a crash between the two leaves a CREATED session with no prior. Passive
     probing must never start from that: `_belief` would fall back to a uniform belief and
     skip the sensing prior, the baselines and the fast path. A new pool step,
     `complete_start(session_id)`, runs the rest of `start` for a CREATED session whose
     prior is null: it reads the prior inputs and builds the prior, which may take the fast
     path. If that fails, it calls `_failed`, the same fail-safe `start` uses today. Every
     re-drive of a CREATED session runs `complete_start` before the passive phase, and so
     does `resume_all`, which closes the same gap after a restart.
   - **A crash during `start`.** `submit` runs `start` in the pool, and `start` commits the
     CREATED session before it returns, so a crash can leave a committed session with no
     task. On `BrokenProcessPool`, `submit` looks the payment's session up
     (`session_for_payment`; a payment has at most one). If there is one and its prior is
     missing, `submit` runs `complete_start` in the pool and awaits it before it returns, so
     the POST still returns the session after the prior and the fast path, as its contract
     requires. Then the recovered record goes down `submit`'s own two branches, exactly as a
     record from an unbroken `start` does today: a session already DONE (decided on the fast
     path or failed safe, by the crashed worker or by `complete_start`) is passed to
     `_finished`, awaited before `submit` returns; any other gets its task. A recovered
     terminal start is never handed to a task. So the order in which the POST response and
     the phone's `session.decided` event go out is the same as on today's thread path; this
     ADR does not change it. (Today `_finished` publishes before the POST is serialised; if
     the phone must see the POST first, that is a separate fix to the fast path for both
     runners.) If there
     is none, the start did not commit: it starts again once. If the retry breaks too,
     `submit` looks the session up again and, if the retry committed one, handles it the same
     way: `complete_start` first when its prior is missing, then its task. If there is still
     no session, `submit` runs `start` on a thread in the api process, today's path (pool
     size 0), instead of returning an error. The payment is already committed
     PENDING_GUARDIAN, and `_initiate`'s rule is that no payment is left without its
     session; a 503 here would leave one, and a same-key retry would create a second
     payment, because the idempotency layer stores no response for a request that raised.
     The same holds for `complete_start` inside `submit`: if it loses its worker, it runs
     again on a thread in the api process before `submit` returns. In general, a step that
     `submit` must finish before the POST returns is tried in the pool, and after a second
     `BrokenProcessPool` it runs on a thread. So a broken pool can slow a start down, but
     never fail it. The POST returns a session whose prior is built, or one that
     `complete_start`'s fail-safe has already ended in `HOLD_FOR_REVIEW`, never a CREATED
     session still waiting for its prior.
   - `resume_all` at start-up still spawns a task for every unfinished session; the task now
     runs `complete_start` first for a CREATED session with no prior.
5. **Resources.** The api's CPU limit rises to cover the pool: 1 core for the api process
   plus one per pool worker. Memory rises by each worker's footprint, measured in the build
   PR. The api is about 314 MiB resident now; a worker loads the KB and the sensing models
   too. NFR-06's namespace budget (4 CPU / 8 GB at steady state) is checked again with the
   load test. `deploy/` is the owner's: the build PR states the numbers, and the owner
   changes `api.yaml`.
6. **Done when** NFR-02 holds as docs/21's smoke load measures it, on the server's limits:
   at 20 sessions/s, p95 ≤ 400 ms from the request to the first response. That is the
   response itself for a fast-path decision, otherwise the session's first prompt on
   `/phone/stream`. The `POST` response alone is not the measure. Every existing Guardian
   test also passes with the pool both off and on, plus new tests for the crash rules in
   point 4.

## Alternatives considered

- **Several api replicas or uvicorn workers.** Rejected: each assumes one process. The phone
  fan-out would need a broker, sessions would need an owner per replica and a hand-off for
  answers arriving at another replica, and the rate limiter would need shared state. That
  is far more change and more failure modes than moving pure steps out.
- **More code optimisation on one core.** Not enough. The profile is flat, and the remaining
  items (the DD-pack check, duplicate LightGBM calls) are a few percent each, far from the
  2.5× needed.
- **Lowering NFR-02 to what one core sustains (about 8/s).** Rejected by the owner
  (2026-12-08, #285): 20/s stays the target.
- **Free-threaded Python (no GIL).** Not available for the dependency set yet (numpy,
  LightGBM, psycopg wheels), and it would make thread safety in the service a new concern.

## Consequences

- **Positive:** throughput scales with cores while sessions, streams and answers keep their
  single-process design, and each step stays a short committed transaction, so restart and
  resume are unchanged.
- **Negative:** more memory, one KB and model set per worker. Steps pay a pickling round trip
  for their arguments and results. Each worker also holds database connections, so the
  PostgreSQL connection budget grows with the pool.
- **Harder:** a step must not depend on in-process state of the api (caches, the
  `AnswerBoard`); this is true today and becomes a rule. Profiling a step means profiling a
  pool worker.
- **Follow-ups:**
  - the build PR, with the pool, the switch, the crash handling and the load test (#285);
  - the owner's change to `deploy/k8s/base/api.yaml` and the NFR-06 check;
  - docs/04 §5.1 updated with the pool when it is built.
