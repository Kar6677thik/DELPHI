"""Every `pg_advisory_xact_lock` key DELPHI uses, in one place (docs/17 §4, #78).

A transaction-scoped advisory lock serialises one kind of write across processes. Two features
sharing a key would only wait on each other needlessly, but keys must stay unique: a test checks
it. Feature modules import their key from here (``delphi.platform`` holds no business logic, only
the numbers). The idempotency lock is not listed: it hashes the (user, key) pair instead.
"""

from __future__ import annotations

AUDIT_LOCK_KEY = 42  # the audit hash chain (docs/17 §4)
OUTBOX_LOCK_KEY = 43  # outbox publishing, so events commit in id order (docs/04 §5.5)
BOOTSTRAP_LOCK_KEY = 44  # creating the first ADMIN (docs/19 §2)
DATASET_REQUEST_LOCK_KEY = 45  # queuing GENERATE_DATASET (POST /admin/datasets, delphi seed)
DATASET_WRITE_LOCK_KEY = 46  # writing a generated dataset into the bank
KB_SEED_LOCK_KEY = 47  # delphi migrate inserting KB v1 (docs/07 §1)
MODEL_ARTIFACT_LOCK_KEY = 48  # storing a sensing artifact and switching the ACTIVE one
LABEL_DELIVERY_LOCK_KEY = 49  # delivering due labels from the simulator's schedule (docs/14 §7)
ACCOUNT_REVIEW_SWEEP_LOCK_KEY = 50  # opening ACCOUNT_REVIEW cases from triggers (docs/09 §1)
DEMO_RESET_LOCK_KEY = 51  # one demo reset at a time (docs/14 §10)
# 52 is the lien-account class (#250).
CAMPAIGN_RECOMPUTE_LOCK_KEY = 53  # regrouping cases into campaigns (docs/05 §5)
MULE_SWEEP_LOCK_KEY = 54  # rescoring accounts into account_scores (docs/13 §6)
# Two-key locks (class, hashtext(id)): one per bank account while its liens are set, so two
# approvals or acknowledgements cannot both use the same headroom (FR-CHS-05). The class is a
# separate namespace from the one-key locks above (their high half is 0).
LIEN_ACCOUNT_LOCK_CLASS = 52
# One per complaint while a chase is started from it, so two starts can't both find it without
# an open chase (#408).
COMPLAINT_CHASE_LOCK_CLASS = 65
# One per payment while a chase is started over it, so two starts can't both find it in no open
# chase (#559). Taken after the complaint's, in payment id order.
PAYMENT_CHASE_LOCK_CLASS = 69
SCOUT_RUN_LOCK_KEY = 55  # one RUN_SCOUT at a time (docs/11 §2)
CHASE_RETRACE_LOCK_KEY = 56  # one CHASE_RETRACE re-trace batch at a time (docs/10 §5 step 5)
BACKTEST_LOCK_KEY = 57  # one RUN_BACKTEST replay at a time (docs/11 §4)
EVALUATION_REQUEST_LOCK_KEY = 58  # queuing RUN_EVALUATION: one evaluation at a time (docs/22)
KB_LIFECYCLE_LOCK_KEY = 59  # entering shadow, promotion, rollback: one at a time (docs/07 §1)
LEARNING_REQUEST_LOCK_KEY = 60  # queuing RUN_LEARNING: one learning run at a time (docs/12 §2)
LEARNING_RUN_LOCK_KEY = 61  # running RUN_LEARNING: one run reads and records at a time
SIM_TICK_LOCK_KEY = 62  # SIM_TICK's transfers: one tick at a time, so they run in due order
STORY_S3_LOCK_KEY = 63  # DEMO_STORY S3: one run at a time, so it runs once per seed (docs/14 §10)
PROBE_YIELD_LOCK_KEY = 64  # PROBE_YIELD_DAILY: one refresh of probe_yield_daily at a time
# 65 is the complaint-chase class (#408).
# Chase API writes take it shared, the demo reset exclusively before its table locks, so the
# two can't deadlock (#393): a reset waits for writes in flight, and a write for the reset.
CHASE_WRITE_LOCK_KEY = 66
BACKGROUND_PRUNE_LOCK_KEY = 67  # BACKGROUND_PRUNE: one prune of old background sessions at a time
STORY_S4_LOCK_KEY = 68  # DEMO_STORY S4: one step at a time; the victims once per seed (docs/14 §10)
# 69 is the payment-chase class (#559).

ALL_LOCK_KEYS: dict[str, int] = {
    "audit": AUDIT_LOCK_KEY,
    "outbox": OUTBOX_LOCK_KEY,
    "bootstrap": BOOTSTRAP_LOCK_KEY,
    "dataset_request": DATASET_REQUEST_LOCK_KEY,
    "dataset_write": DATASET_WRITE_LOCK_KEY,
    "kb_seed": KB_SEED_LOCK_KEY,
    "model_artifact": MODEL_ARTIFACT_LOCK_KEY,
    "label_delivery": LABEL_DELIVERY_LOCK_KEY,
    "campaign_recompute": CAMPAIGN_RECOMPUTE_LOCK_KEY,
    "account_review_sweep": ACCOUNT_REVIEW_SWEEP_LOCK_KEY,
    "demo_reset": DEMO_RESET_LOCK_KEY,
    "mule_sweep": MULE_SWEEP_LOCK_KEY,
    "scout_run": SCOUT_RUN_LOCK_KEY,
    "chase_retrace": CHASE_RETRACE_LOCK_KEY,
    "backtest": BACKTEST_LOCK_KEY,
    "evaluation_request": EVALUATION_REQUEST_LOCK_KEY,
    "kb_lifecycle": KB_LIFECYCLE_LOCK_KEY,
    "learning_request": LEARNING_REQUEST_LOCK_KEY,
    "learning_run": LEARNING_RUN_LOCK_KEY,
    "sim_tick": SIM_TICK_LOCK_KEY,
    "story_s3": STORY_S3_LOCK_KEY,
    "probe_yield": PROBE_YIELD_LOCK_KEY,
    "chase_write": CHASE_WRITE_LOCK_KEY,
    "background_prune": BACKGROUND_PRUNE_LOCK_KEY,
    "story_s4": STORY_S4_LOCK_KEY,
}
