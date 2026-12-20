# 10 — Jatayu (Chase) loop — golden-hour recovery

Research §9.6. Module `delphi.chase`. Maths decision: ADR-0012.

## 1. Triggers

- **Complaint**: a `complaints` row naming one or more *executed* payments (the demo story S-3
  inserts it via the scenario runner, doc 14 §10; in simulation, label arrival creates it).
- **Manual**: an INVESTIGATOR starts a chase from a disposed `RELEASE` case whose payment was
  executed: the bank let the money go, and it later turned out to be fraud (#519). A
  `CONFIRM_FRAUD` case never qualifies: its payment is cancelled in the same transaction that
  disposes it (doc 05 §3), and a disposed case never changes (doc 05 §4). The server checks it:
  a start from any other case is `409 INVALID_STATE_TRANSITION`, and an unknown case a 404. The
  case console offers "Start chase" (§7) only when `GET /cases/{id}` shows the case disposed
  `RELEASE` with `subject_payment_status` `EXECUTED`, and opens the new chase. Right after the
  release, the payment can still be inside Chase's visibility lag (§2): a start then gets the
  422 "None of these payments was executed" until the lag has passed, though the button shows.
  The audit entry `chase.operation.created` records the `case_id`.

`POST /api/v1/chase/operations {complaint_id | payment_ids[] | case_id}` (exactly one) creates
the operation with `reported_at` = the complaint time (or now), and returns the traced view. A
start from a case chases the case's payment, as a start from its payment id would.

A complaint has at most one OPEN chase (#408). A new start from a complaint that already has
one is refused with `409 INVALID_STATE_TRANSITION`, naming that operation, from any client and
with any new `Idempotency-Key`; once it is CLOSED, the complaint can be chased again. A retry of
a start with the same key replays its stored response (doc 16 §1), the 201 included, before
this check runs. The start takes a lock
on the complaint (`COMPLAINT_CHASE_LOCK_CLASS`, held until its transaction ends) before it
looks, so two starts at once make one chase. It waits for that lock at most
`DELPHI_CHASE_START_LOCK_TIMEOUT_MS` (2000), then answers `409 INVALID_STATE_TRANSITION` with
`Retry-After`: the start it waited for is still tracing, and a retry finds its chase. So starts
queued behind a slow trace don't hold the pool's connections (#442 review). The start reads the
clock after the lock, so one that waited for a start that rolled back traces the visibility
window as it is then.

A payment is in at most one OPEN chase (#559). A start from payment ids, from a case or from a
complaint is refused with `409 INVALID_STATE_TRANSITION` when any payment it would chase is
already in an OPEN chase's `source_payment_ids`, naming that operation and the payment. A start
with several payments of which only some are already chased is refused whole, not narrowed to the
rest: the investigator sees the overlap and decides, and one money trail is never split across two
chases by a partial start. Once that chase is CLOSED, the payment can be chased again. After the
complaint's lock, the start takes a lock on each payment it names (`PAYMENT_CHASE_LOCK_CLASS`), in
payment id order so two starts over overlapping payments can't deadlock, then looks: two starts
over one payment make one chase. Each of these locks is waited for under the same
`DELPHI_CHASE_START_LOCK_TIMEOUT_MS`, with the same retryable 409. Unlike the complaint rule, the
database does not hold this one: an exclusion constraint on overlapping `uuid[]` arrays needs an
extension, so the lock and the check are the rule.

The database holds the rule too (#449): the partial unique `chase_operations_one_open_idx` on
`complaint_id` where `status = 'OPEN'` (migration 0033). So it holds across api versions: an api
pod from before #442, still serving during a rolling update (doc 23) or after a rollback, takes no
lock, but a start whose insert loses to it gets the same `409 INVALID_STATE_TRANSITION`. Migration
0033 first closes the duplicates a database may already hold: each complaint keeps its oldest OPEN
chase (the one a later start's 409 would have named), and the others are closed by the system with
reason `DUPLICATE_OPEN`, audited and published like any close (§5 step 7).

## 2. Network visibility

Per A-06, Chase reads the full simulated payment graph (all banks) up to `now − visibility_lag`.
`visibility_lag` defaults to 0 in demo and 5 minutes in evaluation. This models DPIP/CFCFRMS data
sharing. Its absence is a config change, not a code change.

## 3. Taint tracing — proportional (haircut) rule

Inputs: the source payments (victim → first-hop accounts) and the ledger since the earliest
source payment time t0.

```
state per account: balance B, taint T (0 ≤ T ≤ B)
initialise: each source payment's payee gets T += amount (and B as per the ledger)
process ledger events in time order (ties: ledger entry id):
  credit x carrying taint τ:   B += x; T += τ
  debit  x (outgoing payment): τ_out = x · T / B   (computed with B before the debit; 0 if B = 0)
                               B −= x; T −= τ_out
                               the payment carries τ_out to its payee (if traced)
  CASH_OUT channel debit:      T −= τ_out; the taint is LOST (recorded as cash-out leakage)
prune: stop following an account once T < min_trace_paise (₹500)
```

Outputs: per-account current taint `T_now`; per-edge taint flows (for the graph); total cash-out
leakage; taint in flight (debited, credit not yet visible); hop depth per account (first-hop =
1). Integer arithmetic: compute in float64 and round each τ_out to paise with banker's rounding.
The conservation check (Σ T_now + leakage + in flight + pruned = initial taint, ± hops × 1 paise)
is a property test.

**Implementation** (`delphi.chase.tracer`, a pure function; `delphi.chase.ledger` loads its inputs
through the `bank` tables `delphi.sim.api` re-exports, up to `now − visibility_lag`, never
`sim_truth`). Gaps the rule above leaves open, filled as follows:

- **Reading the ledger outwards from the frontier**, not scanning it. Each source's payee is
  reached when the source executes. Each round reads the reached accounts' entries from the
  time they were reached (index `(account_id, at)`), then the credits of the payments they made
  (index `payment_id`). Each payee becomes reached at its credit's time, and the next round
  reads it. The rounds stop when nothing new is reached. A cash-out payment's payee is not
  followed. This gives exactly the result of scanning every entry since t0 (an integration test
  compares both).
- **The read stops where the taint does** (#266). The rounds move forward in steps of about
  2,000 entries of the accounts being followed, and the tracer is fed each step. An account the
  tracer pruned (T below `min_trace_paise`) is not read again until new taint reaches it, so a
  busy account the taint passes through is read while it holds taint, not for its whole
  history. The step size changes how much is read, never the result, so it is a code constant,
  not a KB number. A step's end takes at most that many entries per account (a lateral read
  on the `(account_id, at)` index), and entries sharing one timestamp are never split across
  steps. On `demo`, tracing all 2,663 executed frauds at once reads 4,294 entries and takes
  about 0.6 s (NFR-04: 5 s).
- **Bounded by the taint, not capped.** There is no limit on how many entries one trace may
  load: an account that holds taint above the floor for its whole history is still read in
  full. The request's statement timeout (#263) is the backstop.
- **The entries are the trace's, not a history.** An account the taint left and later reached
  again has a gap in the entries the loader returns. Anything that needs an account's full
  history (such as #112's 30-day credits) reads it on its own.

- **Balances come from the ledger:** B before a debit is `balance_after_paise + x`, so an account
  first reached mid-way is traced with its real balance; nothing is replayed from t0.
- **A payment's debit is applied before its credit**, whatever their entry ids (a payment's
  entries are grouped at its first entry's time), so taint never arrives before it has left.
- **Taint moves in whole paise:** τ_out is rounded once, on the debit, and the payee is credited
  exactly that amount, so conservation holds **exactly** (gap 0, not ± hops paise); the property
  test asserts 0. τ_out is capped at T.
- **Pruning** happens whenever an account's T changes and lands in (0, min_trace_paise): what it
  held is added to `pruned` and the account is dropped. Its later debits carry no taint.
- **Cash-out:** the cash-out payee is not credited with taint, and the flow is recorded with no
  payee.
- **In flight:** with the visibility lag, a payment's debit can be visible before its credit.
  Its taint is counted as `in_flight` (still recoverable), not as leakage, and the flow is
  marked `in_flight`. The next trace, with the credit visible, carries it on to the payee.
- **Sources:** only EXECUTED source payments carry money. A source whose credit falls outside the
  visible ledger still taints its payee with the full amount (depth 1), **at the source's own
  time** (its visible debit; before every visible move if the debit isn't visible either). The
  payee's later debits then carry their share on, so its taint never exceeds its balance
  (FR-CHS-05, #174).
- **T ≤ B always:** a credit adds x ≥ τ to B and τ to T, and a debit leaves
  T − round(x·T/B) ≤ B − x whenever T ≤ B (both are whole paise; the exact value is T·(B−x)/B).
  The property test asserts it for every account.

## 4. Candidate scoring

For every account with T_now ≥ ₹500 (the **freeze candidates**):

```
Δ        = freeze_latency (internal: 60 s; external: 30 min) × time_scale
τ_acc    = mean dwell time of the account:
             from the account's last-30-day credits: median FIFO time-to-80%-out ÷ ln 2
             fallback when < 3 credits: 20 min if p_mule ≥ 0.5 else 24 h          (all × time_scale)
p_present = exp(−Δ / τ_acc)
p_mule    = mule scorer (doc 13 §6) for the account
κ         = 0.30   # chance a lien on a non-mule holder's tainted balance is upheld (config)
lien_amount = min(T_now, headroom)
             # headroom = current balance − the account's other active liens (PLACED, TICKET_SENT)
ERV       = lien_amount · p_present · (p_mule + (1 − p_mule) · κ)
wrongful  = (1 − p_mule) · (5,000 ₹ + 0.02 · lien_amount)
net       = ERV − wrongful
```

Ranking is by `net` descending. Candidates with net > 0 are **recommended**. The parameters κ,
the latencies, ₹5,000 and 0.02 are in `kb/engine.yaml` under `chase:`, so they are versioned
with the KB.

**Implementation** (`delphi.chase.scoring`, #112): pure functions the chase operation (#113)
calls with the moves, taint and mule scores it loads. The time-to-80%-out is FIFO over the
account's money, with the balance it held before the 30-day window leaving first. A credit still
not 80% out counts with the time it has stayed so far (censored at now, a lower bound). The 80%
boundary is compared in whole paise (remaining · 5 ≤ amount), so exactly 80% out counts as out. Observed
times are time-scaled like the fallbacks, as "(all × time_scale)" says (the factor is 1 until
the DEMO time mode is built, TD-15). Expected values are
rounded to the paisa. Ties in `net` are broken by ERV, then by account id, so the ranking is
stable. The 30 days, the 80% and the 3-credit minimum are the definition above, not tunables.

## 5. Freezing

1. The investigator selects candidates (default selection: all recommended, capped at
   `max_liens_per_round` = 10) and approves them. This is a human-in-the-loop step (FR-CHS-04).
   VIEWERs cannot approve.
2. For each approved candidate, a lien with `amount = lien_amount` **recomputed at approval
   time** and `recorded_reasons` generated by template:
   "Traced ₹{taint} of reported fraud {complaint_id} reached this account via {hops} hop(s)
   ({path}). The mule score is {p_mule:.2f}. A lien is placed on the traced amount only,
   per DELPHI chase operation {id}." `evidence_refs` = the payment ids along the path.
3. Internal account (bank `DLPH`): status `PLACED` immediately, if the balance still covers it;
   otherwise lien what remains, and if nothing remains, `FAILED_FUNDS_MOVED`.
4. External account: create a `cfcfrms_ticket` (`DRAFTED` → `SENT_SIMULATED`) with a
   template payload (complaint id, account, bank, amount, reasons). The worker acknowledges it
   after the external latency. At acknowledgement the lien is placed for
   min(lien_amount, the balance at that moment), or fails if the balance is 0.
5. Re-tracing: while the operation is open, the `CHASE_RETRACE` scheduled job (doc 04 §5.4)
   re-traces it every `retrace_interval_min` (time-scaled, floor 20 s real time), because the
   mule network keeps moving money. New candidates appear and recommendations update. Existing
   liens are not changed automatically.
6. Ticket expiry: a ticket not acknowledged within `ticket_expiry_min` (time-scaled) becomes
   `EXPIRED`, and its lien becomes `FAILED_NO_RESPONSE`.
7. Auto-close: the operation becomes `CLOSED` when the golden hour has elapsed and no ticket
   is still `SENT_SIMULATED`. Manual close is allowed at any time.
8. A complaint never starts a chase automatically in the live app (an investigator decides).
   The evaluation harness starts one for every executed fraud with a complaint (doc 22 §4).
   Story S-3's runner files the complaint and starts no chase: the investigator starts it from
   the complaint (owner decision 2026-12-08, #116). On `/admin`, the S-3 row's "Stage the
   story" runs the job. The row reads Ravi's newest complaint from `GET /chase/complaints`
   (owner decision 2026-12-08, #403): with none, it offers "Stage the story"; with one and no
   chase yet, "Start chase", which sends `POST /chase/operations` `{complaint_id}` (with an
   idempotency key per complaint) and opens `/chase/:id`; with a chase, "Open the chase". It
   reads the bank, not the job history, so it holds after leaving the page, after a reset from
   anywhere, and after a retried job. A read that fails shows its error with "Try again",
   whatever the page last read (#408). The start in flight and its key are held by complaint
   above that error, so the row mounted again by a recovered read replays the first request.
   A 409 for a complaint already chased reads the complaints again, and offers "Open the chase":
   the OPEN chase the refusal names, not the complaint's newest chase, which can be a CLOSED one
   (#448); the newest chase only when the refusal names none.
   A start's pending or failed state shows only on the complaint it was for: after a reset and a
   new S-3, the new complaint's row starts clean (#442 review).

**Implementation (#113 PR 1).**
- **Operations** (`delphi.chase.operations`): `POST /chase/operations` traces and stores
  `chase_operations` and `chase_candidates` (migration 0018).
- **Candidates** come through a `CandidateSource`. `delphi api` sets `Scored`
  (`delphi.chase.candidates`, #112), which fills the score columns and the rank of §4:
  - `p_mule` from the mule scores `MULE_SWEEP` stored (doc 13 §6), computed before now, read
    for every candidate in one statement on the operation's own connection. An account the
    sweep has not scored yet is ranked with the doc 13 §6 fallback (logged) but stores no
    `p_mule`, so the screen and the lien's reasons say it is not scored; nothing is scored on demand
    inside a Chase request, so it never takes a second connection or reads a whole history;
  - the headroom from the balance now less the account's active liens;
  - the dwell time from the account's ledger over the last 30 days, as far as Chase can see it
    (§2): `until = now − visibility_lag`, so the window ends there and a credit not yet out is
    censored there. At most the latest 1,000 entries per account are read
    (`DWELL_MAX_ENTRIES`), so a busy account's window starts at its 1,000th-latest entry; the
    balance before the first entry read is the opening balance. For such an account the dwell
    covers a shorter, recent span, which usually gives a shorter dwell (credits that left
    slowly before it no longer count); if the latest 1,000 entries hold fewer than 3 counted
    credits (say, all debits), the KB fallback dwell applies;
  - an account at the home bank takes the internal latency, any other the external one.

  Without one (tests, contract generation) the candidates are the tracer's accounts above
  `min_trace_inr`, unscored.
- **Approval:** `POST /chase/operations/{id}/liens` re-traces as of now. Each approved candidate's
  lien is `min(T_now, headroom)` (`lien_amount`): the headroom is the balance now less the
  account's active liens (PLACED and TICKET_SENT) from any operation, and less any lien set
  earlier in the same approval (FR-CHS-05). The lien keeps the taint traced at approval
  (`taint_at_approval_paise`), since later re-traces overwrite the candidate's.
  - An internal account's lien is PLACED, with `review_due_at`, or FAILED_FUNDS_MOVED at 0.
  - An external account's lien waits as TICKET_SENT, with its ticket SENT_SIMULATED.
- **Tickets** (`delphi.chase.tickets`, #113 PR 2): `CHASE_RETRACE` (every 20 s, the docs/04
  floor) settles the SENT_SIMULATED tickets, oldest sent first, at most
  `DELPHI_CHASE_TICKETS_PER_RUN` (200) per run (bounded after #263); the next run carries on.
  - **Acknowledged** after the simulator's CFCFRMS latency (doc 14 §9,
    `sim.external.cfcfrms_ack_delay`, seeded by the bank's dataset). The lien is then PLACED for
    min(approved amount, headroom), the headroom being the balance now less the account's other
    active liens, or FAILED_FUNDS_MOVED at 0. Only the accounts of the tickets acknowledged in
    this pass are locked (the same per-account lock as approval).
  - **Expired** after `ticket_expiry_min`: the lien is FAILED_NO_RESPONSE. Expiry needs no
    simulator, so tickets also expire while no dataset is seeded (none is then acknowledged).
- **Closing:** the same job closes OPEN operations past their golden hour with no pending ticket,
  at most `DELPHI_CHASE_TICKETS_PER_RUN` per run, skipping one another transaction holds (an
  approval): the next run closes it, so the two never deadlock.
  `POST …/close` closes one by hand, and `POST …/liens/{id}/release` releases a PLACED lien with a
  reason (`ChaseView` shows `released_at` and `release_reason`).
- **A ticket settles after a manual close too.** This is intended: the external bank acts on the
  request it was sent, whatever happens to the operation afterwards. A lien it places stays
  under periodic review and is released with the release endpoint.
- **Time:** all latencies run in real time until the DEMO time mode is wired.
- **Re-trace and live movement (#114):**
  - `CHASE_RETRACE` re-traces each OPEN operation once `retrace_interval_min` (its KB version's)
    has passed since its last trace (`retrace_due`). New candidates are added, existing ones are
    refreshed, and liens are untouched. The trace uses the dataset profile's visibility lag (§2).
    A candidate the new trace no longer returns (its taint moved on, or fell below
    `min_trace_inr`) keeps its row, which a lien may point at, with taint 0 and no score: it is
    neither ranked nor recommended, and lists last. Its hop, balance and `traced_at` stay those
    of the last trace that found taint there (#323).
  - **Bounded after #263:** the due operations are picked in SQL (the interval per KB version),
    least recently traced first, `FOR UPDATE SKIP LOCKED`, at most
    `DELPHI_CHASE_RETRACE_BATCH` (10) per transaction under a 30 s statement timeout and 16 MB
    `work_mem`, and at most `DELPHI_CHASE_RETRACE_MAX_PER_RUN` (50) per run; the next run
    carries on. Each batch takes advisory lock 56 and the run stops while another holds it.
  - The re-trace refreshes the operation's `metrics` (§6, `chase.metrics`), from each lien's
    `taint_at_approval_paise`, since the re-trace overwrites the candidates' taint. A closed
    operation is never re-traced, so closing stores its metrics, and a ticket that settles after
    the close refreshes them, so a lien placed then still counts (#258 review).
  - `SIM_TICK` step 1 (`sim.tick`, registered when `DELPHI_SIMULATION_ENABLED`) executes the
    ring's due transfers. A mule moves only what its balance holds beyond its PLACED liens (doc 14
    §9), so a liened amount stays put. The tick takes the payers' lien-account locks (class 52)
    before reading their liens, so an approval racing it waits for it. One tick runs at a time
    (advisory lock 62, `pg_try_advisory_xact_lock`): a tick that finds it taken moves nothing and
    the next one carries on, so a funding transfer and the one spending it never run out of
    order. The rows a tick writes are stamped with a clock read after the due rows are locked,
    so a seed committed meanwhile never looks newer than them to the demo reset (#323).
- **Bank effect:** the simulated bank holds liened money back from the ring's live transfers
  (`SIM_TICK`, above). Other debits (a customer's own payments) are not held back yet.

## 6. Metrics (per operation and aggregated)

- `golden_hour_recovery_ratio` = Σ lien amounts PLACED within `golden_hour_minutes` (× time
  scale) of `reported_at` ÷ total reported loss.
- `tracing_delay` = time of the first PLACED lien − `reported_at` (shown in sim minutes).
- `liens_on_non_mule_accounts` (from sim truth, evaluation only) = wrongful-freeze count.
- `amount_frozen_beyond_taint` = must always be 0 (an invariant check).

## 7. UI (Chase screen)

- A graph of accounts (nodes sized by T_now, coloured by p_mule, border = internal vs external)
  and taint flows (edges labelled with ₹), laid out left to right by hop depth.
- A golden-hour timer (sim minutes remaining) and a gauge "₹ recovered of ₹ lost".
- A candidates table: account (masked), bank, hop, T_now, p_present, p_mule, ERV, wrongful
  cost, net, status. Plus an "Approve selected" button.
- Ticket list with statuses. Demo mode adds a live feed of onward transfers made by the mule
  network.

**Implementation (#115, part 1).** `/chase/:id` (`ChasePage`) shows what `ChaseView` carries
today:
- the status, the golden-hour timer and the gauge: the liens placed by the end of the golden
  hour, released since or not, of the reported loss;
- the candidates table, in the server's order (by rank). The recommended candidates without a
  lien are selected by default, best first, up to `max_liens_per_round` (from `ChaseView`; the
  server refuses more with a 422). An account the sweep has not scored yet (`p_mule` null)
  shows "Not scored" as its score and its status, and is not selected by default: its rank
  rests on the fallback score. "Approve selected" and the checkboxes are shown only with
  `chase:write`, and only while the operation is OPEN; the checkboxes are disabled while an
  approval is in flight, and a retry of an unanswered approval reuses its idempotency key;
- the liens, each with its ticket's status.

**Starting from a case (#519).** With `chase:write`, the case console (`/cases/:id`) of a
disposed `RELEASE` case whose payment is `EXECUTED` offers **"Start chase"** (§1 "Manual"). It
asks for confirmation, then posts `{case_id}` and opens the new chase. A refusal (409) shows its
message and the case is read again.

**Closing and releasing (#519).** With `chase:write`, the screen also offers:
- **"Close the chase"**, while the operation is OPEN (§5 step 7). It asks for confirmation, saying
  what stops (tracing and approvals) and what does not (placed liens, tickets already sent);
- **"Release"** on a PLACED lien, of a closed operation too. It needs a reason, and says the amount
  that can move again before it sends.

A retry of an unanswered action reuses its idempotency key. A refusal (409) shows its message and
the operation is read again; the message stays even when the re-read shows the lien already
released or the chase already closed.

The screen re-reads the operation on `chase.updated` and `chase.lien.updated`.

**The graph's data (#115, part 2).** Every trace and re-trace stores its taint flows
(`chase_flows`, doc 17): one row per payment that carried taint onward, with the hop of each
end. `ChaseView.graph` reads them back with the reported payments, so a read never traces again
and the graph matches the stored candidates:
- **nodes** are the accounts the taint reached: the victim's account is hop 0 and the reported
  payments' payees are hop 1. Each node has its bank, whether it is at this bank (`internal`),
  its taint now (the candidate's, else 0) and its `p_mule`;
- **edges** are the reported payments (`reported`), then the onward transfers, oldest first. Each
  has the taint it carried. Its payee is null when the money was cashed out (a reported
  `CASH_OUT` payment too, unless the last trace still holds its taint at the payee (a candidate
  with taint now above zero; a row a re-trace kept at zero for a lien does not count), #383) or is still in flight. A reported payment the tracer also carried
  taint through is drawn once, as reported. The onward transfers, newest first, are the demo's
  live feed.

Each candidate also carries its `bank_code`.

The graph is never read in a write's transaction (#397). A write (start, approve, release, close)
stores its idempotent reply without the graph and commits; the graph is then read in a snapshot
of its own and added to the reply, a replay's too (so a reply stored before the graph existed
gets it, and its candidates' banks, #384). Drawing the graph never lengthens a write or rolls one
back. `GET /chase/operations/{id}` reads the whole view in one read-only REPEATABLE READ snapshot,
so a re-trace committing meanwhile can't mix old flows with new taint (#380).

**The graph on screen (#115, part 2).** `ChasePage` draws `ChaseView.graph` above the candidates
table (inline SVG, no graph library): one column per hop, each column by taint now (most first),
and one last "Out" node for the flows whose payee is null (cashed out or in flight). A node's
area grows with its taint now; its fill runs from the surface colour (`p_mule` 0) to the alarm
colour (1), grey when not scored; its border is solid at this bank, dashed at another. Flows
between the same two ends are one edge, labelled with their total in ₹; the reported payments
are drawn in the warning colour. The candidates table gains a Bank column. Below the liens, the
onward transfers, newest first (the 20 newest shown), are the live feed: each re-read on
`chase.updated` (a re-trace) refreshes it. There is no separate demo-mode switch: every chase
traces simulated payments (A-06), so the feed is always shown once a trace is stored. With no
stored trace yet, neither the graph nor the feed is drawn. Transfers both ways between two
accounts are drawn on two lines, each with its own label. Under the drawing, a visually hidden
list names every flow (reported or onward, masked ends, ₹) as its text alternative (docs/18 §5).

## 8. Inbound side (receiving bank)

Inbound mule detection is handled by `ACCOUNT_REVIEW` cases (doc 09 §1). Chase only acts on
already-moved funds.
