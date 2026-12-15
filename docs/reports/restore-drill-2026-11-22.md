# Restore drill and runbook dry run, 2026-11-22

The M9 drill from docs/23 §8 and §9 (#128), run on the production server. This report records
what was done and measured, and what is still open. Infrastructure details (hosts, addresses,
tunnel names) are deliberately left out: the repo is public.

## Scope

The safe drill. The host's tunnel is shared with other sites, so the tunnel-outage step is
walked through on paper, not performed. The live database is never written to.

## Results

| Step | Target | Result |
|---|---|---|
| Restore the latest nightly dump into a scratch database (`delphi_restore_test`) | ≤ 30 min (FR-DEP-05) | **Met.** The restore took **15 s**, 24 s end to end. The live database was untouched, and the scratch database was dropped afterwards |
| Check the restored database (`delphi verify-restore`: migrations at head, one ACTIVE KB, the audit chain verifies, users exist, row counts) | All checks pass | **Not run yet.** #219 added `verify-restore` and `deploy/k8s/ops/restore-test-job.yaml` that day, but the deployed image didn't include them yet |
| Kill the api pod (the runbook asks for mid-session; the drill deleted it while the site was serving) | The site recovers with no manual step | **Met.** The Deployment replaced the deleted pod, and the public `/ready` returned 200 again **12 s** later |
| Break the tunnel | The runbook row "verify timed out, pods healthy" leads to the fix | **Walked through, not performed** (the tunnel is shared). The row's steps hold: the pods stay healthy, and the operator checks the host's tunnel service |
| Exhaust the LLM budget | Calls fall back to the template, and the Overview shows the fallback rate | **Shown by tests only.** The site runs `DELPHI_LLM_PROVIDER=template` until there is an API key (#3), so there is no live budget to exhaust. The unit tests show an exceeded budget falling back to the template (docs/15) |

## Still open

1. A full run of `restore-test-job.yaml` with the api's current image, so that `verify-restore`
   checks the restored database. Record it as `restore-drill-<date>.md` (docs/23 §8 step 3).
2. The LLM-budget step on the live site, once the key exists (#3).

The drill repeats monthly (docs/23 §8).
