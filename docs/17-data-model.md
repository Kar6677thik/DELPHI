# 17 — Data model (PostgreSQL 16)

## 1. General rules

- SQLAlchemy 2.0 models plus **Alembic** migrations (`backend/migrations/`). Every schema change
  is a migration. There is no `create_all` outside tests.
- Migrations follow **expand → migrate → contract** across releases, so a running old pod keeps
  working during a rolling update (EFG §6). Destructive changes (drop or rename a column) need
  two releases.
- Primary keys are `uuid` (UUIDv7, generated in the app), except append-only logs, which use
  `bigint generated always as identity`.
- Money `bigint` paise with `CHECK (x >= 0)` where applicable. Probabilities `jsonb`
  (`{key: float}`). Timestamps `timestamptz`.
- Every table has `created_at timestamptz not null default now()`, except append-only logs
  (`audit_log`, `outbox_events`, `trace_events`, …), whose `at` column is the creation time.
  Mutable aggregates have `version int not null default 1`.
- Foreign keys are always declared and indexed. Enums are PostgreSQL `text` + `CHECK (col IN …)`,
  which are easier to evolve than native enums.
- All queries are parameterised (SQLAlchemy). No string-built SQL.

## 2. Schemas and roles

| Schema | Contents | Role access |
|---|---|---|
| `bank` | simulated bank entities (customers … complaints) | app: read/write |
| `delphi` | product tables (sessions, cases, KB, jobs, audit …) | app: read/write; `audit_log`: INSERT/SELECT only |
| `sim_truth` | ground truth | `delphi_sim` role only. The app role `delphi_app` has **no grant** |

Two database roles: `delphi_app` (used by the api) and `delphi_sim` (used by the `sim` and
`evaluation` code paths in the worker, which hold a second connection pool). The DSN for each
comes from the Secrets in doc 23 §4 (the api's Secret holds only the app role's URL).

- **Who creates the roles.** In the home deployment, the Postgres init script creates both as
  LOGIN roles with passwords from Secret `delphi-postgres` (doc 23 §4). The first migration creates them as
  NOLOGIN roles only if they do not exist yet (CI, a fresh local database), then applies the
  grants. Roles are cluster-wide and are never dropped by a downgrade.
- **Who owns the schema.** Migrations run as one owner role (`DELPHI_MIGRATE_DATABASE_URL`; the
  `postgres` superuser in the home deployment), always the same one, because the default
  privileges below belong to the role that creates the tables.
- **Grants.** `delphi_app`: USAGE on `delphi` and `bank`, DML on their tables and sequences
  (via default privileges), no DDL. `delphi_sim`: the same plus `sim_truth`. Both:
  INSERT/SELECT only on `audit_log`; SELECT on `public.alembic_version` (for `/ready`).

## 3. Tables

### `bank` schema

```
customers(id, display_name, age, language, is_vulnerable, disability_flag, segment, income_band,
          consent_call_status bool, home_city, persona_key null unique, created_at)
accounts(id, customer_id null → customers, bank_code, is_merchant bool, merchant_category null,
         opened_at, kyc_level, status, balance_paise bigint, phone_number null, vpa unique null,
         created_at, version)
devices(id, customer_id → customers, fingerprint, os, first_seen_at)
payees(id, customer_id, account_id, label, added_at, unique(customer_id, account_id))
payments(id, payer_account_id, payee_account_id, amount_paise > 0, channel, initiated_at,
         device_id null, status, origin, executed_at null, scheduled_by null, created_at,
         story_local_time null,  -- a DEMO_STORY payment's scripted IST "HH:MM" (doc 14 §10)
         story null)             -- the demo story it plays (S1…S4): its scripted prior (#291)
   idx: (payer_account_id, initiated_at), (payee_account_id, initiated_at), (status)
ledger_entries(id bigint identity, account_id, payment_id, delta_paise, balance_after_paise, at)
   idx: (account_id, at)
session_telemetry(payment_id pk → payments, typing_cadence_z, paste_on_account_field bool,
                  max_field_dwell_s, remote_access_active bool, screen_share_active bool,
                  on_call bool, call_counterparty_known bool null, session_duration_s)
login_events(id, customer_id, device_id, ip_prefix24, lat, lon, city, at)  idx (customer_id, at)
crm_events(id, customer_id, type, at)
complaints(id, reported_at, victim_customer_id, channel, category, payment_ids uuid[],
           counterparty_account_ids uuid[])
account_scores(account_id pk, p_mule, computed_at, model_artifact_id)
sim_registry_listings(account_id pk, listed_at)
sim_phone_risk(phone_number pk, category)
sim_schedule(id, due_at, kind (TRANSFER|TICKET_ACK|BACKGROUND_PAYMENT), payload jsonb,
             done_at null)           idx (done_at nulls first, due_at)   -- labels live in sim_truth.label_schedule
```

Migration 0002 creates these tables, with SQLAlchemy Core definitions in `delphi.sim.bank`.
Choices the list above leaves open:

- Enums are CHECKed where doc 05 fixes the values: `language`, `income_band`, `bank_code`,
  `kyc_level`, payment `channel`, `status` and `origin`, complaint `channel`, `sim_phone_risk`
  `category` (`VERY_HIGH|HIGH|MEDIUM|LOW`) and `sim_schedule.kind`. Migration 0003 adds CHECKs
  for the value sets the generator fixes (#17, `sim/config/generator.yaml`):
  - customer `segment`: `RETAIL`
  - `merchant_category`: the nine categories of doc 14 §3
  - device `os`: `ANDROID|IOS`
  - CRM `type`: `SIM_SWAP_REPORTED|DEVICE_LOST_REPORTED`
  - complaint `category`: `UNAUTHORISED_TRANSACTION|DIGITAL_ARREST_SCAM|INVESTMENT_SCAM`

  Account `status` stays plain `text`: the freeze and lien states are Chase's to define (M6).
  A new value widens its CHECK in a later migration.
- `delphi.sim.writer` streams a generated dataset in with `COPY … FROM STDIN` (psycopg 3), one
  table at a time in foreign-key order, in one transaction, as `delphi_sim` (#58). The column
  lists come from the records; columns they lack take their defaults. A failed COPY raises the
  same SQLAlchemy error an insert would, and the transaction rolls back.
- `payments.scheduled_by → sim_schedule`; `ip_prefix24` is a `cidr` /24; `balance_paise`,
  `balance_after_paise ≥ 0`; `delta_paise ≠ 0`.
- `login_events`, `crm_events` and `ledger_entries` are event logs: `at` is their creation time.
  Every other table has `created_at` (§1).
- `account_scores` is created by migration 0007 with `delphi.model_artifacts`, which its
  foreign key needs (TD-7, #88). The mule scorer writes it; the generator never does.

### `delphi` schema

```
users(id, username unique, display_name, password_hash, role, disabled bool, created_at, version)
auth_sessions(id (random 256-bit, stored hashed), user_id, created_at, expires_at, last_seen_at,
              ip, user_agent)
idempotency_keys(key, user_id, endpoint, request_sha256, response_status, response_body jsonb,
                 created_at, primary key(key, user_id))

kb_versions(id serial, status, parent_id null, content jsonb, content_sha256, change_summary,
            created_by, approved_by null, created_at, activated_at null, retired_at null,
            rollback_reason null, version)
   unique index on (status) where status = 'ACTIVE'; unique index on (status) where status = 'SHADOW'

guardian_sessions(id, payment_id unique → bank.payments, status, decision null, terminal_reason null,
                  kb_version_id, prior jsonb, p_model jsonb, anomaly_percentile, open_mass,
                  open_mass_shares jsonb, top_features jsonb, posterior jsonb, risk_by_decision jsonb,
                  unexplained bool, mode (LIVE|AUTOPLAY|EVAL), runner (API|WORKER), rng_seed bigint,
                  started_at, decided_at null, case_id null, baseline_decisions jsonb,
                  dd_pack_complete bool, version)
   -- migration 0010 (#94); case_id's foreign key to cases is added by the cases migration (#97)
   -- 0027 (#353): partial index (decided_at, id) where status = 'DECIDED', for the learning
   -- run's keyset read (cases use cases_opened_at_idx)
   -- 0031 (#129): partial index (decided_at) where decided_at is not null, for the Overview's
   -- KPI window; (decision, started_at, id) where decision is not null and (status, started_at,
   -- id) where status <> 'DECIDED', for the monitor's filters (§5)
   -- 0035 (#379): partial index (decided_at) where mode = 'AUTOPLAY' and runner = 'WORKER' and
   -- case_id is null, for BACKGROUND_PRUNE's oldest-first read (§6)
probe_runs(id, session_id, seq int, probe_key, mode (PASSIVE|ACTIVE), status, selected_by null,
           propensity null, eligible_set jsonb, candidates jsonb, lookahead_depth, voi_myopic_paise,
           net_value_paise, cost_paise, variant_id null, language null, raw_response jsonb,
           outcome null, posterior_before jsonb, posterior_after jsonb, info_yield_bits null,
           started_at, completed_at null, exploration_set jsonb null, unique(session_id, seq),
           unique(session_id, probe_key))
   partial unique (session_id) where status = 'AWAITING_CUSTOMER'   -- migration 0010
   -- 0031 (#129): (session_id) include (mode, status, probe_key, info_yield_bits), for the
   -- Overview's probe KPIs (§5)
   partial index (completed_at) where status = 'COMPLETED'           -- migration 0030 (#356),
   -- built CONCURRENTLY: probe_runs is a Guardian write table
   -- exploration_set (migration 0036, #319): the planner's E (doc 06 §10), a sorted array of
   -- source keys, on an ACTIVE run with a propensity, holding its own probe_key (a CHECK).
   -- Runs before 0036 have NULL.

cases(id, type, protocol, status, subject_payment_id null, subject_account_id null,
      guardian_session_id null, kb_version_id, prior_components jsonb, posterior jsonb,
      recommended_decision, risk_by_decision jsonb, leading_hypothesis, campaign_id null,
      amount_at_stake_paise, opened_at, sla_due_at, disposition null, disposition_typology null,
      disposition_confidence null, is_override bool, override_rationale null, disposed_by null,
      disposed_at null, dd_pack_complete bool, unexplained bool, version)
   partial unique (subject_payment_id) where status <> 'DISPOSED';
   partial unique (subject_account_id) where status <> 'DISPOSED' and type = 'ACCOUNT_REVIEW'
   -- migration 0012 (#97). recommended_decision and risk_by_decision are null until the case
   -- console evaluates the case (#103); campaign_id gets its foreign key with `campaigns` (M5).
   -- CHECKs: the subject matches the type (a PAYMENT_HOLD names its Guardian session too, and a
   -- composite FK (guardian_session_id, subject_payment_id) → guardian_sessions (id, payment_id)
   -- keeps it the payment's own); DISPOSED ⇔ disposition and disposed_at; the disposition fits
   -- the type; CONFIRM_FRAUD names its typology; disposition_confidence smallint 1–5; an
   -- override has a rationale of ≥ 20 characters. 0012 also adds guardian_sessions.case_id →
   -- cases.id, DEFERRABLE so demo reset can delete the pair in one transaction.
evidence_records(id, case_id, source_key, outcome, raw jsonb, record_refs jsonb, fetch_ms,
                 posterior_before, posterior_after, info_yield_bits, rank_at_request,
                 net_value_at_request_paise, requested_by, requested_at, narrative null,
                 narrative_source null, narrative_citations jsonb null, superseded_by null)
       -- migration 0013 (#102); unique (case_id, source_key) WHERE superseded_by IS NULL;
       -- superseded_by is DEFERRABLE INITIALLY DEFERRED (a refresh points at its successor)
trace_events(id bigint identity, case_id, user_id null, type, payload jsonb, at)
       -- migration 0015 (#108); type is one of the doc 09 §5 events (a CHECK); user_id is null
       -- for an event no person caused (CASE_OPENED); idx (case_id, at), idx (user_id)
police_alert_drafts(id, case_id, status (DRAFT|SENT_SIMULATED|DISCARDED), payload jsonb,
                    acted_by null, acted_at null)
       -- migration 0014 (#106); unique case_id; acted_by and acted_at set iff not DRAFT
campaigns(id, leading_hypothesis, case_count, f3_stage_max, expected_loss_paise,
          vulnerable_victims, rank_score, merged_into null, created_at, updated_at)
       -- migration 0022 (#107); idx (rank_score desc, id desc); f3_stage_max is always null
       -- in the PoC (doc 05 §5, TD-18)
       -- WHERE merged_into IS NULL AND case_count > 0 (the list's filter and order);
       -- cases.campaign_id gets its foreign key here (NOT VALID, then VALIDATE), with an index
case_summaries(case_id pk → cases ON DELETE CASCADE, record_ids jsonb, summary, source
               (LLM|TEMPLATE), citations jsonb, created_at, updated_at)
       -- migration 0038 (#530); the DD pack's summary (doc 09 §7), written by LLM_CASE_SUMMARY
       -- for record_ids, the case's current evidence records oldest first; shown only while
       -- they are still current, and replaced by the summary of a newer set
case_entities(case_id → cases ON DELETE CASCADE, entity, pk(case_id, entity))
       idx (entity, case_id)
       -- 0017 (#107): "device:…", "account:…" or "ip24:…", written once per case
campaign_watermark(id = 1, at, case_id)   -- 0017 (#107): CAMPAIGN_RECOMPUTE's position; it
       -- takes touches at least DELPHI_CAMPAIGN_SETTLE_LAG_S old, by cases.opened_at,
       -- cases.disposed_at (idx) and evidence_records.requested_at (idx (requested_at, case_id))
review_sweep_failures(account_id pk, attempts, last_error, next_attempt_at, created_at,
                      updated_at)
       -- migration 0023 (#290); a candidate of ACCOUNT_REVIEW_SWEEP whose review failed to
       -- open, skipped until next_attempt_at; deleted when its review opens (doc 09 §1)
labels(id, subject_type, subject_id, hypothesis_key, label_source, known_at, created_at,
       unique(subject_type, subject_id, label_source))   idx (subject_type, known_at)
       -- migration 0011 (#159); delphi.platform.labels; filled by LABEL_DELIVERY (doc 14 §8)
       -- subject_id has no foreign key: the subject is a payment or an account (polymorphic).
       -- The exceptions to "foreign keys are always declared" (§1) are these polymorphic ids:
       -- label_schedule.subject_id, labels.subject_id, scout_queue_dismissals.subject_id and
       -- shadow_evaluations.subject_id

chase_operations(id, complaint_id null, source_payment_ids uuid[], status, reported_at,
                 reported_loss_paise, kb_version_id, golden_hour_ends_at, last_traced_at,
                 metrics jsonb, created_by, created_at, version)
   partial unique (complaint_id) where status = 'OPEN'   -- migration 0033 (#449, doc 10 §1)
       -- candidates, liens and tickets go with their operation (ON DELETE CASCADE): only the
       -- demo reset deletes an operation (doc 14 §10)
chase_candidates(id, operation_id, account_id, hop, taint_paise, balance_paise, p_present, p_mule,
                 erv_paise, wrongful_cost_paise, net_paise, rank, recommended bool, traced_at)
chase_flows(operation_id, seq, payment_id, from_account_id, to_account_id null, from_hop,
            to_hop null, at, taint_paise, in_flight bool)
       -- the last trace's taint flows, rewritten by every trace and re-trace (doc 10 §7, #115)
liens(id, operation_id, candidate_id, account_id, bank_code, amount_paise,
      taint_at_approval_paise (amount ≤ it), status, recorded_reasons,
      evidence_refs jsonb, approved_by, approved_at, placed_at null, review_due_at null,
      released_at null, release_reason null)
cfcfrms_tickets(id, lien_id, target_bank, status (DRAFTED|SENT_SIMULATED|ACKNOWLEDGED|EXPIRED),
                payload jsonb, sent_at, acknowledged_at null)

scout_runs(id, job_id, started_at, finished_at, n_items, n_clusters, params jsonb)
scout_clusters(id, run_id, size, member_refs jsonb, distinguishing_features jsonb,
               outcome_profile jsonb, created_at, described_name null, description null,
               description_source null)
       -- 0039 (#530): LLM_TYPOLOGY_DESCRIPTION's suggestion; all three NULL or all set, with
       -- description_source LLM or TEMPLATE (a CHECK)
typology_drafts(id, cluster_id null, status, revision int, spec jsonb, last_edited_by,
                editors uuid[] (every user who ever saved a revision),
                backtest_report jsonb null, backtested_revision null, shadow_kb_version_id null,
                approved_by null, rejected_reason null, created_at, updated_at, version)
       -- status CANDIDATE|DRAFT|BACKTESTED|IN_SHADOW|PROMOTED|REJECTED|SUPERSEDED (a CHECK)
scout_queue_dismissals(subject_type (GUARDIAN_SESSION|CASE), subject_id, reason, dismissed_by,
                       dismissed_at, primary key(subject_type, subject_id))   -- #117, docs/11 §1
shadow_evaluations(id bigint identity, kb_version_id, subject_type, subject_id, posterior jsonb,
                   decision, would_select_first null, agrees bool, at)
                   -- migration 0025 (#119); subject_id is a Guardian session or a case
                   -- (polymorphic, no foreign key, §1)
                   -- 0035 (#379): partial index (subject_id) where subject_type =
                   -- 'GUARDIAN_SESSION', for BACKGROUND_PRUNE's delete (§6)

learning_runs(id, job_id null unique (on delete set null), parent_kb_version_id, base_kb_version_id,
              candidate_kb_version_id null, report jsonb, created_at)   -- migration 0026 (#120)
learning_contributions(subject_type, subject_id, source_key, learning_run_id (on delete cascade),
                       primary key(subject_type, subject_id, source_key))
                       -- index on learning_run_id; subject_id is a session or a case (§1)
learning_skips(subject_type, subject_id, active_kb_version_id, learning_run_id (on delete cascade),
               primary key(subject_type, subject_id, active_kb_version_id))
               -- read under that ACTIVE but taught nothing; index on learning_run_id
probe_yield_daily(source_key, day, n, mean_info_yield_bits, primary key(source_key, day))
       -- migration 0030 (#356); day is a UTC date; n > 0; PROBE_YIELD_DAILY rebuilds the
       -- 70 days the endpoint reads and deletes older days (#406); no alert is stored (doc 12 §5)

question_variants(id, probe_key, language, text, options jsonb, status, generated_by (HUMAN|LLM),
                  llm_call_id null, job_id null, reviewed_by null, reviewed_at null,
                  included_in_kb_version null, created_at, source_sha256 null)
       -- migration 0028 (#110); reviewed ⇔ not PENDING_REVIEW; included only if APPROVED;
       -- llm_call_id ⇔ LLM; text 1–300 chars; idx (status, created_at, id), (job_id),
       -- (included_in_kb_version); reviewed_by has no FK (the audit chain names the reviewer);
       -- source_sha256 (0032, #376): the canonical question drafted from, null before 0032
       -- No `variant_exposures` table: rotation (doc 07 §9) reads when the payer was last shown
       -- each variant from `probe_runs.variant_id` and `started_at` over their earlier sessions

model_artifacts(id, kind (PRIOR|ANOMALY|MULE), version, status (ACTIVE|RETIRED|FAILED_GATE),
                gate_passed bool, dataset_id null, job_id null, trained_at, training_cutoff,
                metrics jsonb, feature_list jsonb, blob bytea, sha256, activated_at null,
                retired_at null)   unique (kind, version); partial unique (kind) where ACTIVE
                -- migration 0007
datasets(id, job_id unique → jobs, profile (test|demo|eval), seed, generator_version,
         status (READY), stats jsonb, seed_completed_at null, created_at)   -- migration 0005
evaluations(id, job_id unique, profile (test|eval), dataset_seed, policies jsonb, seed,
            metrics jsonb, report text, created_at)   -- migration 0024; kept by the demo reset

jobs(id, type, status (QUEUED|RUNNING|SUCCEEDED|FAILED|CANCELLED), params jsonb, result jsonb null,
     error text null, progress real, attempts int, max_attempts int default 3,
     idempotency_key unique, locked_by null, locked_until null, run_after timestamptz,
     created_by null, created_at, started_at null, finished_at null)
   idx (status, run_after); idx (type, finished_at) (migration 0020, the Scout auto-trigger's back-off)
outbox_events(id bigint identity, type, entity_id, payload jsonb, at)   idx (at)
ops_backup_runs(id bigint identity, finished_at default now(), file_name null, size_bytes null,
                status (SUCCEEDED|FAILED))   -- migration 0037 (#528); written by the backup CronJob
                (doc 23 §8), read by the Overview's BACKUP_AGE alert (doc 20 §4); kept by the demo reset
llm_calls(id, purpose, provider, model null, prompt_version, request_redacted jsonb null,
          response jsonb null, status, validation jsonb, input_tokens, output_tokens, latency_ms,
          created_at)   -- migration 0008; one row per attempt, the model's and the template's
audit_log(id bigint identity, at, actor_type (USER|SYSTEM|ENGINE|LLM|JOB), actor_id null, action,
          entity_type, entity_id, payload jsonb, prev_hash bytea, hash bytea)
```

### `sim_truth` schema

```
scenario_instances(id, scenario_type, hypothesis_key, params jsonb, started_at)
payment_truth(payment_id pk, scenario_instance_id, is_fraud bool, hypothesis_key, coached bool)
account_truth(account_id pk, is_mule bool, ring_id null, layer null)
response_overrides(scenario_type, source_key, coached bool, probs jsonb,
                   pk (scenario_type, source_key, coached))      -- frozen response models
label_schedule(subject_type, subject_id, hypothesis_key, label_source, due_at, delivered bool,
               pk (subject_type, subject_id, label_source))  idx (due_at) where not delivered
schedule_truth(schedule_id pk → bank.sim_schedule, reason (SALARY|MULE_FORWARDING),
               flow null, session bool)                          -- migration 0004
persona_manifests(dataset_id pk → delphi.datasets on delete cascade, manifest jsonb)  -- 0005
```

`delphi.datasets` has a row per dataset the `GENERATE_DATASET` job wrote (#19). The job writes
the bank rows, this row and the persona manifest in one transaction, so a row only exists
`READY`; `job_id` lets a retried attempt find what an earlier one committed. `stats` holds the
row counts and the doc 14 stats report. `seed_completed_at` is the marker demo reset deletes
back to (doc 14 §10). The bank tables hold one dataset (their ids are deterministic), so a
second one is refused until the bank is reset. `persona_manifests` keeps the persona manifest
(doc 14 §6) for the story runners; it is ground truth because it names the scripted rings and
the story payees. The api finds the personas themselves through `bank.customers.persona_key`.

`bank.sim_schedule` payloads carry only what executing a transfer needs (payer, payee, amount,
channel). Why a scheduled transfer exists is ground truth, kept in `schedule_truth` (#56).

Ground truth references the bank (`payment_truth.payment_id → bank.payments`,
`account_truth.account_id → bank.accounts`, `schedule_truth.schedule_id → bank.sim_schedule`)
with the default NO ACTION, so deleting a bank row
that truth still describes fails instead of silently dropping the truth. `response_overrides`
keys coached rows separately (doc 14 §5.2) and stores `probs` as `{outcome: p}`. As everywhere
(§1), every table also has `created_at`. The `delphi.sim.truth` module holds the SQLAlchemy Core
definitions; only `delphi.sim` and `delphi.evaluation` may import it (doc 04 §4.1 rule 5).

## 4. Audit hash chain

`hash = SHA-256(prev_hash || canonical_json({at, actor_type, actor_id, action, entity_type,
entity_id, payload}))`, and the genesis `prev_hash` is 32 zero bytes. Writes take a transaction
advisory lock (`pg_advisory_xact_lock(42)`), so the chain is serial. A write is two statements:
the lock, then one INSERT that reads the previous hash and computes the SHA-256 in PostgreSQL
(`sha256`, the same bytes as above), so the lock is held for as few client round trips as
possible (#285). Every advisory lock key
lives in `delphi.platform.locks`, and a test checks that they are distinct (#78): 42 the audit
chain, 43 outbox publishing (doc 04 §5.5), 44 the bootstrap admin, 45 dataset requests, 46
dataset writes, 47 loading KB v1, 48 storing a sensing model artifact, 49 label delivery
(#263), 50 the ACCOUNT_REVIEW sweep (doc 09 §1), 51 the demo reset, 53 the campaign recompute
(doc 05 §5), 54 `MULE_SWEEP` (doc 13 §6); and class 52 for the two-key lien-account locks
`(52, hashtext(account_id))` (doc 10 §5, FR-CHS-05); 55 `RUN_SCOUT` (doc 11 §2); 56 a
`CHASE_RETRACE` re-trace batch (doc 10 §5); 57 `RUN_BACKTEST`'s replay (doc 11 §4); 58 queuing
`RUN_EVALUATION` (doc 22); 59 the KB lifecycle: entering shadow, promotion and rollback (doc 07
§1, #119); 60 queuing `RUN_LEARNING` and 61 a learning run (doc 12 §2, #120); 62 a `SIM_TICK`'s
transfers (doc 10 §5, #323); 66 the chase API writes, taken shared, against the demo reset,
which takes it exclusively (doc 14 §10, #393); class 65 for a chase start's lock on its complaint
`(65, hashtext(complaint_id))` (doc 10 §1, #408) and class 69 for its locks on its payments
`(69, hashtext(payment_id))` (#559), taken after 66, the complaint's first, then the payments' in id
order. Verifying a
window checks that its first entry links to the entry just before the window (or to the genesis
hash), so a deleted or edited earlier entry is caught too. `GET
/admin/audit/verify?from=&to=` recomputes the chain. The DD pack verifies the entries for its
subject. Audited actions: every state transition of every aggregate, logins (success and
failure), role changes, KB promotions, rollbacks, lien approvals, police-alert sends and demo
resets.

## 5. Indexing and performance notes

- Feature queries depend on `payments(payer_account_id, initiated_at)` and
  `ledger_entries(account_id, at)`.
- Chase reads the ledger since t0 for the traced component only. It loads in batches by
  account and repeats until there are no new accounts.
- The `eval` profile (~1.8M payments) is processed by the evaluation harness **in memory**
  (pandas/numpy); it is not queried row by row.
- Run `EXPLAIN ANALYZE` on the five hottest queries (feature snapshot, guardian list, case list,
  chase ledger scan, metrics summary) as part of M9 (doc 25). Each must be < 50 ms on the demo
  profile.

### 5.1 Measurements (#129, 2026-12-08)

**How.** A fresh `demo` bank (226,664 payments, 445,438 ledger entries, 4,610 accounts) with
3,247 Guardian sessions run through the worker's Guardian (43 cases, 5,682 probe runs). The hot
reads went through the real API. PostgreSQL 16 recorded every statement with `pg_stat_statements`
and logged its plan with `auto_explain` (`log_analyze`, `log_buffers`). Then
`EXPLAIN (ANALYZE, BUFFERS)` ran on each hot read. Times are per statement, on a laptop.

The live demo adds a background session every 20 s on average (doc 14 §8), about 4,300 a day. So
the reads were also run on a copy with the sessions replicated over 30 days: 97,410 sessions and
170,460 probe runs. That is a demo left running for a month.

| Hot query | Fresh `demo` | One month, before 0031 | One month, with 0031 |
|---|---|---|---|
| Session creation (Guardian's reads per session) | every read ≤ 20 ms; the slowest, a probe's payee-history count (`probes/sim_adapters.py`), mean 5.0 ms; the rest mean ≤ 0.9 ms | n/a: per payment | n/a |
| Feature snapshot (payer, payee and login history) | mean 0.7–0.9 ms, max 9.6 ms | n/a: per payment | n/a |
| Case queue (`GET /cases`, with or without `status`) | ≤ 1.6 ms | n/a: 43 cases | n/a |
| Chase ledger scan (`POST /chase/operations`) | ≤ 13 ms, for sources whose payee paid on 210–221 times | n/a: bounded by the trace | n/a |
| Metrics summary, Guardian KPIs (six reads) | ≤ 18 ms each | 86–305 ms each, 884 ms in all | 1.4–12.9 ms each, 42 ms in all |
| Guardian list, unfiltered or `status=DECIDED` | 0.2–0.4 ms | 0.3 ms | 0.3 ms |
| Guardian list, a rare `decision` or open `status` | ≤ 1 ms | 105–118 ms | ≤ 0.4 ms |

**Whole requests.** Warm requests through the API on the fresh `demo` took 9–23 ms for
`GET /cases`, 34–42 ms for `GET /metrics/summary` and 9–31 ms for `GET /guardian/sessions`; the
first call of each was slower (up to 186 ms) while connections and caches warmed. A chase from
one of those heavy sources took 92–199 ms warm: about 60 ms of it is the operation's ~31
statements, the rest is the trace and the candidate scoring in Python. The chase POST is a
write an investigator makes once per complaint, not a read.

**What 0031 changes.** Before it, the KPI reads' window `decided_at IS NOT NULL AND decided_at
>= since AND decided_at < until` matched no index, so each read scanned every session. The
two probe-run reads scanned every probe run. A monitor filter on a rare value walked
`started_at` past every other session. Migration 0031 adds four indexes (§3). The test
`test_hot_query_indexes.py` checks that the code's own SQL still reaches them. 0030's partial
index on `completed_at` also matches the yields read's `status = 'COMPLETED'`, but it doesn't
bound the window, so through it the read takes every completed run. The window's runs come
through their sessions and the covering index.

**Not changed, with the reasons:**

- **Session creation.** Its reads are per payment and indexed. The only statement over 50 ms is
  waiting on `pg_advisory_xact_lock`: the audit chain's lock (§4) and the outbox's (doc 04
  §5.5). There are two per session, mean 2.3 ms and up to 93 ms with the Guardian's concurrent
  sessions. That wait is a throughput limit, not a plan, and belongs to #285.
- **Training and seeding** (`TRAIN_SENSING`, `GENERATE_DATASET`) scan whole tables by design, for
  up to 1.4 s a statement. They are jobs, not hot queries.
- **Label delivery** (`LABEL_DELIVERY`) updates `sim_truth.label_schedule` in statements that
  took 20–100 ms (median 35 ms) during the seed. That is a simulator job, not a hot query.
- **Parallel plans on Windows.** With parallel workers allowed, PostgreSQL on Windows plans the
  month-scale probe-run reads in parallel: 150–220 ms against 6–13 ms without workers. Nearly
  all of it is starting the workers, because Windows starts a new process for each one. The
  numbers above are without parallel workers. On Linux (CI, the k3s deployment) workers are
  forked; that was not measured here.

## 6. Retention

| Data | Retention |
|---|---|
| `llm_calls.request_redacted/response` | 30 days, then nulled (`RETENTION_SWEEP` job, daily) |
| `outbox_events` | 24 h |
| `idempotency_keys` | 24 h |
| `auth_sessions` | until expiry (12 h idle / 7 days absolute), then deleted |
| A background live session's detail (doc 14 §8): its `guardian_sessions` row, `probe_runs`, `shadow_evaluations`, `session_telemetry`, `payment_truth` and scenario instance | 90 days after its decision (`DELPHI_BACKGROUND_RETENTION_DAYS`), then deleted by `BACKGROUND_PRUNE` (hourly, bounded batches, #379). The payment, its ledger entries, login, payee and device stay |
| Everything else | Kept until a demo reset or dataset regeneration |

**Why 90 days, and why the payment stays (#379).** The retention must cover every reader of
those rows: the drift detector rebuilds `probe_yield_daily` from the probe runs of its range,
2 × (`yield_recent_days` + `yield_baseline_days`) = 70 days by default (doc 12 §5; the settings
refuse a shorter retention), and the Overview's KPI window reaches 30 days. The bank's books are
kept: the demo reset puts balances back from the ledger entries of the payments it deletes (doc
14 §10), and the sensing features read the payer's payment history (30-day baseline, doc 13), so
deleting the payment would break both. At about 4,300 background sessions a day this holds about
390,000 sessions' detail; the payments and ledger entries, a few narrow rows each, still grow.
