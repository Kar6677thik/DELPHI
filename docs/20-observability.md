# 20 — Observability

Proportionate to a single-node demo (KISS). There is no tracing backend and no log aggregation
stack. Logs go to stdout (`kubectl logs`), and Prometheus-format metrics are exposed for whatever
scraper the owner runs. If none runs, the in-app metrics pages cover the business KPIs.

## 1. Logging

- `structlog`, JSON lines to stdout. Fields: `ts`, `level`, `event`, `logger`, `request_id`,
  `user_id`, `session_id`/`case_id`/`job_id` when relevant, `kb_version_id`, `duration_ms`.
- Levels: INFO for state transitions and job lifecycle; WARNING for fallbacks (LLM → template,
  adapter timeout, fail-safe decision); ERROR for unhandled exceptions (with traceback).
- Never logged: passwords, session tokens, API keys, raw cookie headers, full account numbers,
  customer names. A redaction processor masks keys matching
  `(?i)(password|token|secret|api_key|authorization|cookie)`.
- Uvicorn access logs are disabled in favour of one structured request log line per request.

## 2. Metrics (`/metrics` on port 9000, cluster-internal only)

`prometheus-client`. Bounded label cardinality: no ids as labels (EFG §24).

- **Where:** both processes listen on `metrics_port` (9000). The api serves only `/metrics`
  there; the worker serves `/metrics` and `/health`. Port 9000 is never routed publicly, and the
  app port's `/metrics` is the SPA page (FR-DEP-04). The body is the classic text format
  (`text/plain; version=0.0.4`), plus the client library's standard `process_*` and `python_*`
  metrics.
- **Which process:** HTTP and SSE metrics come from the api; job metrics from the worker.
  `delphi_jobs_queued` is sampled by the worker's scheduler loop (every
  `worker_poll_interval_s`), with a series for every job type.
- **Guardian metrics (#526)** come from the process whose runner drives the session (`runner`: the
  api for the phone, the worker for simulated customers). They are recorded by the runner, never
  inside a step, since a step may run in a pool process that nobody scrapes (ADR-0016); the
  planner's time comes back with the step's result. A session is counted when it ends, with
  decision `NONE` if the customer cancelled it, and its probe runs are counted then, by their
  final status. A session that `SESSION_TIMEOUT_SWEEP` ends (doc 08 §2) is counted by the worker
  that ran the sweep; a runner that later finds it ended so leaves it uncounted, so no session is
  counted twice (#550).
- **Sampled by the worker (#526):** `delphi_cases_open`, `delphi_case_sla_breached` and
  `delphi_kb_active_version`, every `DELPHI_METRICS_SAMPLE_INTERVAL_S` (15), each statement cut
  off after `DELPHI_METRICS_SAMPLE_STATEMENT_TIMEOUT_MS` (2000). They are sampled on a thread of
  their own, outside the worker's heartbeats, so a slow sample delays no job and never makes the
  worker unhealthy. All are set together once every read succeeded; a failed sample keeps the last
  values. Every case type and protocol has a series. For the KB, 0 means that none is ACTIVE, and
  `NaN` that this process has not sampled it: always so in the api.
- **LLM metrics (#526)** count what `llm_calls` records, in the process that made the call. The
  template's calls are counted, with no tokens.
- **`delphi_jobs_total{status}`:** one per finished attempt: `SUCCEEDED`, `RETRY` (failed,
  queued again with backoff), `FAILED` (no attempts left) or `LOST` (the lease was taken over).

| Metric | Type | Labels |
|---|---|---|
| `delphi_http_requests_total` | counter | method, route template, status class |
| `delphi_http_request_duration_seconds` | histogram | route template |
| `delphi_guardian_sessions_total` | counter | decision, terminal_reason |
| `delphi_guardian_planner_seconds` | histogram | — |
| `delphi_guardian_passive_phase_seconds` | histogram | — |
| `delphi_probe_runs_total` | counter | probe_key, status |
| `delphi_probe_yield_degraded` | gauge | source_key |
| `delphi_cases_open` | gauge | type, protocol |
| `delphi_case_sla_breached` | gauge | type |
| `delphi_jobs_total` | counter | type, status |
| `delphi_job_duration_seconds` | histogram | type |
| `delphi_jobs_queued` | gauge | type |
| `delphi_llm_calls_total` | counter | purpose, status, provider |
| `delphi_llm_tokens_total` | counter | direction (`input`, `output`) |
| `delphi_sse_clients` | gauge | — |
| `delphi_kb_active_version` | gauge | — (value = version id) |

## 3. Health

- `/api/v1/health` (liveness and startup probe): process up; returns the version. Never
  touches the DB, so a DB outage does not trigger restart loops.
- `/api/v1/ready` (readiness): DB ping (≤ 500 ms), Alembic head matches, an ACTIVE KB exists
  (from M1). 503 lists the failing checks. Dataset and model readiness are **not** readiness
  conditions; they are reported by `/api/v1/status`, and feature endpoints return
  `503 NOT_INITIALISED` until they are ready.
- The worker exposes `/health` on port 9000 and is ready when the job loop heartbeat is less
  than 30 s old.

## 4. Alerts (in-app; no paging for a demo)

The Overview page shows an alert banner for: job failures in the last hour; jobs queued > 10
minutes; LLM fallback rate > 50% over the last 20 calls; `PROBE_YIELD_DEGRADED`; SSE outbox lag
> 30 s; backup older than 36 h (latest `ops_backup_runs` row).

**Implementation (#126).** `GET /metrics/summary` computes the alerts on request:
- `JOB_FAILURES`: FAILED jobs that finished in the last hour;
- `JOBS_QUEUED`: QUEUED jobs whose `run_after` is more than 10 minutes ago;
- `LLM_FALLBACK`: more than half of the last 20 `llm_calls` rows are template rows while a model provider is in use (template mode alone raises nothing);
- `PROBE_YIELD_DEGRADED` (#356): the sources whose probe yield is degraded on the clock's UTC day, from `probe_yield_daily` (doc 12 §5). It is computed by `delphi.learning`, which the platform doesn't import, so the metrics route adds it;
- `BACKUP_AGE` (#528): the latest `SUCCEEDED` row of `ops_backup_runs` finished more than `DELPHI_ALERT_BACKUP_MAX_AGE_H` (36) hours ago, or there is none. A `FAILED` run does not reset the age. The backup CronJob writes the rows (doc 23 §8);
- `SSE_OUTBOX_LAG` (#528): the oldest `outbox_events` row after the event hub's position (the last id the api process's listener has read, doc 04 §5.5) is older than `DELPHI_ALERT_OUTBOX_LAG_S` (30) seconds. Its count is the events waiting. Before the listener's first read there is no position, and nothing is raised.

`alerts_not_tracked` lists the alerts the process cannot measure, so a quiet banner is not read as all-clear. A served api measures every one, so it is empty; an app built without an event hub (tests, contract generation) lists `SSE_OUTBOX_LAG`.

## 5. Deployment verification

The deploy workflow polls `GET https://<public host>/api/v1/health` until `version` equals the
pushed commit SHA (doc 23 §4). This is the production verification step (EFG §23).
