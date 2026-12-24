# Pitch support (M9, #132)

The pitch-support artefacts that docs/25 M9 asks for: a slide-ready golden-test table, the
novelty statement, the evaluation headline numbers, and the presenter's 7-minute run-of-show
for reset → S-1 … S-5.

Every number in §1 is copied from a test in `backend/tests/golden/` (or from the replay file a
golden test pins). If a test and this page disagree, the test is right: fix this page, never the
test (AGENTS.md §4, docs/21 §3).

## 1. Golden-test table

Money is in ₹ (the tests use paise or ₹ as noted). Hypothesis vectors are in the engine's order
`GENUINE, ATO, APP_DIGITAL_ARREST, APP_INVESTMENT, MULE, UNEXPLAINED`. Paths are relative to
`backend/tests/golden/`.

### 1.1 The slide (one row per story)

| Story | Persona and typology | What DELPHI does (pinned) | Key numbers (pinned) | Proved by |
|---|---|---|---|---|
| Worked example (research §9.3, docs/06 §16) | Three hypotheses: `GENUINE`, `APP_DIGITAL_ARREST`, `ATO`; A = ₹4,80,000 | Decides `PROTECTIVE_HOLD` on the prior; knows before running it that the OTP is worthless against coercion | Prior risk ₹14,470.00; VoI of `OTP_STEP_UP` ₹0; VoI of `CALL_STATUS_BINARY` ₹1,685.80; after the call status and the spell-breaker P(`APP_DIGITAL_ARREST`) = 0.977 | `test_research_example.py` |
| S-1 Kamala | Coached digital-arrest victim (`APP_DIGITAL_ARREST`), ₹4,80,000 to a new payee | Active probes start `PURPOSE_QUESTION`, `SPELL_BREAKER_DIGITAL_ARREST`; `OTP_STEP_UP` never runs; decision `PROTECTIVE_HOLD` | Prior 0.54 / 0.08 / 0.30 / 0.05 / 0.01 / 0.02; leading hypothesis `APP_DIGITAL_ARREST` ≥ 0.65 | `test_story_behaviour.py::TestKamala` |
| S-1 on the Theatre | The same run, step by step | The committed replay is exactly what the engine computes today | P(`GENUINE`) 0.9125 after the session behaviour → P(`APP_DIGITAL_ARREST`) 0.38283 after the call status → P(`GENUINE`) 0.75201 after the coached answer → P(`APP_DIGITAL_ARREST`) 0.73124 after the spell-breaker → `PROTECTIVE_HOLD` | `test_theatre_replay.py` |
| S-2 Arjun | Genuine: a hospital bill from a new phone, ₹1,80,000 | First active probe `BIOMETRIC_STEP_UP`; `OTP_STEP_UP` never runs; ≤ 2 active probes; decision `RELEASE` | Prior 0.69 / 0.20 / 0.04 / 0.03 / 0.02 / 0.02 | `test_story_behaviour.py::TestArjun` |
| S-3 Ravi | Investment scam already released, ₹3,00,000 into Ring-7 | Investigator approves the top 3 lien candidates | Each of the top 3 has net > 0; every lien ≤ the traced taint; conservation gap 0 on ₹3,00,000 | `test_eng_s3.py` |
| S-4 The reveal | 15 UPI collect-refund victims, no known typology | **Known failure (TD-6).** Not a slide claim yet | Needs ≥ 70% of sessions at P(`UNEXPLAINED`) ≥ 0.35; on the `demo` prior 3 of 15 reached it before ADR-0017, and it is still short after it (`xfail(strict=True)`, #36, #359) | `test_s4_calibration.py` |
| S-5 The results table | B1, B2 and DELPHI side by side | No golden test: the numbers are the evaluation report's (§3) | See §3 | E2E-S5 (`frontend/e2e/evaluation.spec.ts`) renders the three policies |

### 1.2 The detail behind each row

**Worked example** (`test_research_example.py`, fixture `tests/fixtures/kb_research_example.yaml`):

- `test_loss_table_matches_spec`, the loss table at A = ₹4,80,000 (₹):

  | Decision | `GENUINE` | `APP_DIGITAL_ARREST` | `ATO` |
  |---|---|---|---|
  | `RELEASE` | 0 | 456,000 | 432,000 |
  | `HOLD_FOR_REVIEW` | 15,400 | 38,600 | 5,000 |
  | `PROTECTIVE_HOLD` | 22,200 | 5,000 | 5,100 |
  | `DECLINE` | 26,000 | 96,050 | 50 |

- `test_posteriors` (tolerance 1e-3), as `GENUINE` / `APP_DIGITAL_ARREST` / `ATO`:
  - `OTP_STEP_UP` = `PASSED` → 0.593 / 0.374 / 0.033;
  - `CALL_STATUS_BINARY` = `ON_CALL_UNKNOWN_NUMBER` → 0.125 / 0.846 / 0.028;
  - then `SPELL_BREAKER_DIGITAL_ARREST_BINARY` = `HESITATION_OR_APP_SWITCH` → 0.012 / 0.977 / 0.011.
- `test_prior_risk_and_decision`: the prior's decision is `PROTECTIVE_HOLD` at a Bayes risk of
  ₹14,470.00 (± ₹0.10).
- `test_otp_has_zero_value_against_coercion`: the myopic VoI of `OTP_STEP_UP` is ₹0 (± ₹0.10).
- `test_call_status_value`: the myopic VoI of `CALL_STATUS_BINARY` is ₹1,685.80 (± ₹0.10).

**S-1 and S-2** (`test_story_behaviour.py`, KB v1 with every guardrail, fixture priors from
docs/06 §17, all consents given):

- `TestKamala::test_coached_victim_gets_spell_breaker_and_protective_hold`: ₹4,80,000; passive
  `BENEFICIARY_INTEL` = `CLEAN_UNKNOWN`, `COUNTERPARTY_PHONE_RISK` = `LOW_OR_UNKNOWN`,
  `DEVICE_POSTURE` = `KNOWN_DEVICE`, `SESSION_BEHAVIOUR` = `NORMAL`, `CALL_STATUS` =
  `ON_CALL_UNKNOWN_NUMBER`. The coached purpose answer is `PLAUSIBLE_NORMAL_TIMING`, the
  spell-breaker shows `HESITATION_OR_APP_SWITCH`. The first two active probes are
  `PURPOSE_QUESTION` then `SPELL_BREAKER_DIGITAL_ARREST`, no `OTP_STEP_UP`, `PROTECTIVE_HOLD`,
  leading `APP_DIGITAL_ARREST` ≥ 0.65.
- `TestKamala::test_hesitant_session_needs_no_active_probe`: with `SESSION_BEHAVIOUR` =
  `HESITANT_OR_PASTED`, no active probe runs at all; `PROTECTIVE_HOLD` with
  P(`APP_DIGITAL_ARREST`) = 0.84 (± 0.02).
- `test_genuine_elderly_mirror_is_released`: the same amount and prior, but on a call with a
  known contact: 1 to 3 active probes, no `OTP_STEP_UP`, `RELEASE`.
- `TestArjun::test_biometric_first_never_otp_and_release`: ₹1,80,000; passive
  `BENEFICIARY_INTEL` = `CLEAN_KNOWN_ENTITY`, `DEVICE_POSTURE` = `NEW_DEVICE`,
  `CALL_STATUS` = `NOT_ON_CALL`. The first active probe is `BIOMETRIC_STEP_UP`, no
  `OTP_STEP_UP`, ≤ 2 active probes, `RELEASE`.
- `TestArjun::test_without_exclusive_group_both_step_ups_would_run`: without the
  `STEP_UP_AUTH` exclusive group both `OTP_STEP_UP` and `BIOMETRIC_STEP_UP` would run. The group
  is what prevents the double challenge.

**S-1 on the Theatre** (`test_theatre_replay.py`, `frontend/src/theatre/replays/s1.json`,
generated by `s1_replay.py`): the committed replay must match the engine's run on the ENG-S1
fixtures step by step (probe keys, decision and candidates exactly, posteriors within 1e-4).
`test_the_story_is_the_one_eng_s1_pins` asserts the beats: P(`GENUINE`) > 0.85 after the session
behaviour; the call status raises `APP_DIGITAL_ARREST`; the coached answer raises `GENUINE`
again; the spell-breaker takes `APP_DIGITAL_ARREST` to ≥ 0.65; `PROTECTIVE_HOLD`. The exact
figures in §1.1 are the replay's, so they are pinned within 1e-4.

**S-3** (`test_eng_s3.py::test_eng_s3`, real PostgreSQL): the `DEMO_STORY` S3 job releases
Ravi's ₹3,00,000 to Ring-7 and files his complaint; the investigator's top 3 candidates all
have net > 0; each approved lien is > 0 and ≤ the taint traced at approval; the trace starts
from exactly ₹3,00,000 with a conservation gap of 0.

**S-4** (`test_s4_calibration.py`): 15 collect-refund sessions on the `demo` profile; needs a
share ≥ 0.70 at P(`UNEXPLAINED`) ≥ 0.35. The measured share was 3 of 15 (0.20) before ADR-0017 gave an
unseen channel q = 1, and the nightly still records it short after (14 Dec), so the check is
`xfail(strict=True, raises=S4Shortfall)` and `slow` (nightly), by the owner's decision on #36.
Live, 10 to 12 of the 15 victims reach the Scout queue; whether the Scout then finds them a
cluster depends on how many answer the purpose question with "receiving money" (TD-6). The "after" half of ENG-S4 (≥ 80% attributed to the
new typology) has no test yet.

**Not pinned by a golden test:** the baseline verdicts in docs/21 §3 (ENG-S1: B2 `RELEASE`;
ENG-S2: B1 `HOLD_FOR_REVIEW`). Don't put them on the slide as test-proved until a test asserts
them; docs/21 §3 specifies them, and the evaluation report (§3) gives aggregate metrics, not
these per-story verdicts.

## 2. Novelty statement

From research §17.1, its "safest novelty wording for the pitch (use verbatim)":

> To our knowledge, no published patent or product unifies payment-time customer probes,
> investigator evidence requests and post-loss freeze prioritisation under a single Bayesian
> posterior over competing fraud typologies. These include coerced victim, mule, AI agent and an
> open 'unexplained' class. DELPHI selects each next action by expected value of information net
> of cost. Existing systems choose challenges by risk score or threat type (e.g. EMC), score
> coerced behaviour after a challenge (e.g. Callsign), or recommend steps by imitating analysts.
> DELPHI additionally treats probe outcomes as propensity-logged labels, reducing selective-label
> bias without releasing suspected fraud.

**The honest framing** (research §1 "Why it is new" and the §14 Q&A "Is this patented already?"): the closest patents were
opened (EMC '689 and '866, BioCatch '339 and '394, Callsign '735, JPMorgan '631, Vocalink '574,
Micro Focus '374). Each covers an ingredient: challenge selection by threat type (EMC),
coercion-priming challenges with timing analysis (Callsign), information-gain test selection
(the active-diagnosis literature). **The novelty is the unified decision engine, not any single
probe.**

**Never say** (research §17.1): "first to use behavioural responses to scam questions"
(Callsign, Revolut), "first to prioritise recovery by expected value" (JPMorgan 2004), "first to
choose authentication by threat type" (EMC), or "a novel inverse-propensity correction"
(Stripe).

**What the PoC shows of it.** KB v1's payment hypotheses are `GENUINE`, `ATO`,
`APP_DIGITAL_ARREST`, `APP_INVESTMENT`, `MULE` and `UNEXPLAINED`: the AI-agent class in the
wording above is the research's scope, not KB v1's. The Chase ranks liens by net expected
recoverable value (docs/10), not by value of information. If a judge asks, say so.

## 3. Evaluation headline numbers

From the committed report
[`evaluation-eval-2026-12-14.md`](evaluation-eval-2026-12-14.md) (the `eval` profile, seeds 7,
KB v1 `7ae6bb22…`, code `46d7b4f`; #124). Quote no other numbers. Value [95% cluster-bootstrap
CI over customers]. The data is synthetic and fraud is oversampled: say so with any number.

| Metric (docs/22 §4) | B1 | B2 | DELPHI |
|---|---|---|---|
| Fraud ₹ prevented | ₹20.36 cr [₹18.79 cr, ₹22.09 cr] | ₹5.67 cr [₹4.93 cr, ₹6.39 cr] | ₹17.77 cr [₹16.33 cr, ₹19.23 cr] |
| Fraud recall (count) | 60.9% [58.2%, 63.2%] | 14.7% [13.3%, 15.9%] | 50.9% [48.8%, 53.0%] |
| Coercion catch rate | 48.6% [44.7%, 52.2%] | 3.4% [2.7%, 4.2%] | 38.8% [36.1%, 41.4%] |
| Genuine-hold rate | 1.1% [1.1%, 1.1%] | 0.0% [0.0%, 0.0%] | 0.2% [0.2%, 0.2%] |
| Label coverage (held, 7 days) | 6.7% [6.1%, 7.3%] | 98.9% [97.8%, 99.8%] | 91.7% [90.6%, 92.9%] |
| Uncertainty reduced per investigator minute (bits) | 0.0488 [0.0474, 0.0504] | 0.0522 [0.0488, 0.0552] | 0.0836 [0.0791, 0.0884] |
| Typology attribution accuracy | 0.0% | 0.0% | 33.9% [30.9%, 36.7%] |

**What to say.** DELPHI holds about a fifth as many genuine payments as B1 (0.2% against 1.1%)
while stopping 87% of B1's fraud by value, and catches over ten times B2's share of coercion
payments whose OTP passes (38.8% against 3.4%). It gets the most uncertainty out of each
investigator minute, and it is the only policy that names a typology.

**What not to say.** Not that DELPHI beats B1 on both false alarms and fraud stopped: the
pre-registered genuine-hold target (docs/22 §5) is **missed**, because DELPHI prevents about 13%
less fraud than B1. Not that the Chase doubles golden-hour recovery: that target is missed too
(75.4% against the manual baseline's 70.7%), and as written it can't be met (2× 70.7% is over
100%). The hold-resolution target is met only because B1's median is unbounded, and
due-diligence completeness was not measured. The report's last section states each target
plainly; if a judge asks, read from it.

## 4. The 7-minute run-of-show

For the presenter, from how the app works today. Two screens: the presenter's laptop (signed in
as an admin, who also has `demo:drive`) and the projector.

### 4.1 Before the audience (T − 15 min)

**Before the pitch day:** two full rehearsals in a row on the live site (reset, then S-1 … S-5)
with no manual intervention, as #132 asked. The owner decided on 2026-12-15 that these are the
presenter's to run before the pitch, not a gate on the project. A rehearsal that needs a manual
step goes into §4.3.


1. `/admin`: the readiness line is green (dataset and sensing models ACTIVE, none "below its
   gate").
2. **Reset the demo** → "Yes, reset" (`POST /admin/demo/reset`, a `DEMO_RESET` job). Wait for the
   result: rows removed and accounts restored. If it says to restart the api and the worker
   (`restart_needed`, docs/14 §10), the owner restarts them before going on.
3. `/evaluation`: the **newest** run (what the page shows when it opens) has finished and its
   table has all three columns, B1, B2 and DELPHI. A run made through the API can name fewer
   policies (`policies`, docs/16), and a reset keeps it. If any column is missing, an admin
   presses "Run an evaluation (test profile)", which runs every policy. Don't pick an older run
   from the list instead: the choice is the page's own, so the tab opened in step 4 shows the
   newest run again. E2E-S5 allows a `test` run 3 minutes to show its table (docs/21 §4), too long
   for the S-5 slot, so run it here.
4. Open the tabs in order: `/phone?story=S1`, `/theatre?step=0&paused`, `/admin`, `/guardian`,
   `/scout`, `/evaluation`. Opening `/phone?story=S1` stages S-1 (an interactive `DEMO_STORY`
   job); wait until Kamala's phone rings, and answer it on stage.
5. `/admin` → Demo stories → **S-4 The reveal** → **Run the next step** (the victims step). Wait
   until their sessions end, then check that `/scout` shows them under "Unexplained items
   waiting". Don't run the Scout yet: that is the stage beat.

### 4.2 On stage

| Time | Story | Click | Point at |
|---|---|---|---|
| 0:00–0:20 | Open | The `/phone` tab | "Every bank asks the same OTP. DELPHI asks the question that tells the frauds apart." |
| 0:20–2:20 | **S-1 Kamala** | On `/phone`, the unknown caller is already ringing. Press **Accept**, then **Back to DemoBank**: the green call indicator stays in the status bar and "Around the customer" says "On a call, unknown number". Press **Pay ₹4,80,000.00**. Answer the purpose question with the family option after about 6 s, as the persona script does: an answer within 1.5 s (`purpose_fast_s` in `kb/engine.yaml`) reads as `TIMING_ANOMALOUS`, and P(`GENUINE`) falls instead of rising. At the spell-breaker, wait about 11 s, switch tabs once and come back, then tap **No** (the persona script, docs/21 §3) | The DELPHI panel: the call status moves mass to digital arrest; the coached answer moves it back; "why this question" lists the candidates by net value (the OTP can appear there, but it is never issued); the spell-breaker's hesitation takes digital arrest to the lead; the phone turns white with the red shield (`PROTECTIVE_HOLD`) |
| 2:20–3:00 | S-1 on the Theatre | The `/theatre` tab, space to play. The decision lands 33.2 s in (`holdMs` in `src/theatre/replay.ts`); to save time, step past the passive probes with the arrows | The same run as particles: only the surplus mass flies; the shockwave from the winning well is the decision. Golden-tested to 1e-4 (§1.1). This is also the fallback if the live phone fails |
| 3:00–3:50 | **S-2 Arjun** | `/admin` → Demo stories → S-2 Arjun → **Autoplay** (`POST /admin/demo/scenarios/S2/run`, `mode: autoplay`), then the Guardian monitor link → the newest session | The session detail: the first active probe is the biometric, not the OTP (one step-up per session); `RELEASE` within 30 s; the B1 verdict beside it holds a genuine bill |
| 3:50–5:20 | **S-3 Ravi** | `/admin` → S-3 Ravi → **Stage the story** (`POST /admin/demo/scenarios/S3/run`). When it says the complaint is filed, **Start chase**. On `/chase/:id`, keep the recommended top 3 and **Approve selected (3)** | The golden-hour timer; candidates ranked by net expected recoverable value; each lien only for its traced amount; ₹ recovered against ₹ lost while Ring-7 keeps moving money |
| 5:20–6:10 | **S-4 The reveal** | The `/scout` tab: the victims are already in the queue (§4.1 step 5). Press **Run the Scout now** | Unexplained mass is a first-class outcome: what fits no typology is queued for the Scout, not forced into one. "Unexplained items waiting" counts the collect-refund victims. If a cluster appears, open it: its members share "I am receiving money". If none does, say so: too few victims gave that answer to make a group (§4.3) |
| 6:10–7:00 | **S-5 The results** | The `/evaluation` tab | B1, B2 and DELPHI side by side with 95% CIs. Close on the novelty statement (§2) |

### 4.3 Gaps the rehearsal will meet

- **S-4 may end without a cluster.** `/admin`'s S-4 card plays the story's next step (docs/14
  §10, #119), and live 10 to 12 of the 15 victims reach the Scout queue. The Scout clusters
  them on what they answered (ADR-0018, ADR-0019), so a cluster needs at least 5 victims who
  said they expect to receive money; each victim asked says it with probability 0.70, so some
  runs fall short. ENG-S4 is still a known failure (TD-6), and the shadow and promotion steps
  are not part of the 7 minutes. Rehearse it twice: if neither run gives a cluster, narrate the
  queue.
- **No one-click "play all stories".** Each story is started by hand, as above. The spec asks
  for "a 7-minute autoplay script for all stories" (docs/25 M9) without saying it must be one
  button; this page is that script. A sequencer is a follow-up if the owner wants one.
- **The Theatre has Act 1 (S-1) only** (docs/18). The later stories play on the app's screens.
- **S-3 runs once per seed.** A second rehearsal needs the demo reset first (docs/14 §10), which
  the M9 rehearsal (reset → S-1 … S-5) does anyway.
- **Projector.** "Phone only" (the `/phone` toggle; Escape returns) shows the handset alone on
  black, and hides the DELPHI panel with the rest. S-1's reasoning is in that panel, so project
  the full `/phone` page for S-1, or use "Phone only" while the session's `/guardian/:id` page
  shows the reasoning in a second window.
