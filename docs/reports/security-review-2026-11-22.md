# Security review, 2026-11-22 (#127, docs/19)

Every docs/19 control was checked against the code and config on `main` at the time of review,
not against the docs. Paths are relative to `backend/src/delphi/` unless they say otherwise.

**Status:**
- **OK:** enforced in code or config.
- **Fixed:** fixed in this review's PR.
- **Open:** still to do (see the end of this report).
- **Later:** the feature isn't built yet.

## Authentication (docs/19 §2)

| Control | Status | Where |
|---|---|---|
| Argon2id with the argon2-cffi defaults (t=3, 64 MiB, p=4); minimum length 12 | OK | `platform/accounts.py` (`PasswordHasher()`, length check), admin DTOs |
| Usernames trimmed and lower-cased; matched case-insensitively | OK | `platform/accounts.py`, `api/routers/auth.py` |
| Lockout: 5 failures per (username, IP) in 15 min → 429 + `Retry-After`, even for the right password | OK | `platform/auth_sessions.py` throttle, checked before authenticating |
| Dummy-hash check for unknown usernames; sign-in, failure and sign-out audited | OK | `platform/accounts.py`, `api/routers/auth.py` |
| Session cookie `HttpOnly; Secure; SameSite=Strict; Path=/`; only SHA-256 stored; idle 12 h and absolute 7 d; new token on sign-in; disabled user's sessions end | OK | `api/routers/auth.py`, `platform/auth_sessions.py` |
| Bootstrap admin, fail fast when `users` is empty | OK | `platform/accounts.py`, `cli.py` |

## Permissions (docs/19 §3)

| Control | Status | Where |
|---|---|---|
| Every route declares its permission (deny by default) | OK | `api/security.py` `require()`; `tests/integration/test_rbac.py` fails on any route it doesn't list, and tests every role against every route |
| Public routes: health, ready, login | Fixed (docs) | `GET /api/v1/openapi.json` is also public. The same file is in this public repo, so docs/16 now says so |
| Four-eyes promotion | OK | Rechecked 2026-12-08, after #347: see "Recheck: four-eyes promotion" below |

## Web security (docs/19 §4)

| Control | Status | Where |
|---|---|---|
| CSRF: SameSite + `X-Delphi-Csrf` + Origin, before routing, login included | OK | `api/web_security.py` |
| Security headers on every response, with the exact CSP | OK | `api/web_security.py`; wraps the rate-limit and CSRF responses too |
| No CORS | OK | No CORS middleware |
| `dangerouslySetInnerHTML` banned | OK | `frontend/eslint.config.js`; it is never used |
| DD pack HTML escaped | Fixed (docs) | `guardian/ddpack.py` escapes every value with `html.escape`. docs/19 named Jinja2, so it now says what the code does |
| Bounded request strings | Fixed | The disposition `decision`/`typology` and the evidence request `source_key`/`outcome` were unbounded. They are now 1–64 characters (`api/routers/cases.py`) |
| Amount ≤ ₹10 crore | Fixed | Payment create refuses more (`MAX_AMOUNT_PAISE`, #246). The recheck found the limit set to 10⁹ paise (₹1 crore); it is now 10¹⁰ |
| Separate request DTOs; idempotency per docs/16 | OK | `api/routers/*`, `platform/idempotency.py` |

## Information disclosure

| Control | Status | Where |
|---|---|---|
| problem+json hides internals | OK | `api/request_context.py` → generic message + request id |
| Secrets kept out of logs | Fixed | Masking went by key name only. Strings (messages, values, formatted tracebacks) are now scrubbed of URL passwords and Anthropic keys too (`platform/logging.py`) |
| `/metrics` not reachable through the tunnel | OK | Own port (9000); the Service exposes only 8000 |

## Tampering

| Control | Status | Where |
|---|---|---|
| Hash-chained audit log; the app role cannot UPDATE/DELETE/TRUNCATE it | OK | `platform/audit.py`; migration 0001, tested in `test_migrations.py` |
| Optimistic locking | Fixed (docs) | `If-Match` is required on edits (user PATCH, disposition, draft PATCH). Actions need no `If-Match`: evidence requests are keyed by `Idempotency-Key`, and the police alert's send or discard is guarded by its state (409 once acted on). docs/16 §1 now says so (owner decision, #127) |

## Denial of service

| Control | Status | Where |
|---|---|---|
| Global rate limit | Fixed | **Bypass:** any session cookie value got a fresh bucket, so rotating made-up cookies was never limited, including on sign-in. Each sign-in attempt costs a 64 MiB Argon2 hash. Every request now also takes a token from its client address's bucket (100/s, burst 200), and `POST /auth/login` from a per-address sign-in bucket (1/s, burst 10) (`api/rate_limit.py`, docs/16 §1) |
| LLM daily token budget | OK (minor) | `llm/service.py`. Check-then-call isn't atomic, so concurrent calls can overshoot slightly. That's acceptable at the demo's concurrency |
| Bounded worker concurrency | Fixed (docs) | 2 default-lane jobs + 1 fast-lane job; docs/19 said 2 |

## Containers and deployment

| Control | Status | Where |
|---|---|---|
| Non-root image, base images pinned by digest | OK | `Dockerfile` (`USER 10001`) |
| Pod security on every workload | OK | The namespace enforces `restricted`. The api, worker, postgres, backup CronJob, migrate and seed all set runAsNonRoot, readOnlyRootFilesystem, no privilege escalation, drop ALL and RuntimeDefault seccomp (`deploy/k8s/`) |
| No `packages: write`; the deploy needs owner approval | OK | `.github/workflows/deploy.yml` |

## Supply chain and secrets

| Control | Status | Where |
|---|---|---|
| Lockfiles used frozen in CI and the image | OK | `ci.yml`, `nightly.yml`, `Dockerfile` |
| Actions pinned by commit SHA | OK | Every external `uses:` is pinned |
| `pnpm audit` | OK | `ci.yml` (frontend job) |
| gitleaks, pip-audit, bandit, Trivy image scan, dependency review | Fixed | `ci.yml` jobs `security`, `image-scan` and `dependency-review` (#127 part 2). First runs: gitleaks found no leaks in 227 commits; pip-audit found nothing; bandit found only `assert`s (skipped, see `pyproject.toml`) and one false positive (`cli.py`, catalog names); Trivy found one fixable HIGH, zlib CVE-2026-85091, now fixed by upgrading the Debian packages in the image |
| Dependabot | Fixed | `.github/dependabot.yml`: uv, npm, GitHub Actions and Docker, weekly and grouped |
| No secrets committed; `.env` ignored | OK | Scans for API keys, tokens, private keys and high-entropy strings found only labelled placeholders |
| `.env.example` | Fixed (docs) | None exists. docs/19 now points to docs/23 §4.1, which lists every setting |

## LLM (docs/19 §1, prompt injection)

| Control | Status | Where |
|---|---|---|
| Evidence is data inside delimiters | Fixed | A value holding `</evidence>` could close the tag early. `<` is now written as the JSON escape `<` (`llm/anthropic_llm.py`) |
| No tools; output schema-validated with number and citation checks; payload minimised | OK | `llm/anthropic_llm.py`, `llm/validators.py`, `llm/minimise.py` |

## Open items

1. **CI scanners and Dependabot:** done in #127 part 2 (owner-approved). The image scan also
   found uv's download cache left in the image (about 450 MB); the image now builds without it.
   Waivers live in `security/waivers.yaml`; a Trivy waiver also goes in `.trivyignore`.
2. **`If-Match`:** decided. docs/16 §1 now separates edits (`If-Match`) from actions (an `Idempotency-Key`, or a state guard).
3. **Recheck when built:** four-eyes promotion (#119) is rechecked below (OK). The other two are
   built and checked:
   - payment create refuses an amount over ₹10 crore (`MAX_AMOUNT_PAISE`, #246). The 2026-12-08
     recheck found it set to 10⁹ paise (₹1 crore) and fixed it to 10¹⁰;
   - the live Guardian keys its OTP digests with `Settings.otp_key` from `DELPHI_SECRET_KEY` (#271).

## Recheck: four-eyes promotion (2026-12-08)

docs/19 §3: a typology promotion needs an approver who has never edited any revision of the
draft, even an ADMIN. Checked on `main` after #347 (#119 part A):

| Check | Status | Where |
|---|---|---|
| Every edit of a draft adds its editor to `editors`; a Scout run's draft starts with none | OK | `scout/drafts.py` (`edit_draft`), `scout/run.py` |
| The approver may not be in `editors`, whatever their role | OK | `kb/lifecycle.py` `promote(not_by=…)` → 409 `FOUR_EYES_REQUIRED`; no role exemption |
| Both promote routes apply the draft's rule | OK | `POST /typology-drafts/{id}/promote` and `POST /kb/versions/{id}/promote`. The second looks up the draft under `lifecycle_lock`, so a draft entering shadow meanwhile can't fall back to the creator-only rule |
| A draft can't change once in shadow | OK | `EDITABLE` excludes `IN_SHADOW`; `promote_draft` locks the draft row |
| A SHADOW version not from a draft or a learning run: anyone but its creator | OK | `api/routers/kb.py` (`not_by=[created_by]`) |
| The shadow minimum and stale-parent rules hold at promotion | OK | `kb/lifecycle.py` (`SHADOW_INSUFFICIENT`, `KB_STALE_PARENT`) |
| Tests | OK | `tests/integration/test_kb_lifecycle.py`: the editor is refused even with every permission, the KB route applies the draft's rule, and a draft shadowed during the lookup still gets it |

With this, every docs/19 control is either OK or Fixed. The image scan and the secret scan run on
every pull-request update and in the deploy workflow (`ci.yml`, #235).
