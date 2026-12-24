# 23 — Deployment and operations

ADR-0015 (manual, approved deploys; shared host tunnel), which supersedes ADR-0009, and
ADR-0010 (public access through Cloudflare Tunnel, protected by the app login).

**Rules:**
- A deploy happens only when the owner runs **Deploy** (`workflow_dispatch`) and approves it.
  Merging to `main` never deploys.
- CI holds a cluster credential only for namespace `delphi`, and can only change images and run
  Jobs there.
- This repo is public. It never contains the server's addresses, tailnet names or tags, ports,
  account IDs or secret values. Those live in GitHub environment variables and secrets, or in
  the operator's local bootstrap overlay (§4).

```
owner: Actions → Deploy → Run workflow (on main) [seed: no]
   │
   ▼
guard (ref is main) ─► ci (full CI on that commit) ─► publish
   publish: build the image → push ghcr.io/kar6677thik/delphi:sha-<40-hex> → attest build provenance
   │                                                     (environment `production`, main only)
   ▼
deploy  (environment `megatron`: waits for the owner's approval; main only)
   join the tailnet (Tailscale OIDC, ephemeral CI tag; ACL: the Kubernetes API only)
   verify the attestation for the digest
   kubectl as ServiceAccount delphi-deployer (namespace `delphi` only):
     Job delphi-migrate-<sha7> (image@digest) ─ wait ─► set image api + worker (image@digest)
     ─► rollout status ─(fail)─► rollout undo
     [seed: yes] Job delphi-seed-<sha7> ─ wait
   │
   ▼
verify: poll https://delphi.karthiksurkanti.in/api/v1/health until .version == the commit SHA
```

## 1. Repository layout for deployment

```
Dockerfile                         # multi-stage: frontend build → python runtime
compose.yaml                       # local development and the CI e2e stack (§10)
.github/workflows/ci.yml           # PR CI, and reused by deploy.yml (workflow_call)
.github/workflows/deploy.yml       # workflow_dispatch only: guard → ci → publish → deploy → verify
deploy/k8s/base/                   # what the bootstrap applies (namespace delphi)
  namespace.yaml  config.yaml  postgres.yaml  api.yaml  worker.yaml  backup.yaml
  networkpolicies.yaml  deployer-rbac.yaml  deployer-guard.yaml  kustomization.yaml
deploy/k8s/jobs/                   # templates the deploy workflow fills in with the digest
  migrate.yaml  seed.yaml
deploy/k8s/overlays/example/       # the overlay the operator copies and fills in locally (§4)
deploy/scripts/wait-job.sh         # waits for a Job to succeed or fail (used by deploy.yml)
deploy/README.md                   # the bootstrap runbook (§6)
```

## 2. Container image

- Stage 1 `node:22-alpine` (pinned digest): `pnpm install --frozen-lockfile`, `pnpm build` →
  `frontend/dist`.
- Stage 2 `python:3.12-slim` (pinned digest): install `libgomp1` (XGBoost), copy `uv`,
  `uv sync --frozen --no-dev` (then remove `uv`), copy `backend/src`, `backend/migrations`, `kb/`
  and `frontend/dist`. The repo layout is kept under `/app` (`/app/backend`, `/app/kb`,
  `/app/frontend/dist`), so the code finds migrations, the KB and the built SPA at the same
  relative paths as in a checkout, and no path settings are needed.
- Runs as user `10001:10001`, `WORKDIR /app`, `ENTRYPOINT ["delphi"]`, default `CMD ["api"]`.
- Build arg and env `DELPHI_VERSION=<git sha>` (returned by `/health`). OCI labels: source,
  revision, created.
- Platform: `linux/amd64` (A-02).
- The image must start with a read-only root filesystem. Writable `/tmp` is an `emptyDir`.
- Deployed **by digest** (`ghcr.io/kar6677thik/delphi@sha256:…`), never by tag. The
  `sha-<40-hex>` tag only names the build.

## 3. Workflows

### `ci.yml` (on: pull_request, workflow_call)

1. `backend`: uv sync → ruff → mypy → import-linter → `delphi kb validate kb/` → pytest (unit,
   property, golden, integration with a `postgres:16` service) → coverage gate.
2. `frontend`: pnpm install → eslint → tsc → prettier check → vitest (coverage) →
   `pnpm audit --prod` → build.
3. `contract`: the generated TS types match `backend/openapi.json` (the backend checks the file
   against the code).
4. `e2e`: `docker compose up --build --wait api worker` (the production image, §10) →
   Playwright (Chromium, run inside the pinned `mcr.microsoft.com/playwright` image of the same
   version, so no apt step) against `http://localhost:8000` → the stack's logs on failure. In M0
   it runs the login smoke test (`frontend/e2e/login.spec.ts`); the story journeys of doc 21
   §4 join it as their milestones land.
5. `secrets` (gitleaks) and `image-scan` (Trivy on a no-push build) arrive with the security
   review (#127).

`nightly.yml` runs the `slow` tests (doc 21 §1) at 20:30 UTC and on `workflow_dispatch`, with
a `postgres:16` service; it never deploys or writes.

`policy.yml` (`commit-policy`) checks every PR's commits and description for AI attribution.
All third-party actions are pinned to a full commit SHA. `permissions: contents: read` by
default.

### `deploy.yml` (on: workflow_dispatch only)

It works like an Azure DevOps pipeline. Run it from Actions → Deploy → Run workflow on `main`.
The run graph shows the stages `0 · Check request`, `1 · Build & test`, `2 · Publish image`,
`3 · Approve & deploy` (waits for the owner) and `4 · Verify`. The run is named
`Deploy · <action> · main by @<actor>`. The environment `megatron` links each deployment to the
public URL, so its history shows what is live, and approvals also work from the GitHub mobile app.

Inputs:
- `action`:
  - `deploy` (default): build `main`, publish, migrate, roll out.
  - `redeploy`: roll out an image that was already built (`digest`, `sha256:` + 64 hex, from an
    earlier run's summary), with its migration.
  - `rollback`: set api and worker to the most recent earlier release in api's ReplicaSet
    history (5 kept), with no build and no migration. This is safe because migrations are
    expand/contract (doc 17 §1). Not `rollout undo`: after a failed deploy, its automatic undo
    has made the broken image "previous", and repeated undos only toggle.
- Job names are `delphi-<migrate|seed>-<7 hex of digest>-<run number × 100 + attempt>`, unique
  across runs, because the deployer cannot delete Jobs (they expire after 24 h).
- `seed` (boolean, default false): after the rollout, also run `delphi seed --if-empty
  --profile demo`. Needed once, on the first release.

```yaml
concurrency: { group: deploy-megatron, cancel-in-progress: false }
jobs:
  guard:    fail unless github.ref == refs/heads/main; validate action + digest
  ci:       uses ./.github/workflows/ci.yml                   (action = deploy only)
  publish:  needs ci; environment: production
            permissions: { contents: read, id-token: write, attestations: write }
            login ghcr with secrets.GHCR_PUSH_TOKEN → build-push tag sha-<sha>
            → actions/attest-build-provenance (subject-digest)  → outputs: digest
  deploy:   needs publish (or guard); environment: megatron (owner approval; main only; url: the public site)
            permissions: { contents: read, id-token: write }
            ::add-mask:: the server address, TLS name and CI tag first (the run log is public)
            tailscale/github-action (OIDC; vars.TS_OIDC_CLIENT_ID, vars.TS_OIDC_AUDIENCE; tag from vars)
            gh attestation verify oci://ghcr.io/kar6677thik/delphi@<digest> --owner Kar6677thik
            kubeconfig from vars.KUBE_SERVER, secrets.KUBE_CA, secrets.KUBE_DEPLOYER_TOKEN
              (tls-server-name from vars.KUBE_TLS_SERVER_NAME)
            migrate Job → wait (timeout 10 min; on failure print its logs and stop)
            kubectl set image deploy/delphi-api deploy/delphi-worker → rollout status (10 min)
              → on failure: rollout undo both, fail the run
            if seed: seed Job → wait (5 min; it only enqueues GENERATE_DATASET)
            rollback: set both to the latest earlier release from api's history (no attestation, no Jobs)
  verify:   needs deploy; poll https://delphi.karthiksurkanti.in/api/v1/health every 15 s
            until .version == the commit SHA (10 min)
```

- No step creates commits, tags or releases in the repo.
- A rejected or expired approval ends the run with nothing changed on the server.
- Jobs are decided from their `Complete`/`Failed` conditions (`deploy/scripts/wait-job.sh`),
  so a failed first attempt with a retry pending is not taken for the end.
- The ephemeral tailnet node disappears when the job ends.

### Secrets and variables (GitHub; never in the repo)

| Name | Kind | Environment | What |
|---|---|---|---|
| `GHCR_PUSH_TOKEN` | secret | `production` | Classic PAT, `write:packages` only, with an expiry |
| `TS_OIDC_CLIENT_ID`, `TS_OIDC_AUDIENCE` | variables | `megatron` | Tailscale OIDC trust credential bound to this repo and environment |
| `TS_CI_TAG` | variable | `megatron` | The ephemeral CI tag the runner joins as |
| `KUBE_SERVER`, `KUBE_TLS_SERVER_NAME` | variables | `megatron` | The API server address on the tailnet, and the name its certificate carries |
| `KUBE_CA`, `KUBE_DEPLOYER_TOKEN` | secrets | `megatron` | Cluster CA, and the `delphi-deployer` ServiceAccount token |

### Image publishing trust boundary

1. **The package is linked to the repo with Read access only.** No repo workflow's
   `GITHUB_TOKEN` can push. Workflows never request `packages: write`.
2. **Only the `production` environment can publish.** It allows only `main`, and its secret
   `GHCR_PUSH_TOKEN` is a classic PAT of the owner with only `write:packages` (classic PATs are
   required for GHCR pushes; set an expiry and a reminder).
3. **Nothing deploys a tag.** The deploy job rolls out the digest that the same run built (or
   that the owner typed in), after verifying its provenance attestation. So an image pushed by
   anything else is never deployed.
4. **`main` changes only through reviewed PRs**, so changing `deploy.yml` itself needs the
   owner's approval.

## 4. Kubernetes (namespace `delphi`)

The bootstrap (§6) applies `deploy/k8s/base` through the operator's local overlay. The overlay
fills in what must not be public: the api Service's fixed ClusterIP (the tunnel's target), the
node address range allowed to reach it, and the optional monitoring scrape rule.
`deploy/k8s/overlays/example` shows its shape with placeholders.

**Namespace:** labelled `pod-security.kubernetes.io/enforce: restricted`. Every pod:
- runs non-root, with a read-only root filesystem and an `emptyDir` `/tmp`;
- `allowPrivilegeEscalation: false`, capabilities `drop: [ALL]`, `seccompProfile: RuntimeDefault`;
- `automountServiceAccountToken: false`;
- digest-pinned images, and requests and limits on every container, including Jobs.

**Budget** (the node is shared and small; ADR-0015):

| Workload | Requests | Limits | Notes |
|---|---|---|---|
| `Deployment delphi-api` | 100m / 384Mi | 1 CPU / 768Mi | 1 replica, RollingUpdate maxSurge 1 / maxUnavailable 0; ports 8000 (app) and 9000 (metrics) |
| `Deployment delphi-worker` | 100m / 768Mi | 1.5 CPU / 1.5Gi | 1 replica, `Recreate`; `terminationGracePeriodSeconds: 60`; liveness on `:9000/health` |
| `StatefulSet delphi-postgres` | 100m / 384Mi | 1 CPU / 1Gi | `postgres:16` by digest; PVC 10Gi `local-path`; liveness `pg_isready` |
| Jobs (migrate, seed, backup) | 50m / 256Mi | 1 CPU / 768Mi | `backoffLimit: 1`; `ttlSecondsAfterFinished: 86400` |

- **`eval` is off on this server.** The `eval` dataset peaks at about 3.8 GiB (doc 22 §1), more
  than the node can spare. `DELPHI_DATASET_PROFILES=test,demo` makes the api and the worker
  refuse it, and evaluation runs elsewhere (a laptop or CI).
- **Single node.** One replica each; Postgres in a StatefulSet; startup probes that tolerate a
  cold start after the node reboots (`/api/v1/health`: period 5 s, failureThreshold 60).

**Configuration and secrets:**
- Non-secret settings: ConfigMap `delphi-config`:
  - `DELPHI_ENV=demo`, `DELPHI_PUBLIC_ORIGIN=https://delphi.karthiksurkanti.in`
  - `DELPHI_CLIENT_IP_HEADER=CF-Connecting-IP`, `DELPHI_DATASET_PROFILES=test,demo`
  - `DELPHI_LOG_LEVEL=INFO`
- Secrets are created by the bootstrap from values generated on the operator's machine, and
  mounted with `envFrom: secretRef`. Manifests never name keys and never inline a value.
  - **Secret `delphi-app`**, for the api: the app's database URL, the bootstrap admin and the
    server secret `DELPHI_SECRET_KEY` (it keys the OTP digest).
  - **Secret `delphi-worker`**, for the worker only: the app and sim database URLs, and the
    LLM key once the model is turned on (only the worker calls it, doc 15 §3).
  - **Secret `delphi-migrate`**, for the migrate Job: the owner database URL.
  - **Secret `delphi-seed`**, for the seed Job: the app's database URL only.
  - **Secret `delphi-postgres`**, for Postgres and the backup: the superuser and role passwords.
- **The api never receives the sim URL** (doc 17 §2).
- Postgres creates the `delphi_app` and `delphi_sim` LOGIN roles on first start, from an init
  script in ConfigMap `delphi-postgres-init`, which reads the passwords from its environment.

**Services:**
- **`delphi-api`:** ClusterIP 8000, with the fixed address set in the overlay. It is the tunnel's
  target. Port 9000 is not in the Service.
- **`delphi-postgres`:** headless, 5432.

**NetworkPolicies:** default-deny ingress and egress for the namespace, then:
- **into `delphi-api:8000`:** from the node only (the host tunnel), with the address range set in
  the overlay;
- **into `delphi-postgres:5432`:** from pods labelled `delphi.io/db-client: "true"`, which are
  the api, the worker, the Jobs and the backup;
- **egress, all pods:** DNS to kube-dns;
- **egress from db clients:** to Postgres;
- **egress, api and worker:** HTTPS (443) to public addresses only, that is everything except
  the RFC 1918 and 100.64/10 ranges. The LLM provider needs this from M7;
- **optional:** into `:9000` from the operator's metrics scraper, set in the overlay.

**RBAC for CI (`deployer-rbac.yaml`):** ServiceAccount `delphi-deployer`, its token Secret, and
a Role bound to it in `delphi`:
- `apps/deployments`: get, list, watch, patch;
- `apps/replicasets`: get, list, watch (`rollout status` and `undo`);
- `batch/jobs`: create, get, list, watch (no delete: names are unique per run attempt, and
  `ttlSecondsAfterFinished` cleans up);
- `pods`: get, list, watch; `pods/log`: get.

Nothing else: no Secrets, ConfigMaps, Services, NetworkPolicies, RBAC, namespaces or cluster
scope.

**Admission guard (`deployer-guard.yaml`).** RBAC alone is not enough: permission to create a
Job, or to patch a Deployment, lets the holder mount any Secret in the namespace, such as the
superuser password or the deployer's own token. So a `ValidatingAdmissionPolicy`, bound only to
`delphi-deployer`, enforces exactly what the workflow does:
- **Jobs:** it may only create Jobs named `delphi-(migrate|seed)-<7 hex>-<n>`, running DELPHI's
  image by digest, with no `env`, only `delphi-config` plus that Job's own Secret, no service
  account token, and `emptyDir` volumes only. It may never change a Job.
- **Deployments:** on `delphi-api` and `delphi-worker` it may change only the container image,
  and only to DELPHI's image by digest.

`rollout undo` passes, because it restores a previous template that differs only in the image.
If the bootstrap ever changes a pod template structurally, rolling back past that change is
denied, and the operator re-applies the bootstrap. The server's operator tested 11 cases on the
same k3s release, including the exfiltration case, which is now denied.

**Jobs (`deploy/k8s/jobs/`), filled in by the deploy workflow with the digest:**
- **`delphi-migrate-<sha7>`** runs `delphi migrate`: `alembic upgrade head`, then **load KB v1**
  from the image's `kb/` if no KB version exists (idempotent, from #15). So `/ready` can pass on
  the very first deploy.
- **`delphi-seed-<sha7>`** runs `delphi seed --if-empty --profile demo`. It is idempotent: the
  job key names the profile and seed, and `--if-empty` does nothing once a dataset exists. If
  that seed job had FAILED, it is queued again with a fresh set of attempts (as
  `POST /jobs/{id}/retry` does), so the next deploy retries it (#78). It enqueues
  `GENERATE_DATASET` (and `TRAIN_SENSING` once sensing exists, M3) and exits; the worker does
  the work.

**First deploy order:**
1. migrate (schema + KB v1);
2. api and worker become Ready (readiness needs no data or models);
3. seed enqueues the jobs;
4. the worker generates and trains (≈ 10–20 min);
5. `/status` flips to ready.

### 4.1 Process settings

Every process reads `DELPHI_*` environment variables (`delphi.platform.settings`) and refuses
to start, exit code 2, naming the variable, if one is missing or invalid.

| Variable | Default | Used by | Source |
|---|---|---|---|
| `DELPHI_DATABASE_URL` | required | api, worker, migrate | Secrets `delphi-app` / `delphi-worker` / `delphi-migrate` (role `delphi_app`) |
| `DELPHI_SIM_DATABASE_URL` | unset | worker only | Secret `delphi-worker` (role `delphi_sim`). **Never mounted into the api pod**, so the api cannot read `sim_truth` even by mistake (doc 17 §2) |
| `DELPHI_SIMULATION_ENABLED` | `false` | api and worker | Whether the deployment runs the simulator's jobs (doc 09 §3: the simulated outreach call). Not a secret: the api reads it to accept or refuse (503) a simulated call without ever holding the sim URL. A worker with it set must also have `DELPHI_SIM_DATABASE_URL`, or it refuses to start |
| `DELPHI_MIGRATE_DATABASE_URL` | `DELPHI_DATABASE_URL` | migrate Job only | Secret `delphi-migrate` (the schema owner) |
| `DELPHI_MIGRATIONS_DIR` | `backend/migrations` | migrate, api, worker | The image keeps the repo layout, so the default works there too |
| `DELPHI_STATIC_DIR` | `frontend/dist` | api | The image keeps the repo layout, so the default works there too. Without an `index.html` there, the api serves no SPA and `/` is a 404 problem |
| `DELPHI_VERSION` | `dev` | all | Image build arg (§2) |
| `DELPHI_ENV` | `dev` | all | ConfigMap (`dev`, `test` or `demo`) |
| `DELPHI_LOG_LEVEL` | `INFO` | all | ConfigMap |
| `DELPHI_HTTP_HOST` / `DELPHI_HTTP_PORT` | `0.0.0.0` / `8000` | api | — |
| `DELPHI_METRICS_PORT` | `9000` | api, worker | — |
| `DELPHI_DB_POOL_SIZE` | `5` | api, worker | 2 to 50, plus as many again in overflow. At least 2 because a `RUN_BACKTEST` holds two connections while it replays (the transaction with lock 57 and its read snapshot, doc 11 §4), and the lease heartbeat needs one more |
| `DELPHI_DB_CONNECT_TIMEOUT_S` | `5` | api, worker | — |
| `DELPHI_DB_PING_IDLE_S` | `5` | api, worker | A pooled connection idle this long is checked before use; `0` checks every checkout. One used more recently isn't: if the database restarted in between, the statement that finds out fails, and the pool then replaces all its connections (#285) |
| `DELPHI_READY_DB_TIMEOUT_MS` | `500` | api | doc 20 §3 |
| `DELPHI_JOB_LEASE_S` / `DELPHI_JOB_RETRY_BACKOFF_S` / `DELPHI_JOB_MAX_ATTEMPTS` | `60` / `30` / `3` | worker | doc 04 §5.4 |
| `DELPHI_WORKER_DEFAULT_CONCURRENCY` / `DELPHI_WORKER_FAST_CONCURRENCY` | `2` / `1` | worker | doc 04 §5.4 |
| `DELPHI_WORKER_POLL_INTERVAL_S` / `DELPHI_WORKER_HEARTBEAT_MAX_AGE_S` | `1.0` / `30` | worker | doc 20 §3 |
| `DELPHI_METRICS_SAMPLE_INTERVAL_S` / `DELPHI_METRICS_SAMPLE_STATEMENT_TIMEOUT_MS` | `15` / `2000` | worker | doc 20 §2 (#526): how often the case and KB gauges are sampled, and each statement's timeout |
| `DELPHI_DEMO_RESET_TIMEOUT_S` | `60` | worker | the demo reset's statement timeout (doc 14 §10, FR-SIM-08) |
| `DELPHI_SESSION_SWEEP_GRACE_S` / `DELPHI_SESSION_SWEEP_MAX_PER_RUN` / `DELPHI_SESSION_SWEEP_STATEMENT_TIMEOUT_MS` | `60` / `200` / `5000` | worker | doc 08 §2 (#513): how long past its timeouts a Guardian session must be before `SESSION_TIMEOUT_SWEEP` takes it as abandoned, the sessions one run ends at most, and each statement's timeout |
| `DELPHI_SIM_ORPHAN_SUBMIT_BATCH` / `DELPHI_SIM_ORPHAN_SUBMIT_MAX` | `50` / `200` | worker | doc 14 §8 (#385): at the worker's start, the `SIM_TICK` background payments left waiting with no Guardian session that it submits, per read and in all (`0` submits none) |
| `DELPHI_OUTBOX_RETENTION_H` / `DELPHI_IDEMPOTENCY_RETENTION_H` | `24` / `24` | worker | doc 17 §6 |
| `DELPHI_ALERT_OUTBOX_LAG_S` / `DELPHI_ALERT_BACKUP_MAX_AGE_H` | `30` / `36` | api | doc 20 §4 (#528): the Overview raises `SSE_OUTBOX_LAG` when the oldest event the api's event hub has not read is older than the first, and `BACKUP_AGE` when the last successful backup is older than the second, or there is none |
| `DELPHI_BACKGROUND_RETENTION_DAYS` / `DELPHI_BACKGROUND_PRUNE_BATCH` / `DELPHI_BACKGROUND_PRUNE_MAX_PER_RUN` / `DELPHI_BACKGROUND_PRUNE_STATEMENT_TIMEOUT_MS` | `90` / `500` / `10000` / `30000` | worker | doc 14 §8, doc 17 §6 (#379): how long a background live session's detail is kept (at least 2 × (`DELPHI_YIELD_RECENT_DAYS` + `DELPHI_YIELD_BASELINE_DAYS`), checked at start-up), sessions pruned per transaction and per hourly `BACKGROUND_PRUNE` run, and each statement's timeout |
| `DELPHI_SCOUT_MAX_ITEMS` / `DELPHI_SCOUT_FAILURE_BACKOFF_MIN` | `500` / `60` | worker | doc 11 §2: the most queue items (and reference sessions) one `RUN_SCOUT` loads, and how long the auto-trigger waits after a failed run |
| `DELPHI_SCOUT_BACKTEST_MAX_ITEMS` | `5000` | worker | doc 11 §4: the most sessions (and as many cases) one `RUN_BACKTEST` replays, the newest of the lookback |
| `DELPHI_SCOUT_BACKTEST_MAX_ATTEMPTS` | `6` | api | doc 11 §4: attempts a `RUN_BACKTEST` job gets; a busy lock (another backtest replaying) is a failed attempt, retried with the job backoff |
| `DELPHI_REVIEW_SWEEP_BATCH` / `DELPHI_REVIEW_SWEEP_MAX_PER_RUN` / `DELPHI_REVIEW_COMPLAINT_LOOKBACK_DAYS` | `25` / `100` / `30` | worker | doc 09 §1: candidates tried per transaction and per run, and the oldest complaint that opens a review |
| `DELPHI_REVIEW_RETRY_BASE_S` / `DELPHI_REVIEW_RETRY_MAX_S` | `60` / `3600` | worker | doc 09 §1 (#290): a candidate whose review fails to open waits the base, doubling with each failure, at most the max |
| `DELPHI_MULE_SWEEP_BATCH` / `DELPHI_MULE_SWEEP_MAX_PER_RUN` | `200` / `2000` | worker | doc 13 §6: accounts rescored per transaction and per `MULE_SWEEP` run |
| `DELPHI_YIELD_RECENT_DAYS` / `DELPHI_YIELD_BASELINE_DAYS` / `DELPHI_YIELD_DRIFT_RATIO` / `DELPHI_YIELD_MIN_RECENT_COUNT` / `DELPHI_YIELD_MIN_BASELINE_COUNT` | `7` / `28` / `0.7` / `30` / `30` | worker | doc 12 §5 |
| `DELPHI_CAMPAIGN_BATCH` / `DELPHI_CAMPAIGN_BATCHES_PER_RUN` / `DELPHI_CAMPAIGN_MAX_COMPONENT` / `DELPHI_CAMPAIGN_SETTLE_LAG_S` | `50` / `20` / `2000` / `120` | worker | doc 05 §5: touched cases per transaction, transactions per run, the most cases one regroup loads (at most 5,000; a bigger component is skipped, not regrouped), and how old a touch must be before it is taken (longer than any transaction that touches a case) |
| `DELPHI_CHASE_TICKETS_PER_RUN` | `200` | worker | doc 10 §5: CFCFRMS tickets `CHASE_RETRACE` settles per run, and operations it closes |
| `DELPHI_CHASE_RETRACE_BATCH` / `DELPHI_CHASE_RETRACE_MAX_PER_RUN` | `10` / `50` | worker | doc 10 §5 step 5: open operations `CHASE_RETRACE` re-traces per transaction and per run |
| `DELPHI_CHASE_START_LOCK_TIMEOUT_MS` | `2000` | api | doc 10 §1 (#408): how long a chase start waits behind another start for the same complaint before it answers 409 with `Retry-After` |
| `DELPHI_GUARDIAN_POOL_WORKERS` | `0` | api | ADR-0016 (#285): worker processes that run the Guardian's start and plan steps; `0` runs them on threads in the api process. NFR-02 needs `2`, with the api at 3 CPUs and about 1 GiB; the home server runs `0` (TD-14) |
| `DELPHI_GUARDIAN_POOL_WARM_TIMEOUT_S` / `DELPHI_GUARDIAN_POOL_WARM_RETRY_S` / `DELPHI_GUARDIAN_POOL_SHUTDOWN_TIMEOUT_S` | `60` / `5` / `10` | api | ADR-0016 (#285): how long one start of a pool worker may take before `/ready` reports it failed, the least time between a failed start and the next, and how long shutdown waits for pool workers before terminating them |
| `DELPHI_SECRET_KEY` | unset | api | Secret `delphi-app` (`openssl rand -hex 32`; 32 characters or more). Keys the Guardian's OTP digest (doc 08 §4). Required in `demo` wherever the Guardian runs; `dev` and `test` fall back to a fixed development key |
| `DELPHI_OPE_BOOTSTRAP_RESAMPLES` / `DELPHI_OPE_MIN_ESS` / `DELPHI_OPE_MIN_SUPPORT_COVERAGE` | `1000` / `30` / `0.5` | worker | doc 12 §3: `RUN_LEARNING`'s off-policy evaluation table (#521) |
| `DELPHI_LEARNING_PROMOTION_MAX_LOSS_INCREASE` | `0.02` | api | doc 12 §2: how much worse (nats) a learning candidate's held-out log loss may be than its parent's before promoting it needs an override reason (#120) |
| `DELPHI_LEARNING_DECAY` / `DELPHI_LEARNING_MAX_ESS` / `DELPHI_LEARNING_HOLDOUT_SHARE` / `DELPHI_LEARNING_MAX_SUBJECTS` | `1.0` / `500` / `0.2` / `50000` | worker | doc 12 §2: `RUN_LEARNING`'s decay, ESS cap, held-out share, and how many sessions and cases it reads (#120) |
| `DELPHI_TRACE_STALL_MINUTES` / `DELPHI_TRACE_HEATMAP_POSITIONS` / `DELPHI_TRACE_STALL_LIST_LIMIT` / `DELPHI_TRACE_ANALYTICS_CACHE_S` / `DELPHI_TRACE_ANALYTICS_WAIT_S` / `DELPHI_TRACE_ANALYTICS_STATEMENT_TIMEOUT_MS` | `10` / `8` / `10` / `60` / `10` / `5000` | api | doc 09 §5, doc 12 §6 (#122): the investigator trace analytics' stall threshold, heatmap columns, listed stalls, cache, how long a request waits for another's refresh before 429, and the cut-off for each of a refresh's statements |
| `DELPHI_PUBLIC_ORIGIN` | unset | api | ConfigMap: `https://delphi.karthiksurkanti.in`. The Origin that mutating requests must carry (CSRF, doc 19 §4). Unset in development: the request's own origin |
| `DELPHI_CLIENT_IP_HEADER` | unset | api | ConfigMap: `CF-Connecting-IP`. The header with the real client IP behind the tunnel, used for the login lockout and audit. Safe because only the node (the host tunnel) can reach the api pod (§4 NetworkPolicies) |
| `DELPHI_SESSION_IDLE_H` / `DELPHI_SESSION_ABSOLUTE_DAYS` | `12` / `7` | api | doc 19 §2 |
| `DELPHI_LOGIN_MAX_FAILURES` / `DELPHI_LOGIN_WINDOW_MIN` | `5` / `15` | api | doc 16 §1 |
| `DELPHI_EVAL_WORKERS` | `4` | evaluation run | doc 22 §1: worker processes for one evaluation run. Evaluation does not run in the cluster's worker pod (1536Mi): it runs off-cluster or as its own Job sized for it |
| `DELPHI_DATASET_PROFILES` | `test,demo,eval` | api, worker | ConfigMap: `test,demo` on the home server (the `eval` dataset needs about 3.8 GiB; §4). `POST /admin/datasets`, `delphi seed` and `GENERATE_DATASET` refuse other profiles |
| `DELPHI_RATE_LIMIT_PER_S` / `DELPHI_RATE_LIMIT_BURST` | `20` / `40` | api | doc 16 §1 |
| `DELPHI_LLM_PROVIDER` | `template` | worker | `anthropic` or `template` (the kill switch, doc 15 §3). With `template` no model is called |
| `DELPHI_LLM_MODEL` / `DELPHI_LLM_DAILY_TOKEN_BUDGET` | `claude-opus-5-5` / `2000000` | worker | doc 15 §3. Above the budget, calls fall back to the template until 00:00 UTC |
| `DELPHI_LLM_SERVER_FALLBACK` | `true` | worker | doc 15 §3 (#568). `false` sends the request without Anthropic's server-side fallback, for a model or endpoint that does not take it |
| `ANTHROPIC_BASE_URL` | unset (Anthropic's own endpoint) | worker | Read by the Anthropic SDK. `https://api.aicredits.in` for the AICredits gateway, with `DELPHI_LLM_MODEL=anthropic/claude-haiku-5.5` and `DELPHI_LLM_SERVER_FALLBACK=false` (ADR-0021, #572) |
| `ANTHROPIC_API_KEY` | unset | worker only | The AICredits key (ADR-0021). Secret `delphi-worker` (#3, #571). Never logged |
| `DELPHI_BOOTSTRAP_ADMIN_USERNAME` / `DELPHI_BOOTSTRAP_ADMIN_PASSWORD` | unset | api | Secret `delphi-app`. Required only while `users` is empty: the api then creates this ADMIN, or exits with code 2 if they are unset (doc 19 §2) |

New settings join this table together with the code that reads them. `DELPHI_TIME_MODE`
(doc 07) is not a setting: time runs REAL everywhere (TD-15).

## 5. Public exposure

- `https://delphi.karthiksurkanti.in` is a proxied Cloudflare DNS name for the server's
  **shared, host-level Cloudflare Tunnel** (ADR-0010 as amended by ADR-0015). TLS ends at
  Cloudflare. The tunnel forwards plain HTTP on the node to the api Service's fixed ClusterIP,
  port 8000.
- Only the api's app port is routed. Metrics (`:9000`), Postgres and the worker are never
  routed.
- The server's operator adds the ingress rule and the DNS route (§6). There is no tunnel token
  in the namespace and no `cloudflared` in the cluster.
- Every page and API except `/api/v1/health` and `/api/v1/ready` needs a sign-in (doc 19).
  Optional, in the Cloudflare dashboard: a rate-limiting rule on `/api/v1/auth/login` (10
  requests per minute per IP).

## 6. Bootstrap runbook (once, and whenever `deploy/k8s/base` changes)

The server's operator (the owner, or the operations thread acting for the owner) runs this with
admin rights. Exact commands, addresses and names stay in the operator's private notes, not in
this repo.

**GitHub (owner):**
1. Create environment `megatron` with required reviewer = owner and deployment branches = `main`.
   Leave **Prevent self-review** off: when the owner is the only reviewer and also starts the
   run, that setting hides Approve and Reject, and the run can only be cancelled.
2. Fill in the §3 variables and secrets. The ServiceAccount token comes from step 8 below.
3. Package settings: link the package to the repo with **Read** access, and make it public (A-05).

**Tailscale (owner, admin console):**

4. Create the CI tag, owned by the owner, and an ACL grant that lets it reach only the cluster's
   Kubernetes API.
5. Create the OIDC trust credential for this repo and environment `megatron`, limited to that tag.
   Match on the immutable subject that GitHub shows under the repository's OIDC settings (it
   uses IDs, not names); a subject written with the repo's name does not match.

**The first image (owner):** the Deployments need an image to start from, and the deploy
workflow can only change images, not create Deployments. So the very first time, run Actions →
Deploy on `main` and **reject** the `megatron` approval (or cancel the run once `publish` is done). `publish` has pushed the image by then,
and the run summary shows its digest.

**Cluster (operator):**

6. Generate the secret values locally (e.g. `openssl rand -hex 32`) and create the five
   Secrets (§4).
7. Copy `deploy/k8s/overlays/example` to `deploy/k8s/overlays/local/` (git-ignored) and fill in:
   - the first image's digest;
   - a free fixed ClusterIP for `delphi-api`;
   - the node address range;
   - optionally, the scrape rule.
8. `kubectl apply -k <private overlay>`, then read the `delphi-deployer` token and the cluster
   CA into the GitHub secrets.
9. Add the tunnel ingress rule `delphi.karthiksurkanti.in → http://<api ClusterIP>:8000`,
   validate it, restart the tunnel service, and route the DNS name.
10. Add `delphi` to the operations console's namespace allowlist, after it checks for inline
    secrets.

**First release (owner):**

11. Actions → Deploy → Run workflow on `main` with **seed = yes** and **digest** = the first
    image's digest, and approve the `megatron` gate. This runs the first migration and enqueues
    the demo dataset.
12. Sign in with the bootstrap admin, rotate the password, and create the other users (an FDE
    engineer, an investigator, a guest viewer).

## 7. Credential rotation

| Credential | Rotate | How |
|---|---|---|
| `delphi-deployer` token | every 90 days, and at once if leaked | Delete its token Secret, re-apply the bootstrap, and update `KUBE_DEPLOYER_TOKEN` |
| `GHCR_PUSH_TOKEN` | on PAT expiry | New classic PAT, `write:packages` only |
| Tailscale OIDC credential | if the repo or environment changes | Admin console |
| Database and app secrets | if leaked | Recreate the Secret, then restart the pods with `kubectl rollout restart` as the operator |

## 8. Backups and restore

- `CronJob delphi-pg-backup` runs `0 16 * * *` with `timeZone: Etc/UTC` (= 21:30 IST). Without
  an explicit zone, k3s reads the schedule in the node's zone (#183). It writes `pg_dump -Fc` to
  PVC `delphi-backups` (5Gi, `local-path`) and keeps the 7 most recent. Each run records itself
  in `delphi.ops_backup_runs` (doc 17 §3, migration 0037, #528) with `psql`, as the database
  owner: after the dump, a `SUCCEEDED` row with the file name and size; when any step fails, a
  `FAILED` row (if the database answers). The Overview's backup-age alert reads it (doc 20 §4).
- Before `pg_dump`, the backup waits up to 60 s for `delphi-postgres` (`pg_isready`), then
  fails with "postgres unreachable after 60s". k3s enforces NetworkPolicy with kube-router,
  which sets up a new pod's rules a few seconds after it starts, so a short-lived Job that
  connects at once can be refused (#181). The CronJob carries `orbit.backup/scope: local`,
  which tells Orbit this is a copy on the same host.
- **The backups live on the same disk as the database**, so they protect against mistakes, not
  against losing the disk. An off-host copy is the owner's decision (not in scope).
- **Restore drill** (M9, then monthly), to prove backups work (EFG §34):
  1. As the operator, apply `deploy/k8s/ops/restore-test-job.yaml` with `__IMAGE__` set to the
     api's current image (the file's header has the commands). The Job restores the latest dump
     into a temporary database `delphi_restore_test`, and prints how long the restore took.
  2. A second container runs `delphi verify-restore`. It checks that the migrations are at
     head, that exactly one ACTIVE KB exists, that the audit chain verifies and that there are
     users, and it prints every table's row count as one JSON line. Then a third container drops
     the database. A failed check stops the Job, which leaves the database for inspection; the
     next run drops it first.
  3. Record the result in `docs/reports/restore-drill-<date>.md`.
- **Disaster recovery:** re-run the bootstrap (§6) on a new node, then restore the latest dump
  instead of seeding. `delphi seed --if-empty` skips a non-empty database.

## 9. Runbooks (short form)

| Symptom | Steps |
|---|---|
| Deploy run fails at migrate | The run prints the Job's logs. Nothing was rolled out. Fix forward with a new PR, or redeploy the previous digest |
| Rollout timed out | The run already undid it. Check pod events (image pull, probes, OOM) as the operator |
| Bad release that passed | Actions → Deploy with **action = rollback** (back to the previous release), or **redeploy** a known-good digest from an earlier run's summary. Migrations are expand/contract, so rolling the code back is safe. Rolling back past ADR-0020 also needs a retrain (`POST /admin/sensing/train`): the older code can't read XGBoost models |
| verify timed out, pods healthy | The tunnel or DNS: ask the operator to check the host tunnel service and its rule for the name |
| Server rebooted | Pods restart on their own. Startup probes allow a cold start; the worker reclaims expired job leases |
| Payments answer 503 `NOT_INITIALISED` after a release, or the worker logs `sensing.retrain_left_obsolete_models` | The release changed the model format (ADR-0020) and its automatic retrain did not replace the models. Admin → Jobs: read the last `TRAIN_SENSING` (its error, or `not_trained` in its result), fix the cause, then `POST /admin/sensing/train`. If it is still queued or running, wait for it |
| Jobs stuck | Admin → Jobs; jobs whose `locked_until` has passed are reclaimed automatically; retry failed ones |
| LLM failing | Overview shows the fallback rate; check `llm_calls`; set `DELPHI_LLM_PROVIDER=template` in `delphi-config` (operator) and restart the worker |
| Disk filling | Prune old backups; run `RETENTION_SWEEP`; check the node's free disk with the operator |

## 10. Local development

`compose.yaml` services: `postgres` (it creates the `delphi_app` and `delphi_sim` login roles
on a fresh volume), `migrate` (runs once, then exits), `api` (:8000), `worker` and `frontend`
(the Vite dev server, hot reload, proxying `/api` to `api`). `migrate`, `api` and `worker` run
the production image (read-only root filesystem, non-root), so local runs and the CI e2e job
test what deploys; `docker compose watch` rebuilds them when `backend/` or `kb/` changes, in
place of a reloading dev server. `just dev` starts the stack; `just seed-test` loads the `test`
profile with the personas. Passwords in the file are local defaults, never reused. The
developer's LLM provider defaults to `template`.
