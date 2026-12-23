# 19 — Security and privacy

The demo is **public on the internet** (ADR-0010), so it is designed as an internet-facing app,
even though all data is synthetic.

## 1. Threat model (STRIDE summary)

Assets: availability of the demo, the LLM API key (AICredits) and budget, admin and FDE accounts,
the integrity of KB versions and the audit log, and the home server itself.

| Threat | Example | Mitigation |
|---|---|---|
| Spoofing | Credential stuffing on `/auth/login` | Argon2id hashes; per-(username, IP) lockout; generic errors; no user enumeration; Cloudflare in front |
| Tampering | Editing KB or audit rows | RBAC; optimistic locking; four-eyes promotion; hash-chained audit; the app role cannot UPDATE/DELETE `audit_log` |
| Repudiation | "I didn't approve that lien" | Audit entries carry the user id; DD pack shows approvers |
| Information disclosure | Leaking `ANTHROPIC_API_KEY`, stack traces | Secrets only in k8s Secrets; problem+json without internals; no secrets in logs (redaction filter); `/metrics` not exposed via the tunnel |
| Denial of service | Hammering Guardian or LLM endpoints | Rate limits per session and per client address, and a per-address sign-in limit (doc 16); LLM daily token budget; bounded job concurrency (worker: 2 default-lane jobs + 1 fast-lane job); Cloudflare rate limiting rule on `/api/v1/auth/login` |
| Elevation of privilege | VIEWER calling write endpoints; container escape | Permission check in every router dependency (deny by default) with tests per endpoint; containers non-root, read-only root FS, no privilege escalation, all capabilities dropped |
| Prompt injection | Malicious text in evidence reaching the LLM | Evidence is data inside delimiters; the LLM has no tools; its output is validated; the LLM cannot affect decisions (ADR-0004) |
| Malicious image or deploy | A collaborator starts a deploy, or pushes an image, that runs on the home server | Deploys need the owner's approval (environment `megatron`, main only); the deploy rolls out only the digest its own run built, after verifying its provenance attestation; the package is linked to the repo with Read only and publishing uses the `main`-restricted `production` secret (doc 23 §3, ADR-0015) |
| Supply chain | Malicious dependency or action | Lockfiles (uv, pnpm); dependency review; `pip-audit`, `pnpm audit`, Trivy image scan; actions pinned by commit SHA; Dependabot for updates |
| Home network exposure / stolen CI credential | Inbound ports on the router; a leaked deploy token | The shared Cloudflare Tunnel is outbound-only; no port forwarding. CI reaches the cluster only as an ephemeral tailnet node limited by ACL to the Kubernetes API, with a token that can only set images and run Jobs in `delphi`; rotated every 90 days (doc 23 §7) |

## 2. Authentication

- Username + password. Argon2id (`argon2-cffi` defaults: time_cost 3, memory 64 MiB,
  parallelism 4). Minimum password length 12. Usernames are stored trimmed and lower-case, and
  matched case-insensitively.
- Lockout: 5 failed sign-ins per (username, client IP) in 15 min give `429 RATE_LIMITED` with
  `Retry-After`, even for the right password. The counter lives in the api process (one
  replica), so a restart clears it; Cloudflare's rate-limit rule is the second layer. Every
  sign-in, failed sign-in and sign-out is audited.
- A session also ends when its user is disabled. Signing in issues a new token and deletes the
  session the browser presented (fixation). An unknown username still costs one Argon2 verification (against
  a dummy hash), so response time does not reveal which usernames exist.
- Session: a random 256-bit token in cookie `delphi_session`
  (`HttpOnly; Secure; SameSite=Strict; Path=/`). Only the SHA-256 of the token is stored
  server-side. Idle timeout 12 h, absolute 7 days. The session id rotates on login.
- Bootstrap: on start, if `users` is empty, create an ADMIN from `DELPHI_BOOTSTRAP_ADMIN_USERNAME`
  and `DELPHI_BOOTSTRAP_ADMIN_PASSWORD`, then log a warning to rotate it. If the table is empty
  and these are unset → fail fast at startup.
- The judges' guest account (VIEWER) is created by the admin. Its password is shared out-of-band.

## 3. Roles and permissions

| Permission | VIEWER | INVESTIGATOR | FDE_ENGINEER | ADMIN |
|---|---|---|---|---|
| `view` (all GETs, SSE, DD packs) | ✔ | ✔ | ✔ | ✔ |
| `demo:drive` (phone, story runner) | — | ✔ | ✔ | ✔ |
| `case:write` (evidence, outreach, disposition, alerts) | — | ✔ | ✔ | ✔ |
| `chase:write` (start chase, approve/release liens) | — | ✔ | ✔ | ✔ |
| `fde` (Scout, drafts, KB promote/rollback, learning, question bank) | — | — | ✔ | ✔ |
| `admin` (users, datasets, training, evaluation runs, demo reset, audit verify) | — | — | — | ✔ |

Four-eyes: a typology promotion needs an approver who has never edited any revision of the
draft. This applies even to ADMIN.

## 4. Web security

- CSRF: SameSite=Strict + a required custom header + an Origin check (doc 16 §1).
- Security headers on every response: `Content-Security-Policy: default-src 'self';
  img-src 'self' data:; style-src 'self' 'unsafe-inline'; connect-src 'self';
  frame-ancestors 'none'`; `Strict-Transport-Security: max-age=31536000`;
  `X-Content-Type-Options: nosniff`; `Referrer-Policy: same-origin`.
- CORS: none (same origin).
- Output encoding: React escapes by default. `dangerouslySetInnerHTML` is banned (ESLint rule).
  DD pack HTML is rendered server-side with every value escaped (`html.escape`).
- Input validation: Pydantic models with explicit bounds (amount ≤ ₹10 crore, string lengths,
  enum values). Mass-assignment is prevented by separate request DTOs.

## 5. Secrets

| Secret | Where | Rotation |
|---|---|---|
| DB passwords and URLs (`delphi_app`, `delphi_sim`, postgres superuser) | k8s Secrets `delphi-postgres`, `delphi-app`, `delphi-worker`, `delphi-migrate` (doc 23 §4); created by the bootstrap, never in git | Manual (doc 23 §7) |
| `ANTHROPIC_API_KEY` (the AICredits key, ADR-0021) | k8s Secret `delphi-worker` (only the worker calls the model) | Manual; rotate it if it ever appears in a log. A rupee budget on the key caps the loss if it leaks |
| `DELPHI_SECRET_KEY` (keys the OTP digest, doc 08 §4), bootstrap admin | k8s Secret `delphi-app` | Manual. Rotating `DELPHI_SECRET_KEY` only fails OTPs in flight at that moment |
| `delphi-deployer` token, cluster CA, Tailscale OIDC credential | GitHub environment `megatron` secrets and variables (doc 23 §3) | Token every 90 days, at once if leaked (doc 23 §7) |
| `GHCR_PUSH_TOKEN` (classic PAT, `write:packages` only) | GitHub environment `production` secret, usable only from `main` (doc 23 §3) | On PAT expiry; immediately if leaked. No cluster pull credentials are needed (public package, A-05) |

Secrets are never committed. `gitleaks` runs in CI. `.env` files are git-ignored. doc 23 §4.1
lists every setting by name.

## 6. Privacy posture

All data is synthetic, but the design follows DPDP-style practice so it carries over to a real
deployment: data minimisation (the planner only fetches what it needs), consent gating
(`CALL_STATUS`), pseudonymised LLM payloads, retention limits (doc 17 §6), and metadata only for
calls (no call content).
