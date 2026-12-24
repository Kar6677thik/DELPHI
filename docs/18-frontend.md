# 18 — Frontend

ADR-0008. React 18 + TypeScript (strict) + Vite, served as static files by the api process at
`/`. All API calls go to `/api/v1` on the same origin.

## 1. Stack

| Concern | Choice |
|---|---|
| Routing | React Router |
| Server state | TanStack Query. SSE events invalidate the relevant query keys |
| Client state | Component state + React context. No global store library |
| Styling | Tailwind CSS + Radix UI primitives (accessible dialogs, menus, tabs, tooltips) |
| Charts | Recharts |
| Graph (Chase) | Inline SVG, no graph library (doc 10 §7): one column per hop |
| Forms | react-hook-form + zod (validated locally; the server re-validates) |
| API types | Generated from `openapi.json` (doc 16), never hand-written |
| Tests | Vitest + Testing Library (components), Playwright (e2e, doc 21) |
| Lint/format | ESLint (typescript-eslint strict) + Prettier |

## 2. Routes and screens

| Route | Screen | Roles | Key contents |
|---|---|---|---|
| `/login` | Login | public | username/password; generic error message |
| `/` | Overview | all | KPI tiles (doc 22 §7), queues summary, recent decisions, active alerts |
| `/phone` | Mock phone (presenter view) | `demo:drive` | Left: phone frame (persona picker, payee list, amount, pay button, probe screens per `ui` type, decision screens). Right: live DELPHI panel (hypothesis bar, candidates, decision). Toggle "Phone only" for the judge projector |
| `/guardian` | Guardian monitor | all | session list (live via SSE), filters, unexplained flag |
| `/guardian/:id` | Session detail | all | evidence trail, candidates table per step, decision and risk table, baseline comparison, DD pack link |
| `/cases` | Case queue | all | sortable table: SLA countdown, type, protocol, leading hypothesis, expected loss, campaign |
| `/cases/:id` | Navigator console | all (write: `case:write`) | doc 09 §2 layout |
| `/cases/:id/dd-pack` | DD pack (printable) | all | print stylesheet; browser "Save as PDF" |
| `/campaigns`, `/campaigns/:id` | Campaigns | all | F3 stage strip, shared entities |
| `/chase/:id` | Chase | all (write: `chase:write`) | doc 10 §7 |
| `/scout` | Typology Scout | all (write: `fde`) | queue size, run button, clusters with distinguishing features |
| `/scout/drafts/:id` | Typology draft editor | all (write: `fde`) | metadata form, likelihood row editor with live normalisation and ESS picker, source enablement, backtest report, shadow progress, promote/reject |
| `/kb` | KB versions | all | version list with status and lineage, diff viewer, export, rollback (promotion is on the draft page) |
| `/kb/questions` | Question bank review | all (write: `fde`) | pending variants side by side with the English original; approve/edit/reject; withdraw an approval no batch holds yet |
| `/learning` | Learning | all | learning runs and diff reports, OPE table, probe yield chart with alerts, trace analytics |
| `/evaluation` | Evaluation | all (run: `admin`) | results table B1/B2/DELPHI with CIs, charts |
| `/admin` | Admin | `admin` | users, datasets, sensing training, demo story runner, demo reset, jobs |

**Question bank review (#110):** `/kb/questions` lists `GET /question-bank/variants?status=PENDING_REVIEW`
oldest first, 100 at a time with "Load more" (`next_cursor`), one card per draft: the probe and language, an "AI-drafted" badge for the
model's drafts, and the ACTIVE KB's English original (text and options) beside the draft, each
text and option marked with its `lang`. An FDE approves, edits the question then approves, or rejects each
one (`POST …/review`); Edit is disabled while a review is pending. A refused review (409, 422)
shows the problem on its card, and the page keeps that card, message and all, through any other
refresh (another card's review, a `job.updated`) until the reviewer presses "Refresh the queue";
also when the refusal arrives after such a refresh has already taken the card away. "Draft new variants" picks one of the
ACTIVE KB's question probes (its sources with `question: true`; if the KB changes and drops
the one chosen, the first one is chosen) and languages and starts
`LLM_QUESTION_VARIANTS`; the page follows that job (`GET /jobs/{id}`, with "Check again" if it
can't be read), says when it ends (a failed one with its error, since an FDE can't open Admin →
Jobs), and refreshes the lists then. Not every `job.updated` does (#308 review). Draft stays
disabled while that job runs, one drafting job at a time. "Approve batch" counts what the server says the batch would take
(`status=APPROVED&included=false`, "more than N" when there's a next page), lists those
variants (probe, language, text; 100 at a time with "Load more", #450), and makes the
CANDIDATE, named in its result (the KB page lists it).
"Promote a batch" (#522) lists the batches nobody has decided yet, read from the server: the
CANDIDATE versions that `status=APPROVED&included=true` variants name. Promoting asks for
confirmation, naming the version it retires, then sends `POST /kb/versions/{id}/promote`. A batch
whose parent is no longer ACTIVE says so and offers only "Reject version N"
(`POST …/reject`), which sends its variants back to wait for a new batch (docs/07 §9). Until that list has loaded it says it is counting; if it can't
be read, even on a re-read with an older count at hand, it shows the problem with "Try again",
and the button stays disabled (never a "0", nor a stale count). "Draft" and "Approve batch" keep their
`Idempotency-Key` until the request works: pressing again after a failure (a lost response)
sends the same key, so the server replays the first result instead of starting a second job or
candidate; a success or a different request takes a new key. For "Approve batch" the request is
the set of variants the page counted as waiting: once that set changes, pressing again is a new
batch. A failed batch that leaves nothing waiting may have gone through, and the page says to look
for a new CANDIDATE on the KB page. Each waiting variant has "Withdraw" (#374, docs/07 §9): it
asks why, and "Withdraw the approval" stays disabled until there is a reason (the API requires
one), then sends `POST …/review` `{decision: WITHDRAW, reason}`. The variant becomes REJECTED and
leaves the batch. A refusal (409: a batch holds it now, or it was withdrawn already) shows on its
row with "Refresh the list"; like a refused review card, the row and its message stay through any
other refresh until that button is pressed (#450), and only the variants the server lists are
counted or batched. The question probes come from the
ACTIVE version, found by reading `GET /kb/versions` page by page until it turns up.
Everyone with `view` reads the queue; the controls render only with `fde`.

**The evaluation page (#125):** `/evaluation` shows the newest run of `GET /evaluations` (or one
chosen from the list). The list reads 20 runs a page, newest first; "Load older runs" follows
`next_cursor` and adds the next page, so every stored run can be chosen, and the run already
chosen stays chosen (#342). The page shows:
- the doc 22 §4 metrics for B1, B2 and DELPHI, each "value [low, high]" (95% CI), with "∞" for an
  unresolved hold's resolution time and "n/a" where a metric is undefined;
- the ablations' table, DELPHI's information yield per probe, and the caveats;
- the markdown report's download (`GET /evaluations/{id}/report`).

An admin runs one on the `test` profile, and the page follows the job until its results show.
Below the tables, the doc 22 §6 charts (Recharts): genuine-hold rate against fraud recall, the
median and p90 resolution times, DELPHI's yield per probe, and label coverage. Each is a figure
with a caption and a `role="img"` label that states its values; the charts take no keyboard focus
(the figure is one image to assistive technology), and every value is also in the tables.

**Learning (#122):** `/learning` shows the investigator trace analytics (doc 09 §5) from
`GET /learning/trace-analytics?days=`, over the last 7, 30 (the default) or 90 days, with the
window's dates in IST:
- three figures, each with what it counts: the agreement rate with the console's top-ranked
  source, the share of cases that stalled (with the stall threshold), and the uncertainty
  reduced per investigator minute (bits over evidence minutes);
- the order heatmap: a table with a row per source (most requested first) and a column per
  position in the case, up to the furthest one requested. The last column reads "N+" when it
  pools later requests. Each cell shows its count; its shade (one hue, the accent) only repeats
  it;
- the longest stalls, each linking to its case, and the median time to disposition by case type.

A window with no investigator activity says so instead of showing empty tables. The api caches
each window for 60 s (doc 12 §6), so the page doesn't refetch sooner.

**Off-policy evaluation (#521):** below the runs, `/learning` shows `GET /learning/ope`: one row
per policy (the logged one first, as "Logged policy (what ran)"), with the estimated gain in bits,
its 95% interval, the ESS and the support coverage. An UNSUPPORTED row reads "Unsupported by
logged data" and an INSUFFICIENT_DATA row "Insufficient data (ESS x, needs the minimum)", with no
interval (doc 12 §3). Under the table: which run built it (IST), how many rounds it read and left
out, the rebuild mismatches, and the targets not in it yet. Before any run built one, the section
says so. The query sits under the runs' key, so a run that ends refreshes it.

**Learning runs (#520):** above the traces, `/learning` lists `GET /learning/runs`, newest first,
20 at a time with "Load more runs". Each row has the date (IST), the version the run built on, its
subjects, the rows it changed, the held-out log loss (parent → candidate, or "Not scored") and the
candidate with its status now.
- "Report" opens the diff report (`GET /learning/runs/{id}`): what was read, held out and skipped,
  both losses, the 20 rows that changed most (each outcome's probability before and after, the
  change in bits, the observations) and the selection-bias note.
- "Run learning" (`fde`) sends `POST /learning/runs`, follows the job, reads the list
  again and says which of the listed runs it was (by its `job_id`), or that it isn't listed. A
  retry after a lost answer reuses its idempotency key.
- "Promote" and "Reject" (`fde`), on a run whose candidate is still a CANDIDATE, ask for
  confirmation (a rejection says that a newer candidate built on this one keeps its learning,
  doc 12 §2), then post `POST /kb/versions/{id}/promote` or `…/reject`. The server's guard
  decides whether a promotion needs an override reason (doc 12 §2): a `409 LEARNING_GUARD` shows
  its message and opens the reason field. Any other refusal shows its message, and the runs are
  read again.

**Probe yield (#520):** below the runs, `/learning` draws `GET /learning/probe-yield` (doc 12 §5):
one small line chart per source, its daily mean yield in bits over the window's UTC days. Sources
degraded today come first, then those with an earlier alert. Each chart has its own scale from
zero, since a source drifts against its own baseline. A day without completed runs is a gap. Each
degraded day has a warning-coloured diamond (on the axis when the day had no runs), and a line of
text says how many days were degraded
and the last one's two means, so no alert is shown by colour alone. "Show the figures" lists every
day's runs and yield. The charts take no keyboard focus; each is one `role="img"` with a summary.
They load as their own chunk; if it can't load, only this section says so, with "Reload the page".

**Typology Scout (#118 PR 3):**
- `/scout` shows the unexplained items waiting (`GET /scout/queue`, counted up to one small page
  of 50, then "50+"; there is no count endpoint), "Run the Scout now" (`POST /scout/runs`, `fde`),
  and the clusters (`GET /scout/clusters`, newest first, 50 at a time with "Load more", so an
  older draft stays reachable): suggested name, size, the top three distinguishing features
  (cluster mean vs the rest), when it was found (the date in IST), and a link to its draft with
  the draft's status. Once `LLM_TYPOLOGY_DESCRIPTION` has written a cluster's suggestion
  (#530), the name is its name, with its description labelled "AI-written" or "Template";
  until then it is the run's template name. `scout.cluster.updated` refreshes the list. The
  run's own job is followed (`GET /jobs/{id}`) and the page says when it ends. If the job can't be read (after the usual retries), following stops, and the page shows
  why and offers "Check again", which picks the following back up.
  "Show the items waiting" (#525) lists that first page, oldest first: the item, when it entered
  the queue (IST) and its P(unexplained). An `fde` engineer dismisses one with a reason
  (`POST /scout/queue/{item_id}/dismiss`, audited, its own `Idempotency-Key`); the item leaves
  the queue and the count is read again. A 404 says the item had already left the queue, a 409
  that another engineer dismissed it first.
- `/scout/drafts/:id` is the draft editor (doc 11 §3–4):
  - the display name, key, description, colour and open mass share. A colour nobody chose is
    never sent (the picker shows a neutral grey, "None chosen yet"). The open mass share is always
    sent: an empty field ("Server default") sends `null`, which puts the API's default (0.5) back;
    any value from 0 to 1 is accepted;
  - one row per likelihood source: the outcomes (named from the ACTIVE KB) take weights that are
    shown normalised as you type; the confidence picker sets the ESS from the ACTIVE KB's
    `elicitation.confidence_ess` (Low, Medium, High; a cluster's empirical ESS shows as its own
    option);
  - **Edits survive the server.** The editor is keyed on the draft, not its version, and keeps
    unsaved edits with the *revision* they started from. A backtest bumps only the version: the
    new report shows, and the edits and Save stay as they are. A save (anyone's) bumps the
    revision: with nothing unsaved it just shows through; with edits, a banner says the draft
    changed on the server and offers "Reload the draft (discards your edits)", and Save is
    disabled until then. A failed background re-read keeps the editor and its edits, and says so.
    A Scout run can supersede a CANDIDATE without a new revision: the form turns read-only, and
    edits still on it are named as unsaved, with "Discard your edits and show the draft as
    stored".
  - "Save as revision N" sends the normalised rows with `If-Match` set to the draft's current
    `version` as last read from the server (not the edits' starting one).
    A 412 says someone saved in between and offers the reload; a 409 (e.g. RUN_SCOUT superseded
    the CANDIDATE) makes the form read-only; a 422 shows the KB rules the save breaks (`errors`),
    and the draft's current issues show above the form. A SUPERSEDED draft says it is kept for
    the audit trail and is read-only. Without `fde` every input is disabled;
  - the backtest: "Backtest revision N" (`fde`, only for a DRAFT or BACKTESTED draft without
    issues; it replays the KB's `scout.lookback_days`). The answer says whether a new run started
    or one of this revision is already queued, running or done (`created`, `status`), and the
    run's job is followed until it ends (with the same "Check again" if it can't be read). A job
    that ended without a new report says why: it skipped (`result.skipped`), or it replayed but
    found the draft changed before its guarded write (`written: false`). A
    save starts the section afresh, so an earlier revision's run status never shows. The
    report: items it now explains, labelled precision, genuine payments disturbed, the
    unexplained rate before and after, the decision changes and the limitation. A report for an
    older revision is marked stale.
  - Only CANDIDATE, DRAFT and BACKTESTED drafts can be edited. `scout.cluster.created` refreshes
    both pages; a job either page started refreshes them when it ends. Not every `job.updated`
    does (a `SIM_TICK` runs every few seconds).
  - **Shadow and promotion** (#119, doc 11 §5–6), below the backtest: where the draft stands
    in words; "Put revision N in shadow" for a draft backtested at its current revision;
    "Promote to the KB in use" while it is in shadow, with the server's reason when refused
    (four-eyes, too few shadow evaluations, a stale parent); "Recreate on current ACTIVE" (doc 07
    §1, #352) instead of Promote while the shadow version's parent is no longer the version in
    use, saying which version it was built on; a link to its KB version; and
    "Reject the draft", enabled once a reason is typed. Actions are `fde` only.
  - Promote and Reject ask for confirmation first, as the police alert does. Promote names the
    version it retires and the one taking over. Reject says that a draft in shadow takes its
    shadow version with it. Promote is disabled, with a line saying why, for an engineer who
    edited the draft (four-eyes; the server checks it too). An open draft in shadow is re-read
    like the others, so another engineer's promotion shows.
  - **Sources to enable** (#525): each source the KB in use has switched off, with a checkbox
    (once the typology has a key). Enabling one adds its row to the likelihood rows (from even
    odds, at the ESS of the KB's rows for it) as the new typology's row; the save sends
    `enabled_sources` with the KB's rows for every other hypothesis and that row. Switching it
    off sends it no more. Before the KB in use is read, a save leaves `enabled_sources` as stored.
  - **The shadow's progress** (#525), in the shadow section while the draft has a shadow version
    (`GET /typology-drafts/{id}/shadow-report`, re-read with the draft): the Guardian sessions
    evaluated against `minimum_sessions` as a bar, with how many more before a promotion (case
    updates are named apart, as they don't count); the agreement with the KB in use, the
    subjects the new typology explains and those decided differently, the latest of which open
    as a list; and the sources enabled only in the shadow, which were never asked yet.
  - **F3 stages and contexts** (#525): a checkbox for each, in the KB model's order. A draft
    that names no contexts shows the server's default (outbound payment). Both are always sent.
  - **The loss block** (#525): per decision profile, each decision's base (₹), rate and whether
    vulnerability scales it. Until a cell is edited it is APP_INVESTMENT's from the KB in use,
    and the save sends `loss: null`, so the server keeps copying it. An edit makes it the
    draft's own and the save sends the whole block. "Use APP investment's block again" puts the
    copy back.
- `/kb`: a RETIRED version that was once ACTIVE (`activated_at` set) shows a "Roll back" card
  (`fde`). It takes a reason, then "Roll back to vN" asks for confirmation, naming the version it
  retires, before it posts `POST /kb/versions/{id}/rollback`. The action stays pending until the
  versions are read again, so a second click cannot post it twice.

**The case queue (#97):** `/cases` lists the first page of `GET /cases`, soonest SLA first: the SLA
countdown (it ticks, rounds up, and takes "SLA breached" from the server's `sla_breached`),
the leading hypothesis's display name (linking to the case console, `/cases/:id`), type,
protocol (a Coercion badge), the amount at stake (`MoneyText`) and status, with loading, empty
and error states. `case.opened` and `case.updated` invalidate the `['cases']` queries
(`lib/liveQueries.ts`, the first SSE → query-key map), and so do the chase's events, for the DD
pack's liens and tickets (doc 09 §7). The sort, the "Past SLA only" filter, the expected loss
and the campaign filter are below, under the case console (#105).

**Campaigns (#107):** `/campaigns` lists the live campaigns from `GET /campaigns`, highest
`rank_score` first, 50 at a time with "Load more" (`next_cursor`, as on `/guardian`): the leading
hypothesis (a link), the F3 stage strip, the case count, the total expected loss and the
vulnerable victims. `/campaigns/:id` (`GET /campaigns/{id}`) shows the strip,
the totals (cases, vulnerable victims, expected loss; not `rank_score`, a paise-scaled weight
that would read as a sum of money), the shared infrastructure (each entity's kind, value and case
count) and the cases, oldest first (opened times in IST), each linking to its console. With
more cases than the detail holds (200), it links to `/cases?campaign_id=`. A campaign that merged
says so and links to the one that took its cases.
- **The F3 stage strip** is four segments in kill-chain order, filled up to `f3_stage_max`, with the
  stage in words beside it (and in its accessible name). While `f3_stage_max` is null, which in the
  PoC is always (doc 05 §5, TD-18), it reads "F3 stage not known yet", never an empty chain; in a table row (compact) it reads
  "Not known yet".
- `campaign.updated` refreshes the campaign queries and the case queue (its campaign column).

**M5 case queue and Navigator console (#105):** `/cases` gains an order control (soonest SLA,
highest expected loss or newest, `GET /cases?sort=`), a "Past SLA only" checkbox
(`sla_breached=true`: the server decides which, #529) and an "Expected loss" column: the loss of
the case's `recommended_decision` in its `risk_by_decision`, which the backend stores from the
moment a case opens (#208), and "—" for a row without one. The "Campaign" column links a case
to its campaign ("—" for none; the link's accessible name names the case), and
`/cases?campaign_id=` lists one campaign's cases (#107). The queue loads 50 at a time with
"Load more", so every case of a large campaign can be reached. With `case:write`,
"Open an account review" opens a form (#518, `POST /cases`): the account's id and why it needs a
review. Opening it goes to the new case's console. A refusal (an unknown or another bank's
account, a review already open) shows its message and keeps what was typed. On both lists a failed "Load
more" keeps the rows already loaded and shows the error beside the button, which stays to
retry; only a failed first page replaces the list with the error. A polite live region
announces the loaded count ("51 cases loaded, more to load.") without moving focus (#299).
`/cases/:id` follows doc 09 §2 from `GET /cases/{id}`:
- the posterior `HypothesisBar` and the `RiskTable`;
- the "Evidence sufficient — recommend {decision} (expected loss ₹X)" banner while
  `evidence_sufficient` and not disposed;
- the next-best-evidence rows in the server's order, with the "Protocol" badge, minutes, "X% of
  remaining uncertainty" and net value. "Fetch" posts the evidence request; the outreach call
  opens a form for its outcome (the KB source's `outcomes`) and note;
- "What would change my mind";
- one `EvidenceCard` per record, whose narrative is labelled "AI-written summary" (`LLM`) or
  "Template summary". Its `[record_id]` citations render as chips that scroll to, focus and
  highlight that record's fact table (a citation to a record not on the page is plain text).
  Facts named `*_paise` show as ₹ and `*_share` as a percentage;
- loading and error states; a disposed case shows "(decision taken)" in the risk table and
  neither the banner nor the next-best evidence;
- the disposition panel. Its decisions are the keys of `risk_by_decision`. CONFIRM_FRAUD names
  a typology (the case's fraud hypotheses, most likely first, then FRAUD_OTHER). Confidence is
  1–5, and an override needs a rationale of at least 20 characters.

**Start chase (#519).** A disposed `RELEASE` case whose `subject_payment_status` is `EXECUTED`
shows "Start chase" to a user with `chase:write` (doc 10 §1 "Manual"). It asks for confirmation,
then posts `POST /chase/operations {case_id}` and opens `/chase/:id`. A 409 shows its message and
reloads the case. No other case shows the button.

Without `case:write`, the fetch buttons are disabled and the disposition form is replaced by a
note. Every POST sends a fresh `Idempotency-Key`; the disposition sends the ETag the console was
showing as `If-Match`. On 412 the panel shows "This case changed — reload" with the fields that
changed (status, leading hypothesis, recommendation, evidence count, disposition), and locks the
form until "Reload". `evidence.narrative_ready` invalidates the `['cases']` queries, like
`case.*`.

**The police alert in the console (#209):** a coercion case's console shows its police alert
draft (doc 09 §6) under the header: its status ("Draft, not sent", "Sent (simulated)" or
"Discarded", with who acted, "you" for the signed-in user, and when), the victim's pseudonym, the
amount, channel, beneficiary account and payment time, and once sent the evidence it carried.
With `case:write`, Send and Discard each ask for confirmation first, then call
`POST /cases/{id}/police-alert/{send|discard}`. The answer replaces the case and its ETag. A 409
(someone acted first) says so and reloads the case. A case without an alert shows nothing.

**Console view events and the DD pack page (#264):** the console sends the investigator's view
events (doc 09 §5) through `api/traces.ts`. It queues them and sends at most one batch per 5 s to
`POST /cases/{id}/trace-events` (at most 100 events per batch), plus whatever is left when the
console unmounts. A failed send is dropped: analytics never block the console. The events:
- `CASE_VIEWED` once when the console opens;
- `EVIDENCE_VIEWED` and `WCMM_VIEWED` the first time an evidence card or "What would change my
  mind" is at least half on screen (`IntersectionObserver`; without it, when shown). Each counts
  once per page;
- `NARRATIVE_EXPANDED` each time the investigator opens one of a narrative's citations, for the
  narrative's record.

The console links to `/cases/:id/dd-pack`. That page reads `GET /cases/{id}/dd-pack` with field
checks, which records `DD_PACK_VIEWED` on the server. It shows "Complete" or "Incomplete", then
the case summary when the case has evidence (#530): its text labelled "AI-written summary" or
"Template summary", each citation shown as its record's source, or the note that it is being
written or could not be written. `case.updated` refetches it once written. Then come
the nine sections in order: each with "Required" or "Optional" ("· missing" for an empty required
one), its note, and its content as tables, lists and text, or "Not applicable". "Print or save as
PDF" prints the page, with the app's navigation and the page's buttons left out of print. "Open
the printable page" opens the server's HTML version.

**The knowledge base, read-only (part of #119):** `/kb` lists `GET /kb/versions` (status, change
summary, "From vN" lineage) and opens the ACTIVE version, or the one in `?v=`, which is fetched on its own even when it is
older than the listed page (#361). For it: the
hypotheses with their descriptions (and the open-world Unexplained), every source grouped as
passive checks, questions asked of the customer, and investigator evidence, each with its
**separation** (the equal-weight Jensen–Shannon divergence of its likelihood rows, in bits: how far
apart the explanations' predicted answers sit). The chosen source shows its description, its
approved English question, and its likelihood table (outcome × hypothesis, washed in the
hypothesis colour); choosing an answer shows the belief that answer alone would leave from even
odds, with each hypothesis's factor against its even share. That is an explainer, not the engine's
update (which starts from the session's prior). A version with a parent shows `GET …/diff`;
"Export as YAML" downloads `GET …/export`. The "Roll back" card is described with the routes above.

**Admin (#231):** `/admin` opens with one readiness line, then a strip from `GET /status`: the
dataset (with the seeding progress while it is made) and each sensing model's ACTIVE version,
marked "below its gate" when it is in `models_below_gate`. "Set up the demo" queues a dataset
(`POST /admin/datasets`, the profile chosen) and a retraining (`POST /admin/sensing/train`,
disabled without a dataset), each with a fresh `Idempotency-Key`; a 409 shows as a problem alert.
"Audit chain" runs `GET /admin/audit/verify` only on a click, because it reads every entry: it shows
"Intact" with the entries checked, or "Broken" with the first bad entry. "Jobs" lists `GET /jobs`
newest first, filtered by status and type, 25 more at a time: type, status (a live mark while
running), progress, tries, when it was queued, how long it took, and the error. A `TRAIN_SENSING`
job also names each kind it left on its previous model, from its result's `not_trained` (with
the reason, such as a refused activation) and `skipped` (#477). A FAILED job has
"Retry" (`POST /jobs/{id}/retry`). `job.updated` invalidates the `['admin']` queries. "Users"
lists `GET /admin/users` (the signed-in admin marked "you"): a role select, "Disable" / "Enable"
(never offered on your own row) and "Reset password" each send `PATCH /admin/users/{id}` with the
row's `version` as `If-Match`; a 412 or the last-admin 409 shows as a problem alert and the list is
re-read. "Add a user" posts `POST /admin/users` (username pattern, display name, a password of at
least 12 characters, role). "Demo stories" lists S-1 and S-2 (#101): "Autoplay" queues
`POST /admin/demo/scenarios/{story}/run` with `mode: autoplay` (disabled until the dataset and
models are ready) and points to the Guardian monitor; "Play on the phone" opens
`/phone?story=S1`. "Reset the demo" asks first ("Yes, reset" / "Keep it"), then posts
`POST /admin/demo/reset` with an `Idempotency-Key` and reads the `DEMO_RESET` job each second
until it finishes: the rows removed and accounts restored, "another reset was already running"
for a `skipped` result, the job's error if it failed, and a warning to restart the api and the
worker when `restart_needed` (the processes load the ACTIVE KB at start-up). It is disabled
without a dataset.

**M4 Guardian screens (#100):** `/guardian` lists `GET /guardian/sessions` newest first, 50 at a
time, with "Load more sessions" while `next_cursor` is set: start time (linking to
`/guardian/:id`), amount (`MoneyText`), the leading hypothesis's display name (from each row's own
pinned KB version) with an "Unexplained" badge, status, decision and the B1 / B2 verdicts (B2's
middle band reads "OTP step-up"). Filters: status and mode (from the schema's enums), decision
(the ACTIVE KB's `GUARDIAN_PAYMENT` decisions) and "unexplained only". `/guardian/:id` shows the
decision with its terminal reason (a customer cancel shows the reason alone), the
`EvidenceTrail` (a table: the prior, then each completed probe with its outcome, giving the share
of the leading hypothesis after it and the change in points; "No observations yet." when there are
none), the `RiskTable`, the baseline comparison (B2's `OTP_STEP_UP` reads
"released if the OTP passes"), one `CandidatesTable` per planning step and the DD pack link.
Hypothesis names and colours come from the session's pinned KB version (`GET /kb/versions/{id}`,
fetched once per version). The candidates come typed as `ProbeCandidateView` (#198); only the
KB content is still read with field checks, not casts, as the api types it as an open object.
`guardian.session.updated` and `guardian.session.decided` invalidate the `['guardian']` queries.
The session detail also shows the current belief as the Oracle (`BeliefView`, as on the phone's
live panel) with the posterior bar beneath; where WebGL is missing, the bar alone. In-flight
rows on `/guardian` carry a live mark; decisions are toned (release green, review amber, holds
and declines red) and always named in text too.

## 2a. Design system: "data terminal", dark (#99)

DELPHI is a monitoring tool read in long sessions, so it is dark and quiet: colour belongs to
data (the hypotheses' hues, a status), never to chrome. The tokens live in `src/index.css`:

- **Ground and surfaces.** A near-black ground (`#171719`), cards one step darker (`#131217`),
  separated by tone, not by lines or shadows. Text is white, with two greys (`#bdbdc0` soft,
  `#8a8c92` muted) that both pass 4.5:1.
- **One selection mark.** The active navigation item, and every other selection, is a 1px line
  in the accent (`#4a8ad6`) exactly as wide as its label. The primary action is inverted (a white
  pill with dark text). No gradients, glows, glass or tinted icon chips.
- **Type.** Public Sans for text, and IBM Plex Mono for every figure that stacks or updates
  (probabilities, ₹ amounts, bits, timers). Both are self-hosted (`@fontsource/*`), because the
  CSP is `default-src 'self'` (doc 19 §4).
- **Hypothesis colours** come from the KB (doc 07 §4). They are set for light paper, so the UI
  draws each at the same hue lifted to at least 60% lightness (`forDark`); the KB is unchanged.
- **Existing screens.** The classes the M4–M5 screens were written with (`slate-*` and the pale
  tints) are mapped onto this palette in `index.css`, so those screens are dark without being
  rewritten. New screens use the role names (`bg-surface`, `text-muted`, `text-accent` …).
- **Shell.** A labelled sidebar on the ground with DELPHI's mark and scope; on a phone it folds
  into a 48px bar with a menu sheet.

**The mock phone (`/phone`).** A drawn handset (status bar, camera island, side keys) hosts the
customer's bank app. That app is deliberately its own white-on-black look, not DELPHI's chrome.
Each probe `ui` type has its own screen (doc 08 §4); the protective hold turns the whole screen
paper-white with a red shield (doc 08 §7). The DELPHI side leads with the leading hypothesis's
share as the largest figure and the posterior as a tall bar, then what the customer said, why
this question (the candidates) and the risk table. "Phone only" shows the handset alone on black
for the projector (Escape returns). The phone's requests and personas use the generated types;
the phone stream's events (doc 16 §3) are typed by hand in `src/api/phone.ts` from doc 08 §4,
since an SSE body has no OpenAPI schema.

**The phone's own call and shared screen (#575).** Both are simulated on the handset, and
neither ends the other. They keep running while the customer uses the bank app, which stays as
they left it underneath.
- **A call.** A floating button beside the bank app's name starts an incoming call. It rings
  over the bank app until it is accepted or declined, and is never answered by itself. An
  accepted call has its own screen (length, mute, speaker, end) and a green indicator in the
  status bar that reopens it. The callers' numbers are ones no Indian mobile subscriber can have.
- **Screen sharing.** Quick Settings (swipe down from the status bar, or press the battery) asks
  before it starts, and stops it. While it runs, the status bar shows it and the screen has a
  coloured edge. The browser is never asked to capture anything.
- **Who calls next** is also set in Quick Settings: an unknown number (the default) or a saved
  contact.
- The Theatre's phone has neither. Opening the call's screen is not an app switch: a question's
  `visibility_hidden_count` still counts only the browser's own (doc 08 §4).

**Adding a beneficiary (#578).** In free play, "Pay to" starts with "Add beneficiary": what the
customer calls them, then a UPI ID, or a bank account (the holder's name, the account number twice
and the IFSC). Each field is checked for its form. The new beneficiary joins "Pay to" under that
name and is selected, with UPI or IMPS as the channel. The page keeps it until it is reloaded; the
API saves no payee.
- **A UPI ID** is sent as `new_payee` (doc 16), which the bank resolves when the customer pays. One
  that no account has is refused then.
- **A bank account** is paid to a stand-in, another demo customer's account, and the form says so:
  the demo bank stores no account numbers or IFSC codes. What was typed stays in the browser.

**What the bank app's SDK reports** comes from the phone itself; nothing beside it sets a signal:
- **the call:** no call (also while it only rings), on a call with an unknown number, or on a call
  with a contact;
- **the shared screen:** sends both flags, remote access and screen share;
- **a paste:** pasting (or dropping) the UPI ID or the account number when a beneficiary is added
  sets `paste_on_account_field` on every payment to them. Emptying the field, or typing over
  the whole of it, clears that;
- **the rest of the typing,** which a browser cannot see: natural, or what a story's script says.

The payment carries these as its telemetry (doc 08 §5), with the session's real length from the
moment the form opened. Each value sits clearly on one side of the KB's classifier thresholds
(a 20 s dwell, a cadence z of 3.0), so CALL_STATUS, DEVICE_POSTURE and SESSION_BEHAVIOUR observe
what happened on the phone. The default is calm: no call, no shared screen, natural typing.
Choosing another customer, or free play, starts from a calm phone.

**Interactive stories.** The **Story** select (or `?story=S1`, from Admin) queues the story's
`DEMO_STORY` job in `mode: interactive` and reads `GET /jobs/{id}` each second until it
finishes. The job's result names the story's customer and the payment: the phone switches to
that customer, the form starts filled in (the story's payee, shown as "New payee" when it is not
saved; its amount, channel and device, S-2's being the new phone the job staged), and the phone
starts where the story's scripted telemetry puts it. A scripted call rings: S-1's phone shows the
unknown caller, and the presenter accepts it before paying. The presenter can still change
anything, then pays and answers as the customer. A failed job shows its error.

**The Theatre (`/theatre`).** The judges' view, full-screen on black and outside the app
shell. It is the one place the quiet rules above give way to spectacle (bloom, light,
motion), and it stays honest: what moves is the engine's numbers.

- **The Oracle** (`src/theatre/Oracle.tsx`, three.js through React Three Fiber, loaded only on
  this route) draws the posterior as 4,000 particles, one well per hypothesis and Unexplained at
  the centre.
- **Each particle is 1/4,000 of the probability.** On an update only the surplus flies, on
  curved paths, from the wells that lost mass to those that gained it. A decision sends a
  shockwave out of the winning well.
- **Around it:** the customer's phone on the left, what DELPHI weighs on the right (candidate
  questions by net value, or the expected loss of each decision) and a caption per step.
- **Act 1 (S-1) plays `src/theatre/replays/s1.json`.** That file is the real engine's run on the
  ENG-S1 golden fixtures, generated by `backend/tests/golden/s1_replay.py` and pinned by
  `test_theatre_replay.py`, so it cannot drift from the engine. It also serves as the
  live-demo fallback.
- **Presenter keys:** space pauses, the arrows step, R restarts. `?step=N&paused` opens at a
  step.

## 3. Shared components (single implementation each)

- `HypothesisBar`: horizontal stacked bar. Fixed colour per hypothesis (doc 07 §4). Every
  segment ≥ 4% shows its label and percentage; smaller segments are grouped into "other" with a
  tooltip.
- `EvidenceTrail`: one row per observation (the prior, then each probe with its outcome), the
  share of one hypothesis after it as a bar in its KB colour and a percentage, and the change in
  points from the row before. It follows the leading hypothesis, so a step's effect reads as one
  number, not as a change in stacked segments.
- `CandidatesTable`: source, eligible/reason, cost ₹, VoI ₹, net value ₹, settle %, selected
  badge (GREEDY/EXPLORE + propensity).
- `RiskTable`: decision → expected loss ₹, lowest first, with one row highlighted and marked in
  text: "(decision taken)" once the session or case has a decision (a fail-safe decision need
  not be the lowest-risk one), else the lowest-risk row as "(recommended)".
- `EvidenceCard`, `NarrativeWithCitations`: citations render as chips that scroll to and
  highlight the fact row.
- `MoneyText`: formats paise as ₹ in the Indian grouping (₹4,80,000.00); `sim` durations show
  in sim minutes.
- `ProblemAlert`: renders an RFC 9457 error with its `code` and `request_id`.
- `RoleGate`: hides or disables write controls by permission (the server enforces them anyway).

## 4. UI state rules

- Every data view models `loading`, `empty`, `error` and `success` explicitly (finite-state UI,
  EFG §26).
- Mutations show pending state and are disabled while in flight. On `412 VERSION_CONFLICT`, show
  "This case changed — reload" with a diff of what changed.
- SSE connection status appears in the header (connected / reconnecting).
- The phone shows probe screens in the persona's language, using the variant text sent by the
  server. App chrome is English only.

## 5. Accessibility

WCAG 2.2 AA: keyboard-operable everything, visible focus, labels on all inputs, contrast ≥ 4.5:1,
no information by colour alone (hypothesis bars carry text labels), `aria-live="polite"` for
decision announcements. Playwright runs `@axe-core/playwright` on every route (no serious or
critical violations).

## 6. Performance budget

Initial JS ≤ 300 KB gzipped, via route-level code splitting (the Chase graph and charts are lazy
loaded). LCP ≤ 2.5 s on the demo server from a residential connection.
