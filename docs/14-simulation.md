# 14 — Simulation: synthetic bank, scenarios, responses, labels

Research §12 ("Data"). Module `delphi.sim`. The simulator is a first-class deliverable. Research
§17.5 notes that an APP scenario generator with a probe-response model is itself a contribution.

## 1. Principles

1. **Deterministic.** Everything is driven by `numpy.random.Generator(PCG64(seed))`, with
   independent sub-streams per component (`SeedSequence(seed).spawn`). Streams whose draws must
   not shift when other streams change are keyed by name instead (`delphi.sim.rng.keyed_rng`):
   the response-model freeze (§5.2) and the label draws per payment (§7). The same profile and
   seed produce byte-identical datasets. A test checks the SHA-256 of a canonical export of the
   `test` profile.
2. **Ground truth is quarantined** in the `sim_truth` schema (doc 17 §2). Product code never
   reads it.
3. **The simulator's truth is not the KB.** The response models (§5) are deliberately different
   from KB v1's likelihood tables, so the learning loop has something real to learn and the
   evaluation is not circular.
4. **Every number below lives in `backend/src/delphi/sim/config/*.yaml`**, versioned as
   `generator_version`.
5. **Realistically hard for the prior** (#166, owner decision). No single payment feature
   separates any fraud class from GENUINE above an AUC of 0.90 on `eval` (max(AUC, 1 − AUC),
   per feature and class). The prior's overall macro AUC is reported, not gated: what separability
   remains comes from combinations of signals that each overlap genuine behaviour, and lowering it
   further would take unrealistic genuine spending or changes to the calibrated rates here.
   `scripts/prior_separability.py --profile eval` measures both; v16 has a maximum single-feature
   AUC of 0.871 and a macro AUC of 0.984 (CHANGELOG).

## 2. Dataset profiles

| Profile | Customers | History days | `no_complaint_maturity_days` | Live/eval window | Seed | Use |
|---|---|---|---|---|---|---|
| `test` | 200 | 21 | 7 | 3 days | 1 | CI integration and E2E tests (< 30 s to generate) |
| `demo` | 2,000 | 150 | 60 | open-ended live window | 20261031 | Deployed demo (personas included) |
| `eval` | 20,000 | 150 | 60 | 30 days | 7 | Evaluation harness (doc 22) |

**Deterministic ids.** Every entity the generator creates (customers, accounts, payments, …)
gets a UUID derived from the profile's RNG stream (`uuid.UUID(bytes=rng.bytes(16), version=4)`),
so ids are identical across runs. Each entity kind has its own stream,
`keyed_rng(profile seed, "id", kind)` (`delphi.sim.ids.IdStream`), so adding a kind of entity
never shifts the ids of the others. Only entities created live through the API (phone payments,
cases, sessions) get random UUIDv7s.

The history period ends at `history_end` = the dataset's creation time (demo) or a fixed virtual
epoch `2026-07-01T00:00:00+05:30` (eval/test).

## 3. Population

| Attribute | Distribution |
|---|---|
| Age | 18–85; P(≥ 70) = 0.12; P(60–69) = 0.15; the rest uniform over 18–59 |
| Language | hi 0.40, en 0.25, te 0.12, ta 0.12, other → en 0.11 |
| Disability flag | 0.02 |
| Income band | LOW 0.45, MID 0.40, HIGH 0.15, scaling amounts ×0.5 / ×1 / ×3 |
| Devices | 1 (0.8) or 2 (0.2); a genuine new-device event happens once per 400 days on average |
| Payees | 3–15 established payees (family, utilities, merchants), Zipf-weighted |
| Consent to call status | 0.70 |
| Home banks | 70% of counterparties are at `DLPH`, the rest spread over `XBK1`–`XBK5` |

Merchant accounts: 300 (`demo`) / 3,000 (`eval`), including 20 hospitals (`demo`), all marked as
registered merchants.

`delphi.sim.population` generates this from `sim/config/generator.yaml`. Each customer draws
from its own stream, `keyed_rng(seed, "customer", i)`, and the merchants from
`keyed_rng(seed, "merchants")`. Where the table above is silent, the generator uses these values
(owner review pending):

- **Within the age bands**, ages are uniform (60–69 and 70–85 as well as 18–59).
- **Every customer** is a `RETAIL` customer with one `ACTIVE` account at `DLPH`,
  opened 1–10 years (uniform) before the history starts. The opening balance is log-normal,
  median ₹40,000 × the income band's amount scale, σ = 1.0.
- **Young accounts** (#56, owner decision; 20% since #166). 20% of genuine non-merchant accounts
  (customers' and external counterparties') and 35% of merchants (new small shops) were opened
  30–365 days before the history instead, from `keyed_rng(seed, "young_account", account_id)`.
  So a young payee account is a mule signal, not a tell. Devices and payees still come after
  the opening.
- **KYC.** Genuine non-merchant accounts (customers' and external counterparties') have
  `MINIMAL` KYC with probability 0.05, from `keyed_rng(seed, "kyc", account_id)`, else `FULL`;
  merchants are `FULL`. Minimal KYC is then a strong mule signal but not a tell (owner
  decision on #49).
- **Home city** follows language: te → Hyderabad; ta → Chennai; hi → Delhi 0.4, Lucknow 0.3,
  Jaipur 0.3; en → Bengaluru 0.4, Mumbai 0.4, Kolkata 0.2.
- **Devices** are ANDROID 0.85 / IOS 0.15. Every device is first seen at least 30 days before the
  history starts, so none looks new; new-device events come with the payments.
- **Payees:** 3–15 (uniform count) of type family 0.4, utility 0.2, merchant 0.4, all saved
  before the history starts. A beneficiary drawn twice is drawn again, so every customer has
  exactly its drawn count. A family payee is another customer's `DLPH` account with
  probability 0.7, else a new personal account at an external bank. Utility and merchant payees
  are merchant accounts; hospitals are never established payees (paying one is
  `GENUINE_UNUSUAL`). Zipf weights apply when payments pick a payee.
- **Merchants** are 0.15 per customer on every profile (300 on `demo`, 3,000 on `eval`, 30 on
  `test`), 1 in 15 a hospital. The rest are GROCERY 0.25, UTILITY 0.20, RETAIL 0.20, FUEL 0.10,
  TELECOM 0.10, EDUCATION 0.07, WEDDING_VENDOR 0.04, PROPERTY 0.04. Like every counterparty,
  70% bank at `DLPH`; merchants have no customer row.
- **Names, phones and VPAs** are synthetic and unique: `Customer 00042`, `+919000000042`,
  `customer000042@dlph`. No real-looking personal data.

The `test` profile's canonical export (`delphi.sim.export`: rows sorted by id, canonical JSON,
no database-assigned columns, floats to 6 decimals) has its SHA-256 recorded per
`generator_version` in `sim/config/dataset_hashes.yaml`. Generated floats are rounded to 6
decimals at the source as well, because `exp` and `log` can differ in the last bit between
C libraries. A unit test regenerates it on every push.

## 4. Scenarios

Each scenario generates payments, ledger movements, session telemetry, logins, CRM events and
complaints. Rates are per 10,000 payments in the **live/eval window**. Fraud is oversampled
relative to reality so the metrics have power (stated in the report).

| Scenario (`scenario_type`) | Hypothesis | Rate / 10k | Key generative features |
|---|---|---|---|
| `GENUINE_ROUTINE` | GENUINE | 9,700 | Poisson payment counts (λ ~ Gamma(2, 0.3)/day); log-normal amounts per payee type; habitual hours |
| `GENUINE_UNUSUAL` | GENUINE | 150 | Large one-off to a new merchant (hospital, wedding vendor, property token), or a new phone. 30% happen at night |
| `ATO` | ATO | 40 | SIM swap or phishing → login from a new device and new city → add payee → 1–3 transfers draining 60–95% of the balance to layer-1 mules within 30 min |
| `APP_DIGITAL_ARREST` | APP_DIGITAL_ARREST | 30 | Victim age skewed older (P(≥ 60) = 0.6); on a call; 1–4 large transfers over 1–3 days to mule accounts |
| `APP_INVESTMENT` | APP_INVESTMENT | 40 | 3–8 escalating payments over 2–6 weeks to "platform" accounts, then "withdrawal fee" payments |
| `MULE_FORWARDING` | MULE (outbound) | 30 | A home-bank mule account forwards credits onward within minutes |
| `UPI_COLLECT_REFUND` (hidden) | `APP_COLLECT_REFUND`, the key the S-4 script promotes (doc 11 §7); not in KB v1 | 10 (live/eval window only) | Channel `UPI_COLLECT_APPROVAL`; victim believes they are receiving a refund; amounts ₹2k–₹50k; on a call with an unknown number in 60% of cases |

**Mule networks:** rings of 5–30 accounts across banks, with 1–4 layers. Dwell time per layer is
log-normal (median 12 min at layer 1, 25 min at deeper layers, σ = 0.8). Each onward transfer
splits into 1–3 payments. 40% of final-layer flows end in `CASH_OUT`. Ring accounts share
devices: P(a device shared by ≥ 3 accounts) = 0.5. 40% of mule accounts are listed in the sim
suspect registry after a lag (§7). False listings: 0.1% of genuine accounts.

**History period:** the same scenarios at the same rates, decided by a simulated **legacy
policy** (= baseline B1, doc 22 §2). This produces selective labels in the training data.

`delphi.sim.history` generates the history's genuine payments; numbers are in
`sim/config/generator.yaml`. Where the table above is silent, it uses these values (owner
review pending):

- **Planning.** Each customer plans from its own stream, `keyed_rng(seed, "routine", i)`: a daily
  rate λ ~ Gamma(shape 2, scale 0.3), so 0.6 a day on average, and Poisson counts per local
  (IST) day.
- **Payee choice:** Zipf weights 1 / rank over the customer's payees.
- **Amounts** are log-normal per payee type × the income band's scale: family median ₹2,000
  (σ 0.9), utility ₹800 (σ 0.6), merchant ₹600 (σ 1.0).
- **Timing and channel.** Each customer has a habitual hour, uniform over 08–21 IST; each
  payment falls at that hour + N(0, 1.5 h). Channels by payee type: family UPI_PUSH 0.80 /
  IMPS 0.15 / NEFT 0.05; utility UPI_PUSH 0.60 / NEFT 0.40; merchant UPI_PUSH.
- **Salary.** Every customer gets a monthly salary on the 1st, 10:00–12:00 IST, by NEFT, from a
  payroll account at one of the external banks. The amount is log-normal, median ₹40,000 (#166;
  it funds the new payees' first payments) ×
  the income scale, σ 0.4. Salaries are not customer sessions: no telemetry, no B1, no labels.
- **Session telemetry** comes from the scenario's §5.1 signals, placed on the intended side of
  the KB's classifier thresholds:
  - half the paste/long-dwell sessions paste; the rest dwell 20 s plus a log-normal extra
    (median 15 s)
  - normal dwell is uniform over 1–12 s
  - cadence-mismatch z is 3.0 plus an exponential excess (mean 1); otherwise N(0, 1), kept below
    3.0
  - 30% of remote-access sessions are screen shares
  - session duration is log-normal, median 45 s, σ 0.5
- **Decisions.** Every customer payment goes through B1:
  - **RELEASE:** executed at once (docs/05 §3), with a double-entry ledger. A payment the payer
    cannot fund is not made.
  - **HOLD:** stays `HELD`; nothing investigates it, so it never gets a label.
  - **DECLINE:** ends `DECLINED`.

  Labels are scheduled by `schedule_payment_labels` (§7).
- **GENUINE_UNUSUAL** runs at each customer's genuine session rate × 150 / 9,700 (the table's
  rates) × 0.85 (`made_share`). The session rate is the routine λ plus the new-payee streams'
  expected sessions a day, `(1 + mean follow-ups) / mean_days` each (v17: v16 used λ alone, so
  the new payees diluted unusual events to about 107 per 10,000). A routine payment the
  customer cannot fund is not made, but a one-off always is (it is capped at 90% of the
  balance), so its planned rate is scaled to come out at 150 per 10,000 payments made
  (calibrated on `eval`, #55). Each event is one of two kinds:
  - **New merchant** (0.6): a hospital, wedding vendor or property merchant, saved 2–30 minutes
    before paying it.
  - **New phone** (0.4): a phone first seen 2–30 minutes before, paying an established family
    payee.

  The amount is log-normal, median ₹80,000 × the income scale, σ 0.7, by IMPS, but at most 90%
  of the balance at the time (#55): the customer pays what they can, so the one-off is made
  in the window as in the history. 30% fall at night (22:00–05:00 IST), the rest at the
  habitual hour. A customer saves each merchant once:
  a new merchant is one not saved before or during the history (if none is left, the event is
  a new phone). An event that falls outside the history saves no payee and adds no phone. One
  the customer cannot fund keeps its payee or phone: the payment failed, the set-up did not.
- **New person payees** (#56, owner decision; #166). Every 45 days on average (exponential
  gaps), a genuine customer saves a new person as a payee: another customer's DLPH account
  (0.7) or an external person account (0.3), never one already saved, from
  `keyed_rng(seed, "person_payee", i)`. Persona customers take no part, as savers or as
  payees (§6).
  - The payee is "Family N", saved 2–30 minutes before the first payment, as a victim saves a
    mule; or, with probability 0.3, 0.2–10 days before (added one evening, paid when the rent
    falls due).
  - The first payment is log-normal, median ₹10,000 × the income scale, σ 1.2 (rent, a
    contractor, a loan to a friend), by UPI 0.40 / IMPS 0.40 / NEFT 0.20; 0–1 more follow over
    the next 60 days.
  - The process runs through the window too.
  - So a person payee saved during the history is no longer a mule tell: most are genuine.
- **New shops** (#166). Every 10 days on average, a genuine customer pays an everyday shop
  (grocery, retail, fuel, telecom, utility, education) it never paid before, from
  `keyed_rng(seed, "merchant_payee", i)`: scan and pay, saved 1–10 minutes before (or, with
  probability 0.1, a biller registered 0.2–10 days ahead), median ₹500 × the income scale,
  σ 1.2, UPI 0.75 / IMPS 0.20 / NEFT 0.05; 0–1 more payments over 30 days. Personas take no
  part.
- **Saved payees join the routine** (#166). While a customer has payees saved in the last 45
  days, each routine payment goes, with probability 0.25, to one of them (uniformly), with the
  routine amount and channel for its type. So new payees take a share of the Gamma–Poisson
  rate rather than adding to it, and a payee days or weeks old is an everyday sight.
- **Payee labels** (#64). Every person payee saved during the history or the window (by the
  customer, by a fraud's victim, or by a home-bank mule) is "Family N". N is its place among
  all the customer's payees: after the population's, then in the order they were saved
  (`added_at`, then id), merchants taking a place as they do in the population. The numbers
  are given once every payee is known, so no customer has two "Family N" payees with the same
  N, and the numbers do not show who saved a payee. Merchant payees keep their category, so a
  customer can have two "Utility" payees, as in the population.
- **New phones** (§3, once per 400 days) arrive as a Poisson process; later payments use the
  newest device.
- **Logins.** Every customer session starts with a login 30–300 s earlier (never before the
  history starts), from the session's device (a stable synthetic `10.x.y.0/24` per device) in
  the city the customer is in: the home city, or a trip's city. Saved times and new phones are
  likewise never before the history starts.
- **Travel** (#166). Customers travel: a 2–7 day trip every 90 days on average (exponential
  gaps), to a uniformly chosen other city, from `keyed_rng(seed, "travel", customer_id)`.
  Personas stay home. So a login from a new city is no ATO tell.
- **B1 inputs.** B1 sees a payee as new by doc 13 §3's `is_new_payee`: saved < 24 h ago, or
  never paid and saved within the 30-day baseline window (`legacy_policy.new_payee_hours` and
  `payee_baseline_days`, the one place the simulator reads them from). It sees a device as new if
  first seen within the KB's `new_device_days`. So it holds the large unusual payments (about
  40% of them; the 90% balance cap keeps poorer customers' one-offs under ₹50,000), and those
  never get a label. It declines a payment to a payee the sim registry lists by then.

`delphi.sim.fraud` adds the fraud victims to the history, also from `generator.yaml`:

- **Rates.** Each scenario gets `rate × made / 9,850` payments, in whole instances, where
  `made` counts the genuine sessions a dry run of the history actually makes (some are never
  made, for want of funds). Each scenario draws from `keyed_rng(seed, "fraud", scenario)`, and
  the sessions of an instance from `keyed_rng(seed, "fraud_session", instance_id)`. A victim
  pays layer-1 mules of a uniformly chosen ring, saved as a payee 2–30 minutes before the
  first payment to it and labelled like any family payee ("Family N", numbered as above), so
  the label gives nothing away.
- **Timing** (#166). An APP payment (digital arrest, investment, collect-refund) falls, with
  probability 0.70, at the victim's habitual hour ± N(0, 1.5 h) on the same IST day (a coerced
  victim pays during their normal day); an ATO login does so with probability 0.40, so ATO
  keeps an off-hour skew. Else the time is drawn as below. From `keyed_rng(seed, stream,
  "fraud_hour", scenario, instance, j)`, so no other draw moves.
- **ATO.**
  - Half are SIM swaps, which the CRM records (`SIM_SWAP_REPORTED`) 1–48 h before the login;
    half are phishing.
  - The attacker logs in from a new device in another city and saves the mule 1–5 minutes later.
    35% of takeovers are staged (#166): the mule was saved 4–48 h before the login, hours
    before the drain, and the transfers fall in the 30 minutes after the login.
  - The transfers (IMPS 0.6 / UPI 0.4) fall uniformly in the rest of the 30 minutes. Transfer
    j of k takes `d / k` of the first balance, d uniform over 60–95%, as a share of what is left.
- **APP_DIGITAL_ARREST.** The victim is aged ≥ 60 with probability 0.6. Each transfer sends
  30–80% of the balance at the time, to a layer-1 mule of the ring (IMPS 0.6 / NEFT 0.3 /
  UPI 0.1). After the first, a transfer goes back to an account already paid with probability
  0.5; the first mule is saved 1–10 days ahead (the scammer "registers" it) with probability
  0.4 (#166).
- **APP_INVESTMENT.**
  - Deposits go to one "platform" mule, the first log-normal (median ₹5,000 × the income scale,
    σ 0.5), each 1.5 × the last.
  - 1–2 withdrawal fees of 10% of the deposits actually made follow, in the last 20% of the
    span (UPI 0.7 / IMPS 0.3).
  - A victim never sends more than 90% of the balance at the time.
- **Coached victims:** 30% of DA and INV instances (the §5.2 share), in
  `payment_truth.coached`.
- **Complaints.** A reported payment (§7) becomes a `bank.complaints` row at its complaint
  time if that falls before the history ends: NCRP_1930 0.7 / BRANCH 0.3, from
  `keyed_rng(seed, "complaint", payment_id)`. The categories are UNAUTHORISED_TRANSACTION (ATO),
  DIGITAL_ARREST_SCAM and INVESTMENT_SCAM. Later complaints exist only in
  `sim_truth.label_schedule`.
- **Background CRM events.** Genuine customers report a SIM swap or a lost phone (0.5 / 0.5)
  once per 500 days, from `keyed_rng(seed, "crm", i)`, so about 3% of genuine payments have
  one in the 14-day CRM lookback. They run on through the live/eval window (#55), so a
  window SIM-swap report is not an ATO tell.

`delphi.sim.mules` builds the mule networks, also from `generator.yaml`:

- **Rings.** There is one ring per 400 customers, at least 2 (2 on `test`, 5 on `demo`, 50 on
  `eval`), each from its own stream, `keyed_rng(seed, "mule_ring", r)`. A ring's size (5–30)
  and layer count (1–4) are uniform. Its accounts are split over the layers as evenly as
  possible, with the extra accounts in layer 1. `sim_truth.account_truth` has a row for every
  account; only mules have `is_mule`, a `ring_id` and a `layer`.
- **Banks.** A mule banks at `DLPH` with probability 0.31, else at an external bank (evenly). A
  ring always spans at least two banks. The 0.31 is calibrated on `eval`: home-bank mules'
  forwarding sessions then come out at MULE_FORWARDING's 30 per 10,000 payments (30.9). The
  rate also depends on the ring load (one ring per 400 customers), the fraud rates, B1 and the
  registry, so a change to any of them needs a re-calibration.
- **Home-bank mules** are customers, numbered like the rest, so names, phones and VPAs give
  nothing away:
  - aged 19–35 (uniform), `LOW` income, no disability
  - language, city and consent drawn as in §3
  - one device each
- **External mules** are accounts only, like the other external counterparties.
- **Every mule account:**
  - has `MINIMAL` KYC with probability 0.5, else `FULL`
  - was opened 5–400 days before the history (docs/13 §6 uses both as features), or, for 50%
    of them (aged or rented accounts, #166), 1–7 years before
  - has a log-normal opening balance in paise, median ₹2,000, σ 0.8
- **Shared devices.** With probability 0.5 a ring shares one device fingerprint across 3 to
  all of its home-bank mules. Such a ring gets at least 3 home-bank mules, turning randomly
  chosen accounts to `DLPH` if needed.
- **False listings.** Each genuine non-merchant account is listed with probability 0.001, from
  its own stream `keyed_rng(seed, "false_listing", account_id)`, at a uniform instant in the
  history. It gets a MULE `REGISTRY_LISTING` label at that instant. `bank.sim_registry_listings`
  holds only listings made before the history ends; later ones are known only to
  `sim_truth.label_schedule` (§8).

`delphi.sim.forwarding` moves the money down the rings during the history's pass:

- **Flows.** A victim's executed payment to a mule starts a flow there. After the §4 dwell,
  the mule forwards it as one onward transfer: 1–3 payments (uniform count, uniform whole-rupee
  shares), 1–5 minutes apart, IMPS 0.5 / UPI 0.5, all to one uniformly chosen account of the
  next layer.
- **Next layer.** Once every payment of a transfer is resolved, what was executed starts a flow
  at that account. A held or declined payment stops its share there.
- **Final layer.** A final-layer account cashes the credit out with probability 0.4: one
  `CASH_OUT` payment to its bank's cash-out account (one per bank, no customer). Otherwise the
  money stays.
- **Streams.** Each flow draws from `keyed_rng(seed, "flow", n)`, numbered in the order the
  pass starts them. A home-bank mule's payments are app sessions from its device, with the
  MULE_FORWARDING §5.1 telemetry, decided by B1. External mules' payments and cash-outs are not
  sessions. All of them belong to one MULE_FORWARDING scenario instance per ring.
- **Payees.** A home-bank mule saves its next-layer account as a payee ("Family N") 2–30
  minutes before it first pays it (not before the history), from
  `keyed_rng(seed, "mule_payee", payer/payee)`, so B1 sees the payee as new only while doc 13
  §3 says it is. Dwell and split times are whole seconds.
- **Registry.** 40% of *credited* mule accounts are listed: when a mule first receives fraud
  money it is listed with probability 0.4, from
  `keyed_rng(seed, "mule_listing", account_id)`, at its first fraud credit plus the §7 registry
  delay. B1 declines payments to it from then on.
- **After the history.** A payment of a flow that falls due after the history ends is not
  made here. It becomes a `bank.sim_schedule` TRANSFER row, which `SIM_TICK` (§8) or the
  evaluation replay makes when it falls due.
  - The payload carries only what making the payment needs: payer, payee, amount and channel.
    `delphi_app` can read it (#56).
  - Why the row exists (`reason` SALARY or MULE_FORWARDING, the flow, whether it is a session)
    is in `sim_truth.schedule_truth`.

**The live/eval window** (`window_days`: 3 on `test`, 30 on `eval`; `demo` has an open-ended
live window and no generated one) is generated with the history, as one stream every policy
replays (doc 22 §1). This design is proposed in the last #17 PR, for the owner's review.

- **Planning.** Customers plan straight through the window, with the same rates, habits and
  payees.
- **Fraud scenarios.** The window has its own fraud scenarios at their rates against the
  window's genuine sessions, from `keyed_rng(seed, "window", "fraud", scenario)` and their own
  id streams. The window's SIM-swap ATO cases keep their CRM report 1–48 h before the login
  (#55). **UPI_COLLECT_REFUND** runs here only (10 per 10,000):
  - one `UPI_COLLECT_APPROVAL` payment per victim, ₹2k–₹50k log-uniform, at most 90% of the
    balance (a victim cannot approve more than they have)
  - requested by a layer-1 mule
  - an unknown-number call in 60% of cases (its §5.1 target)
- **Undecided.** Every window session is a `PENDING_GUARDIAN` payment with origin `SIM_LIVE`,
  with telemetry, a login and ground truth. No policy has decided it, so there is no ledger
  entry and no label.
- **Running balances.** The window is planned after the history pass. Each window payment is
  settled in time order against the payer's running balance: the end-of-history balance, plus
  the window's salaries, minus earlier window payments. A payment the payer cannot fund is
  not made, as in the history, so an ATO drain never takes more than is there (#55).
  Investment fees use the deposits made so far. The window's fraud targets come from a
  genuine-only dry run against the same balances.
- **Not in the stream.** The window holds no MULE_FORWARDING sessions: they follow from what
  each policy releases, so the replay generates them with `delphi.sim.forwarding`. The
  window's salaries are TRANSFER rows (reason SALARY, in `sim_truth.schedule_truth`). A
  salary's row keeps the salary's id, so the window's settlement order, (time, id), can be
  read back from the rows (#64).
- **Stats.** `delphi.sim.stats` (`delphi sim stats --profile`) reports sessions per 10,000 per
  scenario for the history and the window, against these rates. The #17 acceptance check (±10%
  on `eval`, a `slow` test) uses:
  - the history for every scenario except UPI_COLLECT_REFUND
  - the window for every scenario except MULE_FORWARDING
  - the history's share of credited mules listed (0.4)

## 5. Response models (the simulator's truth)

### 5.1 Telemetry-driven passive probes

Telemetry is generated per scenario. The deterministic classifiers (doc 08 §5) then produce the
outcomes. Generation targets (approximate outcome rates):

| Signal | GENUINE_ROUTINE | GENUINE_UNUSUAL | ATO | DA | INV | MULE_FWD | COLLECT_REFUND |
|---|---|---|---|---|---|---|---|
| On a call with an unknown number | 0.05 | 0.10 | 0.08 | 0.80 | 0.40 | 0.12 | 0.60 |
| Remote access active | 0.005 | 0.01 | 0.20 | 0.25 | 0.10 | 0.04 | 0.05 |
| Paste / long dwell | 0.06 | 0.20 | 0.12 | 0.50 | 0.35 | 0.50 | 0.30 |
| Cadence mismatch | 0.02 | 0.05 | 0.65 | 0.04 | 0.04 | 0.10 | 0.03 |

### 5.2 Active-probe answers

For each scenario s and active probe a, the true outcome distribution is

```
P_true(· | s, a) ~ Dirichlet(50 · P_kb(· | h(s), a))     sampled ONCE with seed 99 and frozen into
                                                         sim/config/response_models.generated.yaml
```

with these overrides:

- **Well-coached victims**: 30% of DA and INV instances answer PURPOSE_QUESTION and
  SPELL_BREAKER_* from 0.5·P_true(GENUINE) + 0.5·P_true(own).
- **GENUINE_UNUSUAL**: SESSION_BEHAVIOUR hesitant 0.20, PURPOSE timing-anomalous 0.12.
- **UPI_COLLECT_REFUND** (no KB row exists, so it is explicit): PURPOSE_QUESTION =
  (0.15, 0.03, 0.12, 0.70); SPELL_BREAKER_* = (0.10, 0.02, 0.88); OTP/BIOMETRIC pass 0.97;
  COOLING_OFF = (0.15, 0.25, 0.60); COLLECT_INTENT_CHECK = (0.88, 0.12);
  CUSTOMER_OUTREACH_CALL = (0.50, 0.25, 0.05, 0.20), the same as APP_INVESTMENT (the victim
  realises once a verified bank caller explains).

How the freeze is done (`delphi sim freeze-response-models`; the inputs are in
`sim/config/response_models.yaml`):

- **Streams.** Each row (scenario s, source a) is drawn from its own PCG64 stream,
  `SeedSequence(99, spawn_key=sha256("s/a")[:16] as four 32-bit words)`, so adding a scenario or
  a source later never changes a row already frozen. The rows cover every ACTIVE probe plus
  `CUSTOMER_OUTREACH_CALL` (§9). The KB v1 content hash is recorded in the file.
- **P_true(GENUINE)** in the coached mix is the `GENUINE_ROUTINE` row. The mix is stored as
  separate `coached` rows; which instances are coached (30%) is decided per payment by the
  scenario generator and recorded in `sim_truth.payment_truth.coached`.
- **Pinned outcomes.** GENUINE_UNUSUAL's PURPOSE_QUESTION row is drawn like the others, then
  TIMING_ANOMALOUS is set to 0.12 and the other outcomes keep their drawn proportions of the
  remaining 0.88. "SESSION_BEHAVIOUR hesitant 0.20" is its §5.1 paste/long-dwell target.
- **UPI_COLLECT_REFUND** takes the vectors above exactly, without perturbation. A scenario with
  explicit answers must list every answered source, and a scenario without them must have a KB
  v1 hypothesis: a missing row fails the freeze, never falls back.
- The snapshot test fails if the committed file differs from a fresh freeze. A deliberate change
  bumps `generator_version` and is recorded in `sim/config/CHANGELOG.md` (§5.4).

**The simulated customer** (`delphi.sim.customer.SimulatedCustomer`, #95) answers live
sessions in the worker, the only process with ground truth. For each active probe it reads the
payment's scenario and whether the victim was coached, then draws the outcome with
`sample_answer` on a stream keyed by (profile seed, "answer", payment id, probe), so a replay
answers identically. It then builds the raw answer the customer channel carries (doc 08 §4)
against the KB's classifier thresholds, so the Guardian's classifier recovers exactly the drawn
outcome (a unit test checks every probe × outcome × scenario):

- **Questions:** a normal purpose in normal time; the scam's own high-risk purpose (digital
  arrest → a fee or "safe" account, investment → investment); a slow, fast or app-switched answer
  for the timing outcomes.
- **OTP:** the right code, or wrong codes until the attempts run out.
- **Biometric:** MATCH, or CANCEL.
- **Cooling-off:** the counts for the drawn outcome, sent just before its deadline. A persona
  script's cooling-off (§6) is sent at the same time.

The answer timings are gap fills in `sim/config/customer.yaml` (live answers only, so they change
no generated dataset); a test keeps them inside the KB thresholds, and all OTP attempts inside the
deadline. A question without the option an outcome needs is refused, never answered with another
outcome's key. **After a worker restart** a session waiting for a simulated answer is not asked
again: its probe times out (doc 08 §2), so a step-up becomes FAILED_OR_ABANDONED and that session
no longer replays identically. Evaluation runs (doc 22) must not restart mid-run. A story runner can register
scripted answers per payment (the persona scripts, §6), and probes without a script use the
response models. The Guardian's `SimCustomerChannel` sends the steps through
`GuardianService.respond` and the `AnswerBoard`, the same contract as the mock phone.

### 5.3 Coaching adaptation (optional switch)

`coaching_adaptation: [{scenario, probe, start_day, ramp_days, shift}]` gradually moves a
scenario's answers toward the GENUINE row (e.g. the DA spell-breaker loses half its signal over
14 days: `start_day` d, `shift: 0.5`; `ramp_days` defaults to 14). The answers become
`(1 − w)·P(own) + w·P_true(GENUINE)` with `w = shift · clip((day − start_day) / ramp_days, 0, 1)`,
where `day` counts sim days from the start of the profile's history. It is off by default and is
used to demo the yield-drift detector (doc 12 §5).

### 5.4 Calibration requirement for demo story S-4

On the `demo` profile under KB v1, at least 70% of `UPI_COLLECT_REFUND` sessions MUST end with
P(UNEXPLAINED) ≥ 0.35. If they do not, tune **only** the collect-refund telemetry and answer
generation (not the KB) until they do, and record the change in the generator changelog.

Not met yet: on `demo` 3 of 15 sessions reach the threshold. Most of these payments score an
anomaly percentile below doc 06 §11's ramp, which no telemetry or answer tuning can raise, and
even with that percentile at 0.99 the share is 0.47. S-4 is a known failure until #359 settles
q ([TD-6](tech-debt.md)).

## 6. Personas (demo profile)

| Persona | Facts | Scripted behaviour |
|---|---|---|
| Kamala Devi (S-1) | 68, te, 6 years as a customer, 1 device, consent to call status on | Story payment ₹4,80,000 at 23:40 to a new payee: a freshly opened layer-1 mule account at XBK2, not yet listed, scripted so p_mule < 0.5, with a phone number whose FRI category is LOW. Kamala is on a call with an unknown number, typing normally, on her known device. The five passive outcomes are therefore CLEAN_UNKNOWN, LOW_OR_UNKNOWN, KNOWN_DEVICE, NORMAL and ON_CALL_UNKNOWN_NUMBER. The presenter answers live, or autoplay uses the script: coached purpose answer FAMILY_OR_FRIEND after 6 s; spell-breaker NO after 11 s with 1 app switch; answers any other probe from the DA response model |
| Arjun Mehta (S-2) | 34, en, new phone today (genuine) | ₹1,80,000 to "Sunrise Multispeciality Hospital" (a registered merchant); biometric MATCH; purpose MEDICAL after 5 s; waits out a cooling-off if asked (#473) |
| Ravi Kumar (S-3 victim) | 45, hi | ₹3,00,000 released earlier, at T−10 min, to ring "Ring-7" (12 accounts, 3 layers); complaint at T0 |
| Ring-7 | 12 mule accounts across DLPH, XBK1, XBK3 | Onward transfers scheduled per §4 dwell times; continues during the demo |
| Collect-refund victims (S-4) | 15 customers | Generated by the hidden scenario in the live window |

`delphi.sim.personas` generates these rows from `sim/config/personas.yaml`. They are on
`demo` by default; the E2E stack also runs `test` with them (doc 21 §1). Where the table is
silent:

- **Ordering.** Persona customers (Kamala, Arjun, Ravi, then `S4_VICTIM_01`–`15`) come after
  the generated customers, and the scripted rings after the generated rings. So adding them
  changes no other row, and `test` without personas keeps its recorded hash.
- **Draws.** Each persona makes the normal customer draws, then takes its scripted values
  (age, language, home city, income band, consent, device count, tenure, opening balance).
- **Devices.** Personas get no new phones in the history, so they keep their scripted device
  count however long it runs (#57). Their new-phone draws are still made, so no other row
  changes, and a persona's GENUINE_UNUSUAL new-phone one-off becomes a new-merchant one.
- **Person payees.** Personas save no new person payees, and no customer saves a persona's
  account as one (#64, owner decision), in the history or the window. Profiles without
  personas (`test`, `eval`) are unchanged by this.
- **No fraud before the story.** No history fraud reaches a persona or a scripted ring, so
  the S-4 victims have no history of the scam (§8), and Ring-7 and Kamala's payee are
  uncredited and unlisted when the demo starts.
- **Kamala's payee** is an XBK2 person account, layer 1 of its own one-account ring:
  - opened 3 days before the history ends, with full KYC
  - no money through it, and FRI LOW
  - so her passive outcomes are exactly CLEAN_UNKNOWN, LOW_OR_UNKNOWN, KNOWN_DEVICE, NORMAL and
    ON_CALL_UNKNOWN_NUMBER (a test applies the doc 08 §5 rules to the generated rows). A
    nightly test trains the mule scorer on `demo` and checks her payee's p_mule < 0.5 (#489).
- **Ring-7** has 4 accounts in each of its 3 layers, at fixed banks across DLPH, XBK1 and XBK3.
  Its 3 home-bank mules share one phone.
- **Sunrise Multispeciality Hospital.** Accounts have no name column, so the first generated
  hospital stands in for it, with FRI LOW; its name is in the persona manifest.
- **Story scripts.** The story payments (amounts, local time, telemetry, scripted answers and
  their timings, Arjun's new phone, Ravi's complaint channel) are data in `personas.yaml` for
  the `DEMO_STORY` runners. Gap fills there are marked "gap".
- **The manifest.** `Dataset.personas` says which ids are whose, for the runners and
  `GET /phone/personas`. The `GENERATE_DATASET` job keeps it in
  `sim_truth.persona_manifests` (doc 17), without the story scripts, which `load_manifest`
  takes from `personas.yaml` (#19).

## 7. Label arrival model (what the bank learns, and when)

| Situation | Label | Source | Delay |
|---|---|---|---|
| Released fraud payment, victim reports | true hypothesis if it is in the ACTIVE KB, else `FRAUD_OTHER` (collect-refund: `APP_COLLECT_REFUND` once promoted) | `CUSTOMER_COMPLAINT` | report probability: APP 0.70, ATO 0.90, COLLECT_REFUND 0.60; delay log-normal (median 2 days; ATO 4 h) |
| Released genuine payment | GENUINE | `NO_COMPLAINT_60D` | `no_complaint_maturity_days` (60; 7 on `test`) |
| Released fraud, never reported | none until maturity, then GENUINE (a **wrong** label, by design: real-world label noise) | `NO_COMPLAINT_60D` | `no_complaint_maturity_days` |
| Held/declined, DELPHI outreach confirms | leading fraud hypothesis | `OUTREACH_CONFIRMED` | at the outcome |
| Held, investigator disposition | disposition | `INVESTIGATOR_DISPOSITION` | at disposition |
| Held/declined in the legacy policy with no investigation | none | — | never (selective labels) |
| Mule account listed in the registry | MULE | `REGISTRY_LISTING` | log-normal, median 5 days after first fraud credit |

How the model applies the table (`delphi.sim.labels`, numbers in `sim/config/labels.yaml`):

- **Delays** are log-normal, `median · exp(σ·z)`, with `label_delay_sigma` σ = 0.8 (its own
  key, equal to the mule-dwell spread in §4).
- **Who reports.** `labels.yaml` lists a report probability for every fraud scenario; loading
  fails if one is missing. `MULE_FORWARDING` is listed at 0.0: its payments leave a mule's own
  account, so they mature as GENUINE (noise) and the account is labelled only through the
  registry.
- **Random draws.** Each payment draws its report and delay numbers from its own stream,
  `keyed_rng(profile seed, "label", payment_id)`: the report draw first, then the delay draw.
  Only a released fraud payment reads them, so only that case builds the stream (#302). No
  other stream depends on it, so a payment's labels never depend on other payments or on the
  policy (doc 22 §1). A registry-listed account uses
  `keyed_rng(profile seed, "registry", account_id)`.
- **Resolutions.** DELPHI outreach resolves a held or declined payment; an investigator
  disposition resolves a held one only, as in the table. Any other resolution is an error.
- **Late complaints.** A complaint that falls after `no_complaint_maturity_days` arrives after
  the GENUINE label; label precedence (doc 05 §6) then lets the complaint win.
- **ACTIVE KB.** The schedule stores the ground-truth key; `LABEL_DELIVERY` maps a complaint to
  `FRAUD_OTHER` if that key is not in the ACTIVE KB at delivery time.

## 8. Live simulation in the deployed demo

The worker runs a `SIM_TICK` job every 10 s (wall clock). It:

1. Advances scheduled mule-network transfers whose due time has passed (time-scaled): the
   `bank.sim_schedule` TRANSFER rows the generator leaves for flows still in flight when the
   history ends (§4).
2. Emits background live payments at `demo_background_rate` (default 1 every 20 s), through
   Guardian with `SimCustomerChannel` (runner `WORKER`), so the monitor always shows traffic and
   shadow mode accumulates sessions.

**Implementation of step 1 (#114).** `delphi.sim.tick.advance_transfers`, as `delphi_sim`, in
one transaction: the due TRANSFER rows, oldest first, 500 at a time (`FOR UPDATE SKIP
LOCKED`). Each becomes an EXECUTED `SIM_LIVE` payment (its id is the row's, so a redo is exact)
with both ledger entries at the due time, and the row is marked done. A payer's PLACED liens are
honoured (§9): it moves `min(amount, balance − liened)`, nothing at 0, and tries once. The
payers' lien-account locks (doc 10 §5) are taken first. `SIM_TICK` is registered whenever the
simulator is enabled.

**Implementation of step 2 (#101).** `delphi.sim.background.make_background_payment`, as
`delphi_sim`, makes one background session: one payment, not a whole scenario instance, so the
monitor shows a steady stream of sessions.

Each `SIM_TICK` runs step 2 after step 1, in its own transaction. It makes
Poisson(tick / `demo_background.mean_interval_s`) such payments: a 10 s tick and 20 s give 0.5 a
tick. The draws come from `keyed_rng(dataset seed, "background", tick job id)`, and the payment
ids are keyed by the tick's job id. Once the transaction commits, the tick submits each payment
to the worker's Guardian runner (runner `WORKER`, mode `AUTOPLAY`, doc 08 §2), and the simulated
customer answers from the payment's ground truth. A tick redone after it committed finds its
payments and submits them again; the runner keeps one session per payment. The worker wires
step 2 only when the simulator is enabled. Before a dataset is seeded, a tick makes none.
Two follow-ups (#385):
- **A redo after a demo reset makes none.** The reset (§10) deletes what the tick's first
  attempt made, but not its job, so a retry would make the same payments again, replaying
  traffic from before the reset into the reset bank. When a reset's audit row (`DEMO_RESET`,
  written in the reset's transaction) is later than the tick's job was queued, and none of the
  tick's payments is in the bank, step 2 makes nothing. It checks after looking for the
  payments, so a reset that committed before the lookup is seen. One that commits later
  either waits for the tick's transaction (and a redo of the tick then sees it), or locks its
  tables first, and the tick's writes wait for it and land after it.
- **Orphaned payments.** A tick that commits its payments and then fails before it submits
  them all (its retries spent, or the worker stopped in between) leaves them
  `PENDING_GUARDIAN` with no session, and the runner resumes sessions, not payments. So at
  its start, once its runner has resumed its sessions, the worker submits the `SIM_LIVE`
  payments still `PENDING_GUARDIAN` with no session, in id order:
  `DELPHI_SIM_ORPHAN_SUBMIT_BATCH` (50) per read, at most `DELPHI_SIM_ORPHAN_SUBMIT_MAX`
  (200) in all. One another runner starts meanwhile is left to it. Only a tick's own payments
  count (their scenario instance is `background`): the seed's window is `SIM_LIVE` and
  undecided as well (§4), and it stays undecided.
- **Kind.** Drawn at the generator's rates per 10,000 sessions: genuine routine at
  `genuine_rate_per_10k`, each victim scenario (ATO, digital arrest, investment) at its
  `rate_per_10k` (§4).
- **Payer.** An active home-bank customer who is not a persona (§6).
- **Genuine routine.** One of the customer's saved payees, uniformly, on their newest device, with
  the routine's amount and channel for the payee's type (§3).
- **Fraud.** A layer-1 mule the customer has not saved yet, saved as their payee minutes before
  (`payee_lead_minutes`) and labelled "Family N" like any person payee (N: its place among all
  the customer's payees, §4):
  - ATO pays from a new phone, first seen at the attacker's login from another city 30–300 s
    before the saving, and drains `drain_share` of the balance;
  - digital arrest sends `balance_share` of the balance;
  - investment sends a first deposit, capped at `max_balance_share`;
  - digital-arrest and investment victims are coached at `coached_victims.share` (§5.2).
- **Login.** Every session starts with a login `login_lead_s` before (§4), from the session's
  device: from home, except an ATO's (above). It is never before the device was first seen,
  nor at or before the seed's marker, since the demo reset deletes `login_events` by `at` (§10).
- **Nothing for a skipped draw.** A draw with no payer, payee or device, with an amount the
  payer cannot fund (as in the history, #55), or whose login cannot both follow the seed's
  marker and lead what it leads (an ATO in the minutes after the seed) makes no payment. Every
  check runs before the first write, so it writes nothing.
- **What it writes.** The payment is written `PENDING_GUARDIAN` with origin `SIM_LIVE`. Its
  telemetry comes from the scenario's targets (§5.1), and its scenario instance and
  `payment_truth` are written alongside. Every row is created at the tick's clock read, so a
  seed that commits during the tick is before all of them (#385). Every id is keyed by the
  payment id, and every draw
  comes from the caller's stream, so a redone tick makes the same payments.

**Retention (#379).** The background sessions would otherwise grow with the demo's uptime:
about 4,300 a day at the default rate. The hourly `BACKGROUND_PRUNE` job
(`delphi.sim.prune`, as `delphi_sim`) deletes the detail of those decided more than
`DELPHI_BACKGROUND_RETENTION_DAYS` (90) ago: the session's shadow evaluations, the Guardian
session with its probe runs, then the payment's telemetry, `payment_truth` and scenario
instance. The payment and its ledger entries, the login, and a fraud's payee and phone stay,
so the demo reset and the sensing features see the same books (doc 17 §6 says why 90 days).
- **Which sessions.** Only a background one (its scenario instance carries
  `{"background": true}`, which only step 2 writes, so the stories' and the personas' payments
  are never touched), `AUTOPLAY` on the worker's runner, decided or cancelled, with no case, no
  label and no complaint naming its payment.
- **Bounded.** One transaction per batch of `DELPHI_BACKGROUND_PRUNE_BATCH` sessions, oldest
  decision first, under `SET LOCAL statement_timeout`
  (`DELPHI_BACKGROUND_PRUNE_STATEMENT_TIMEOUT_MS`), at most
  `DELPHI_BACKGROUND_PRUNE_MAX_PER_RUN` a run; the next run carries on. One run at a time
  (`BACKGROUND_PRUNE_LOCK_KEY`, tried: a run that finds it taken does nothing). Each batch takes
  the chase-write lock shared, as a chase write does, so it and a demo reset wait for each
  other instead of deadlocking (§10). Migration 0035's partial indexes find the sessions and
  their shadow evaluations (doc 17 §3).

The CFCFRMS tickets (§9) are settled by `CHASE_RETRACE`, not here: it acknowledges the tickets
whose simulated latency has elapsed and expires overdue ones (doc 10 §5, #113).

Label arrivals are delivered by the separate `LABEL_DELIVERY` job from
`sim_truth.label_schedule` (doc 04 §5.4). `bank.sim_schedule` never holds labels, so the app
role cannot see future labels.

How delivery works (`delphi.sim.delivery`, #159):

- A due label is copied into `delphi.labels` with `known_at = due_at`, mapped through the ACTIVE
  KB at delivery (§7), and its schedule row is marked delivered. Delivery runs as `delphi_sim`
  under one advisory lock and is idempotent: one label per (subject, source).
- **At seed time**, `GENERATE_DATASET` delivers every label due by the end of the history, in the
  transaction that writes the dataset, so a seeded bank already knows its history's labels and
  `TRAIN_SENSING` can train on them straight away.
- **Afterwards**, `LABEL_DELIVERY` delivers what falls due by the clock. On `test` and `eval` the
  history ends at a fixed date in the past, so its first run delivers every remaining label.
  That is harmless: the trainers keep only labels known by their training cutoff (doc 13 §4).

**Story S-4 data.** The hidden scenario's natural rate (10 per 10k) is far too slow for a live
demo. The `DEMO_STORY` S4 runner therefore **injects** 15 `UPI_COLLECT_REFUND` payments for
15 pre-generated collect-refund victim customers (created at seed time, with no history of the
scam). They go through Guardian with runner `WORKER`, one every 2 s. After the typology enters
shadow, the runner injects 12 more mixed background payments (including 3 collect-refund), so
the shadow minimum (10) is reached. Then, after promotion, it injects one fresh collect-refund
payment.

**Time scale**: in `DEMO` mode every *simulated duration* (dwell, latencies, cooling-off,
golden hour, SLA timers) is multiplied by `demo_time_scale` = 1/30. The UI shows durations in
"sim minutes" = real seconds × 30 / 60. **Not built (TD-15, #517):** `DELPHI_TIME_MODE` is not a
setting, so every duration runs in real time, and the UI shows real durations.


**Bounded delivery** (2026-11-22 incident): `LABEL_DELIVERY` delivers at most 50 batches of 1,000
labels per run, one transaction per batch, with `statement_timeout` 30 s and `work_mem` 16 MB. A
run that finds another holding the delivery lock skips. A backlog (a fresh seed, or labels due
while the worker was down) is cleared over several runs.

## 9. Simulated external systems

| System | Behaviour |
|---|---|
| Suspect registry (I4C) | Table `sim_registry_listings(account_id, listed_at)`, populated by §7 |
| FRI (DoT) | Phone risk per number: numbers used by fraud rings → VERY_HIGH 0.35 / HIGH-MEDIUM 0.35 / LOW 0.30; genuine numbers → VERY_HIGH 0.005 / MEDIUM-HIGH 0.03 |
| Telco call status | From session telemetry |
| CFCFRMS | Ticket ack latency log-normal, median 20 min (× time scale), 10% never acknowledged within 2 h |
| External banks | Hold ledgers in the same database. Lien placement is honoured if the funds are present at acknowledgement, and a placed lien holds its amount back from the ring's live transfers (§8, #114) |
| Customer outreach call | Samples `CUSTOMER_OUTREACH_CALL` from the response model (a perturbation of the KB row, as in §5.2) |

`delphi.sim.external` implements these, with numbers in `generator.yaml`
(`external_systems`). Where the table is silent:

- **FRI.** Every account's phone number gets a category in `bank.sim_phone_risk`, from its own
  stream `keyed_rng(seed, "fri", phone_number)`. Mule accounts' numbers are the "numbers used by
  fraud rings". "HIGH-MEDIUM 0.35" and "MEDIUM-HIGH 0.03" are split evenly between HIGH and
  MEDIUM.
- **CFCFRMS.** Exactly 10% of tickets (`never_ack_share`) are never acknowledged. The others
  get a log-normal latency with σ 0.8 (the §7 delay spread), truncated below 2 h: a draw past
  the deadline is redrawn from the ticket's own stream (#57). One stream per ticket. Times are
  whole seconds; `demo_time_scale` is applied by the caller.
- **Outreach.** Each payment's answer comes from `keyed_rng(seed, "outreach", payment_id)`, so
  every policy hears the same answer (doc 22 §1).

## 10. Demo control

- `POST /admin/demo/scenarios/{story}/run {mode: "interactive"|"autoplay"}` for stories S-1 to
  S-4. It queues a `DEMO_STORY` job (doc 16), because the story's ids are in the persona
  manifest (`sim_truth`), which only the worker reads. S-1 and S-2 run now (#101), and S-3
  (#116), and S-4 (#119).

**The S-1/S-2 runner** (`delphi.sim.stories`, #101) stages the story's scripted payment from
`personas.yaml` with the manifest's ids: the persona's home account, the story payee, the
amount, the channel, the story's session telemetry and the persona's device. Then:

- **autoplay:** it creates the payment (`DEMO`, `PENDING_GUARDIAN`) with its ground truth (the
  story's `scenario` and `coached` in `personas.yaml`: S-1 a coached `APP_DIGITAL_ARREST`, S-2
  `GENUINE_UNUSUAL`), registers the story's scripted answers for it with the simulated customer
  (§5.2; `after_s` and `app_switches` become the answer's latency and switches), and submits it to
  the worker's Guardian runner (runner `WORKER`, mode `AUTOPLAY`, doc 08 §2). Probes the script
  leaves out are answered from the scenario's response model. The job's result names the
  customer, the payment and the session.

  A script also answers a probe its story reaches only when a passive probe misses
  `passive_adapter_timeout_ms` (no update, FR-GDN-03), so a slow adapter can't change the story's
  ending with a random draw (#473). S-2's planner then asks a cooling-off, which Arjun waits out:
  without it, the draw could persist (a hold) or cancel (no decision). S-1 reached only its two
  scripted probes with any one passive probe lost, and on a run that lost four; S-3 runs no
  session. A cooling-off is scripted by its outcome, `WAITED_NORMALLY` or
  `CANCELLED_BY_CUSTOMER`, with no `after_s`: it is sent just before its deadline, as a drawn one
  is, since its window is time-scaled.
- **interactive:** the presenter is the customer, and only the api's runner drives sessions the
  phone can answer (doc 08 §2). So the job creates no payment: its result is the
  `POST /guardian/sessions` `payment` body (and the customer id for `/phone/stream`), which the
  mock phone pays with. The session then runs on the api's runner like any phone payment.

Details where the scripts are silent:

- **Arjun's new phone** (S-2) is a device of his first seen at the story's T, written by the job
  (both modes). Its id is keyed by the dataset, so running S-2 again before a reset reuses it,
  still NEW_DEVICE (doc 08 §5); the demo reset removes it with everything after the seed.
- **The story's T is now.** A live run makes the payment when the presenter runs the story.
  Moving the payment's time would put it out of order with the session that decides it, so the
  script's `local_time` (S-1: 23:40 IST) goes on the payment instead (`story_local_time`, #291):
  the job writes it in autoplay and returns it in the interactive `payment` body, and the prior's
  hour features read it (doc 13 §3). Everything else about the payment is real time.
- **The story's prior is scripted** (#291): the job puts the story's name on the payment
  (`story`): on the autoplay payment it makes, and, for the phone, the server sets it once the
  payment matches the job that staged it (its `story_job_id`, doc 16). The Guardian starts the session from the story's `scripted_prior`
  (`personas.yaml`, doc 06 §17) instead of the trained model's, recorded as
  `prior_source = STORY_SCRIPT`. The trained prior's share of the story's hypothesis is a few
  tenths of a percent and swings ~15× between trainings.
- **Idempotency.** The payment's id is keyed by the job, so a retry after a lost lease finds the
  payment its first attempt made, and the runner returns its session (one per payment). Each run
  is one short transaction.
- **Restarts.** The scripts live in the worker's memory. A story session resumed after a worker
  restart (FR-GDN-14) answers its remaining probes from the response models with the story's
  truth, so it may end differently from the script.
**The S-3 runner** (`delphi.sim.stories.release`, #116): the money already left. It does the same
in both modes, since no phone pays and nothing is asked of the customer. As `delphi_sim`, in one
transaction, with T the job's now:

- **Ravi's payments.** ₹3,00,000 by IMPS from Ravi's home account, made on his known phone at
  T − `minutes_before_t0` (10 min), released and executed at once with both ledger entries
  (origin `DEMO`, no Guardian session). Gap: the amount is split evenly over Ring-7's 4 layer-1
  accounts, 4 payments of ₹75,000 (`layer_1_payments` in `personas.yaml`). One payment would
  reach a single chain of 3 accounts, too few to rank 3 candidates (ENG-S3).
- **Their truth.** One scenario instance for the 4 payments, with a `payment_truth` row each.
  Gap: the scenario is `APP_INVESTMENT`, not coached (`scenario` in `personas.yaml`), so the
  complaint's category is `INVESTMENT_SCAM`.
- **Ring-7's onward flows.** Planned at once with the §4 forwarding model
  (`delphi.sim.forwarding.plan_flows`): the log-normal dwell, 1–3 payments to one account of the
  next layer, and the cash-out at the final layer. Each payment is assumed made in full. Gap: the
  draws come from `keyed_rng(dataset seed, "story", "S3", "flow", n)`. They are written as
  `bank.sim_schedule` TRANSFER rows, each with its `schedule_truth` (`MULE_FORWARDING`), and
  `SIM_TICK` step 1 executes them when due. A lien placed meanwhile holds money back as usual
  (§8), and the later rows move only what is left. Dwell times are not time-scaled, like the
  history's in-flight rows: time runs REAL until `DELPHI_TIME_MODE` is a setting.
- **The complaint** at T in `bank.complaints`: channel `NCRP_1930` (gap), naming the 4 payments
  and their payees.
- **What was due before T has moved.** The runner then runs the tick's step 1
  (`advance_transfers`) on **its own** TRANSFER rows until they have caught up, so the ring's
  transfers due before T are executed, honouring placed liens. It takes the tick's lock
  (`SIM_TICK_LOCK_KEY`) before its first write and holds it to the end (#401): a tick already
  running finishes first, and the catch-up always runs, so the complaint never commits with the
  story's due transfers unmoved. Any older backlog (a stopped worker's) is left to `SIM_TICK` at
  its batch pace (§8), so the catch-up is bounded by the story's rows, not by the backlog, and a
  long backlog can't make the story's transaction long while it holds the tick's lock.
  One exception keeps the stored balances in time order. If an open row that isn't the story's
  credits an account before a credit of the story's to it that is due now (in the tick's
  `(due_at, id)` order), the catch-up moves the whole due backlog in that order instead, as the
  tick does (#481). In practice that's a bank's cash-out account, which every ring shares, and
  it happens only when one of the story's cash-outs is already due: a seed override, or a slow
  tick. The shipped seeds never reach it. Moving only that older row wouldn't do: it would debit
  another ring's mule ahead of that mule's own queued credit, and move less than it should. In
  that case, and only then, the story's transaction is as long as the backlog.
- **No chase starts** (doc 10 §1, §5 step 8): an investigator starts one from the complaint.
- **Once per seed:** S-3 refuses to run again before a demo reset. A second run would date
  its credits before the first run's onward debits, whose stored balances leave them out, and
  the trace would split the taint wrongly. A run is an executed `DEMO` payment from Ravi to
  Ring-7's layer 1 (a cancelled one is not). Runs take `STORY_S3_LOCK_KEY` before checking, so
  two at once cannot both pass. The api refuses a second run up front (#401):
  `POST /admin/demo/scenarios/S3/run` is 409 `INVALID_STATE_TRANSITION` while an earlier S3 job
  is queued or running, or succeeded and its first payment is still in the bank, under the same
  lock, so the refusal never reaches the worker as a failing, retried job. On `/admin`, S-3 is
  staged while Ravi has a complaint
  (`GET /chase/complaints`, doc 10 §8), so "Stage the story" stays off until a reset deletes it.
- **Idempotency.** Every id (the payments, the transfers, the complaint) is keyed by the job, and
  everything is written in one transaction. So a retry finds the first payment and writes nothing.
- **The result** names the story, the mode, the customer, `payment_ids`, `complaint_id` and
  `transfers_scheduled`.
- **The demo reset** removes it all: the payments (their ledger entries go with them, and Ravi's
  and the ring's balances come back), their truth, the schedule rows and the complaint are all
  created after the marker. It also cancels every `DEMO_STORY` job still queued or running
  (#401), so a retry (after a lost lease, or of a refused run) cannot replay the story into the
  reset bank under its old id. It takes `STORY_S3_LOCK_KEY` before that: an S-3 run in flight
  commits first and is deleted, and one that starts after it finds its job CANCELLED and writes
  nothing.

**The S-4 runner** (`delphi.sim.stories.reveal`, #119): the reveal (doc 11 §7), the same in both
modes, in steps. Each run takes the step the KB's state calls for, which the worker reads when
the job starts:

- **VICTIMS**, while no version is in shadow and ACTIVE has no `APP_COLLECT_REFUND`: each of the
  15 victims approves a collect request from a layer-1 mule (the hidden scenario's draw, §4: the
  channel, the log-uniform amount capped at `max_balance_share` of the balance, the victim's
  newest phone, a login before it, the scenario's telemetry targets). The mule asked, so the
  victim never saves it as a payee. Once per seed, as a second set would double the Scout
  queue.
- **SHADOW**, while a version is in shadow: `shadow_sessions` (12) sessions in a random order,
  `shadow_refunds` (3) of them collect-refund from distinct victims and the rest genuine
  routine from non-persona customers (the background sessions' draw), so the demo shadow
  minimum (10) is met.
- **FRESH**, once ACTIVE has `APP_COLLECT_REFUND`: one more collect-refund payment from a
  victim, which the promoted typology should explain.

A draw can make no payment (a genuine draw with no plan, or an amount the payer can't fund,
§4), so each session is drawn again, up to 64 times; a session still not made fails the step,
which then writes nothing. A step writes all its sessions or none (#495).
The payments are written in one transaction, origin `DEMO`, each with its truth (scenario
`params` `{"story": "S4", "step": …}`, so `BACKGROUND_PRUNE` keeps them). Then they go to the
worker's Guardian runner one every `interval_s` (2 s, `personas.yaml` `s4_victims`); the
simulated customer answers from the scenario's response model. Ids are keyed by the job, so a
retry submits what its first attempt wrote and reports that attempt's step. A run queued
before a demo reset that committed writes nothing. The result names the story, the mode, the
`step`, and the `customer_ids`, `payment_ids` and `session_ids`, in submission order.

The api refuses up front, with 409 `INVALID_STATE_TRANSITION`, a run while an S-4 step is
queued or running (each step reads the KB when it starts) and the VICTIMS step once a victim
has a `DEMO` payment. It checks under `STORY_S4_LOCK_KEY`, which the job also takes before its
own check, so a request that raced past the api fails in the job instead (and is retried, as
any failed attempt, until the reset or the next step).

- `POST /admin/demo/reset`: deletes every row of the demo's data created after the
  `seed_completed_at` marker (in dependency order, in one transaction), re-activates KB v1, and
  resets the persona state. Must finish in ≤ 60 s. KB v1 is the oldest version (`delphi migrate`
  inserts it only into an empty table), whatever its id; the reset never deletes it, even when
  it was loaded after the seed (#505).
  Labels (#159): it also deletes the `delphi.labels` rows delivered after the marker, sets
  `sim_truth.label_schedule.delivered` back to false for the rows due after the history's end,
  and lets `LABEL_DELIVERY` re-map complaint keys against the re-activated KB v1.
  How it does it (`delphi.sim.reset`, #101; owner decisions delegated 2026-11-24):
  - **What is deleted.** The bank's rows, the Guardian sessions and probe runs, cases and
    everything on them (campaigns too, #107: `case_entities` go with their case, and the
    recompute's watermark stays, since later cases open after it), Chase operations (#113: their
    candidates, liens and tickets go with them), the Scout's runs, clusters, drafts and queue
    dismissals (#117), labels, the account-review sweep's failed candidates (#290), drafted
    question variants (#110), KB versions other than v1, and ground truth, each table by its
    creation time (`created_at`, `at` for event logs, `started_at` for sessions). The platform's
    own tables stay: users and sign-in sessions, jobs (the reset's own among them), the audit
    chain (append-only, and the reset is audited in it), the outbox, idempotency keys, LLM
    calls, the dataset row, the sensing models trained after the seed and the mule scores, and
    the frozen response models. A test checks that every table is in one list or the other.
    Mule scores keep any rescoring done after the seed: `MULE_SWEEP` refreshes them.
  - **The persona state.** Rows from before the marker that the demo changed are put back:
    account balances lose the deltas of the deleted ledger entries (one `DELETE … RETURNING`):
    those after the marker, and those of every payment the reset deletes. A live mule transfer
    that fell due before the marker is created after it while its ledger entries carry its due
    time (#114), so both go together. And every seeded schedule row done after the marker is due again, even one that was due
    before it, so a transfer whose payment the reset deletes runs again instead of vanishing.
    Not restored yet: account statuses (Chase's freezes), and the status of a seeded payment
    decided after the marker (its ledger entries are reversed, its status stays). Nothing in the
    `demo` profile reaches the second today.
  - **One transaction, bounded.** The deletes are set-based (`DELETE … WHERE created_at >
    :marker`), so no rows or key lists pass through Python (the #263 lesson). They run with a
    statement timeout (`DELPHI_DEMO_RESET_TIMEOUT_S`, 60 s), under advisory lock 51 (a second
    reset at once skips), the label-delivery lock (no delivery interleaves) and the campaign
    recompute's lock 53 (it writes `case_entities` then `campaigns`, the reverse of the reset's
    order, so a recompute in flight finishes first, #288). Every table the
    reset writes is then locked `IN EXCLUSIVE MODE`, in a fixed order: reads go on, but a
    payment, session or case being written waits for the reset, so none lands between its
    steps.
  - **Nothing new starts.** While a reset is queued or running, `POST /guardian/sessions` and
    `POST /admin/demo/scenarios/{story}/run` answer 409 `INVALID_STATE_TRANSITION`, so no new
    payment or story races its deletes. So do the chase writes (start, approve, release, close;
    #393), before they write anything: one writes `chase_operations` before its candidates,
    flows, liens and tickets, the reverse of the reset's name order, so the two would deadlock.
    The 409 alone leaves a gap, a reset queued after a write's check, so the writes also take
    lock 66 shared before their check, and the reset takes it exclusively before its table locks
    (after lock 53): a write in flight finishes first, and one that starts during the reset
    waits for it (#437 review). The 409 applies to a new request; a replay answers what it
    stored.
  - **KB lifecycle.** A typology draft's shadow, rebase, promotion and rejection lock the draft
    row and then write `kb_versions`, the reverse of the reset's table order. They all take the
    lifecycle lock 59 first, and the reset takes it too, after lock 66 and before its table
    locks, so one in flight finishes first and one that starts waits (#352).
  - **Sessions in flight.** The api drops the LIVE sessions it is driving when the reset is
    asked for, and the job drops the worker's WORKER sessions once it holds the reset's lock,
    so no runner task is left driving a deleted session. If the reset then fails, the dropped
    sessions stay unfinished until a restart resumes them or `SESSION_TIMEOUT_SWEEP` ends them;
    run the reset again.
  - **Typology drafts.** A draft created before the marker that is IN_SHADOW goes back to
    BACKTESTED, without its shadow version (the reset retires or deletes it), so it can be
    backtested again and shadowed on KB v1 (#352, doc 11 §6).
  - **KB v1.** The api and the worker load the ACTIVE KB at start-up, so when the reset changed
    the ACTIVE version, or deleted or retired another one, the job's result says
    `restart_needed` (gap: no hot reload).
