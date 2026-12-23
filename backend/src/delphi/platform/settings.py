"""Process configuration (docs/04 §6, docs/23 §4).

Every setting comes from an environment variable prefixed ``DELPHI_``. Settings are validated
once at start-up; an invalid or missing value stops the process with a precise message
(fail fast, docs/24 §1).
"""

from __future__ import annotations

from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from delphi.platform.auth_sessions import SessionPolicy
from delphi.platform.jobs import QueueConfig

# src/delphi/platform/settings.py → backend/
_BACKEND_DIR = Path(__file__).resolve().parents[3]
_REPO_DIR = _BACKEND_DIR.parent
_POSTGRES_SCHEMES = ("postgresql://", "postgresql+psycopg://")

Port = Annotated[int, Field(ge=1, le=65535)]
MIN_SECRET_KEY_LENGTH = 32
# dev and test only: a fixed, public key, so local runs need no secret. Never used in `demo`.
_DEVELOPMENT_SECRET_KEY = b"delphi-development-only-not-a-secret"


class Environment(StrEnum):
    DEV = "dev"
    TEST = "test"
    DEMO = "demo"


class LogLevel(StrEnum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"


class SettingsError(Exception):
    """Raised when the environment does not describe a runnable process."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DELPHI_", extra="ignore", frozen=True)

    env: Environment = Environment.DEV
    # The git SHA of the build; the image sets it (docs/23 §2). Returned by /health.
    version: str = "dev"
    log_level: LogLevel = LogLevel.INFO

    # The api and the worker connect as `delphi_app` (docs/17 §2).
    database_url: str
    # The worker's second pool, as `delphi_sim`, for the sim and evaluation code paths.
    # Only the worker needs it; the api never reads `sim_truth` (docs/04 §5.1).
    sim_database_url: str | None = None
    # Whether this deployment runs the simulator's jobs (docs/09 §3: the simulated outreach
    # call). Not a secret, so the api and the worker both get it: the api, which never holds the
    # sim URL, refuses a simulated call (503) unless it is set, and a worker started with it
    # must have `sim_database_url`.
    simulation_enabled: bool = False
    # `delphi migrate` connects as the schema owner, which can create roles and tables.
    # Defaults to `database_url` (local development with a single superuser).
    migrate_database_url: str | None = None
    migrations_dir: Path = _BACKEND_DIR / "migrations"
    # The built frontend (`pnpm build` output), served by the api at `/` (docs/18, ADR-0008).
    # The image sets /app/static (docs/23 §2). If it holds no index.html, nothing is served.
    static_dir: Path = _REPO_DIR / "frontend" / "dist"

    # At least 2 (plus as many again in overflow): a RUN_BACKTEST holds two connections while it
    # replays, its locked transaction and its read snapshot, and the lease heartbeat needs one more.
    db_pool_size: int = Field(default=5, ge=2, le=50)
    db_connect_timeout_s: int = Field(default=5, ge=1, le=60)
    # A pooled connection idle this long is checked before use (0: every checkout). One used
    # more recently is trusted, saving a round trip per checkout (#285, docs/23 §4).
    db_ping_idle_s: float = Field(default=5.0, ge=0, le=3600)
    # Readiness DB ping budget (docs/20 §3).
    ready_db_timeout_ms: int = Field(default=500, ge=50, le=10_000)

    # Job queue and worker (docs/04 §5.4, docs/20 §3).
    job_lease_s: int = Field(default=60, ge=5, le=3600)
    job_retry_backoff_s: int = Field(default=30, ge=1, le=3600)
    job_max_attempts: int = Field(default=3, ge=1, le=10)
    worker_default_concurrency: int = Field(default=2, ge=1, le=8)
    worker_fast_concurrency: int = Field(default=1, ge=1, le=4)
    worker_poll_interval_s: float = Field(default=1.0, gt=0, le=60)
    worker_heartbeat_max_age_s: int = Field(default=30, ge=5, le=600)
    # The demo reset's statement timeout: FR-SIM-08 wants it done in 60 s (docs/14 §10).
    demo_reset_timeout_s: float = Field(default=60.0, gt=0, le=600)
    # At the worker's start, the SIM_TICK background payments left PENDING_GUARDIAN with no
    # session are submitted (docs/14 §8, #385): this many per read, and at most this many in all.
    sim_orphan_submit_batch: int = Field(default=50, ge=1, le=500)
    sim_orphan_submit_max: int = Field(default=200, ge=0, le=5_000)
    # Passive probe adapters (docs/08 §2 step 4): their own bounded thread pool, so adapters
    # that time out cannot starve the event loop's default executor; and each adapter query's
    # statement_timeout = the KB's passive_adapter_timeout_ms + this margin, so an abandoned
    # query ends soon instead of holding a pool connection.
    passive_probe_threads: int = Field(default=8, ge=1, le=32)
    passive_statement_margin_ms: int = Field(default=200, ge=0, le=5_000)
    # ADR-0016 (#285): the api's Guardian steps (start, plan) run in this many worker
    # processes; 0 keeps them on threads in the api process.
    guardian_pool_workers: int = Field(default=0, ge=0, le=16)
    # How long one start of a pool worker may take before /ready reports it failed (#285).
    guardian_pool_warm_timeout_s: float = Field(default=60.0, gt=0, le=600)
    # The least time between a failed start of the pool and the next, however often /ready is
    # polled (#285): /ready is public and not rate limited.
    guardian_pool_warm_retry_s: float = Field(default=5.0, gt=0, le=300)
    # How long the api's shutdown waits for pool workers to finish their step (or a stalled
    # initializer) before it terminates them (#285).
    guardian_pool_shutdown_timeout_s: float = Field(default=10.0, gt=0, le=120)
    # SESSION_TIMEOUT_SWEEP (docs/08 §2, #513): how long past its timeouts a Guardian session
    # must be before the sweep takes it as abandoned (a live runner acts within moments), the
    # sessions one run ends at most, and each statement's timeout.
    session_sweep_grace_s: int = Field(default=60, ge=10, le=3_600)
    session_sweep_max_per_run: int = Field(default=200, ge=1, le=5_000)
    session_sweep_statement_timeout_ms: int = Field(default=5_000, ge=100, le=120_000)
    # Sessions and sign-in (docs/19 §2, docs/16 §1).
    session_idle_h: int = Field(default=12, ge=1, le=24 * 7)
    session_absolute_days: int = Field(default=7, ge=1, le=90)
    login_max_failures: int = Field(default=5, ge=1, le=100)
    login_window_min: int = Field(default=15, ge=1, le=24 * 60)
    # The global API rate limit: a token bucket per session (or address), docs/16 §1.
    rate_limit_per_s: float = Field(default=20.0, gt=0, le=10_000)
    rate_limit_burst: int = Field(default=40, ge=1, le=100_000)
    # Every request also takes a token from its client address's bucket, session or not, so a
    # caller cannot escape the limit by sending a new session cookie each time (#127). Higher
    # than the per-session limit, so several people behind one address are not throttled.
    rate_limit_address_per_s: float = Field(default=100.0, gt=0, le=10_000)
    rate_limit_address_burst: int = Field(default=200, ge=1, le=100_000)
    # Sign-in attempts per client address: each one costs an Argon2 hash (64 MiB), docs/19 §2.
    login_rate_per_s: float = Field(default=1.0, gt=0, le=1_000)
    login_rate_burst: int = Field(default=10, ge=1, le=10_000)
    # The public origin (scheme://host) mutating requests must come from (CSRF, docs/19 §4).
    # Unset in development: the request's own origin is used.
    public_origin: str | None = None
    # LLM (docs/15 §3). `template` is the kill switch and the default: no key, no calls.
    llm_provider: Literal["anthropic", "template"] = "template"
    llm_model: str = "claude-opus-5-5"
    # Off for a model with no fallback models, or an endpoint that does not take `fallbacks` (#568).
    llm_server_fallback: bool = True
    llm_daily_token_budget: int = Field(default=2_000_000, ge=0, le=1_000_000_000)
    anthropic_api_key: SecretStr | None = Field(default=None, validation_alias="ANTHROPIC_API_KEY")
    # Header carrying the real client IP behind the tunnel (`CF-Connecting-IP` in the home
    # deployment); unset: the socket peer.
    client_ip_header: str | None = None
    # Dataset profiles this deployment may generate (docs/23 §4). The home server leaves out
    # `eval`, whose generation needs about 3.8 GiB (docs/22 §1).
    dataset_profiles: str = "test,demo,eval"
    # Worker processes for one evaluation run (docs/22 §1, #261). Each forked worker copies part
    # of the dataset it reads, so 4 do not fit the cluster worker's 1536Mi on `eval`: evaluation
    # runs off-cluster or as its own Job sized for it (docs/22 §1). #124's entry point reads it.
    eval_workers: int = Field(default=4, ge=1, le=16)
    # The first ADMIN, created on start when no user exists (docs/19 §2, FR-PLT-03).
    bootstrap_admin_username: str | None = None
    bootstrap_admin_password: SecretStr | None = None
    # The api's server secret (docs/19 §5): it keys the Guardian's OTP digest (HMAC-SHA256,
    # docs/08 §4), so reading `probe_runs` reveals no live code (#171). Secret `delphi-app`,
    # api only. Generate with `openssl rand -hex 32`.
    secret_key: SecretStr | None = Field(default=None, min_length=MIN_SECRET_KEY_LENGTH)
    # Campaign recompute (docs/05 §5, #107), bounded after #263: touched cases per transaction,
    # transactions per run, and the most cases one connected component may load.
    campaign_batch: int = Field(default=50, ge=1, le=1_000)
    campaign_batches_per_run: int = Field(default=20, ge=1, le=1_000)
    campaign_max_component: int = Field(default=2_000, ge=10, le=5_000)
    # How old a touch must be before the recompute takes it: longer than any transaction that
    # opens, disposes or adds evidence to a case (#288), so a late commit is not skipped.
    campaign_settle_lag_s: int = Field(default=120, ge=0, le=3_600)
    # The most queue items (and reference sessions) one RUN_SCOUT loads, the newest of the
    # lookback (docs/11 §2, bounded after #263; approved on #255).
    scout_max_items: int = Field(default=500, ge=10, le=20_000)
    # How long SCOUT_AUTO_TRIGGER waits after a RUN_SCOUT FAILED before it enqueues another (#255).
    scout_failure_backoff_min: int = Field(default=60, ge=1, le=24 * 60)
    # The most sessions (and as many cases) one RUN_BACKTEST replays, the newest of the lookback
    # (docs/11 §4, bounded after #263).
    scout_backtest_max_items: int = Field(default=5_000, ge=10, le=50_000)
    # RUN_BACKTEST's attempts. One backtest replays at a time (lock 57), and a busy lock is a failed
    # attempt, so this outlasts another replay: 6 attempts wait 30+60+120+240+480 s (#300).
    scout_backtest_max_attempts: int = Field(default=6, ge=1, le=10)
    # CFCFRMS tickets CHASE_RETRACE settles per run, oldest sent first (docs/10 §5, #263).
    chase_tickets_per_run: int = Field(default=200, ge=1, le=10_000)
    # Open operations CHASE_RETRACE re-traces per transaction and per run (docs/10 §5 step 5,
    # bounded after #263): each re-trace reads the operation's ledger, so a batch is small.
    chase_retrace_batch: int = Field(default=10, ge=1, le=200)
    chase_retrace_max_per_run: int = Field(default=50, ge=1, le=2_000)
    # How long a chase start waits behind another start for the same complaint (docs/10 §1,
    # #408): past it the start answers 409 with Retry-After, so waiting starts can't hold the
    # pool's connections while one traces (its statements have their own 30 s timeout).
    chase_start_lock_timeout_ms: int = Field(default=2_000, ge=100, le=60_000)
    # The ACCOUNT_REVIEW sweep (docs/09 §1, #109), bounded after #263: reviews opened per
    # transaction and per run, and how old a complaint may be and still open a review.
    review_sweep_batch: int = Field(default=25, ge=1, le=500)
    review_sweep_max_per_run: int = Field(default=100, ge=1, le=5_000)
    review_complaint_lookback_days: int = Field(default=30, ge=1, le=365)
    # A candidate whose review fails to open waits retry_base_s, doubling with each failed
    # attempt up to retry_max_s, so it cannot block the sweep (#290).
    review_retry_base_s: int = Field(default=60, ge=1, le=86_400)
    review_retry_max_s: int = Field(default=3_600, ge=1, le=7 * 86_400)
    # MULE_SWEEP (docs/13 §6, #252), bounded after #263: accounts rescored per transaction and
    # per run. A run rescores the accounts whose score is older than mule_sweep_interval_min.
    mule_sweep_batch: int = Field(default=200, ge=1, le=2_000)
    mule_sweep_max_per_run: int = Field(default=2_000, ge=1, le=50_000)
    # Retention (docs/17 §6).
    outbox_retention_h: int = Field(default=24, ge=1, le=24 * 30)
    idempotency_retention_h: int = Field(default=24, ge=1, le=24 * 30)
    # BACKGROUND_PRUNE (docs/14 §8, docs/17 §6, #379): how long a background live session keeps
    # its Guardian session, probe runs, shadow evaluations, telemetry and ground truth. At least
    # the probe-yield range (2 × (recent + baseline) days, checked below), so the drift detector
    # keeps every run it reads. Sessions pruned per transaction and per hourly run, and each
    # statement's timeout.
    background_retention_days: int = Field(default=90, ge=1, le=3_650)
    background_prune_batch: int = Field(default=500, ge=1, le=5_000)
    background_prune_max_per_run: int = Field(default=10_000, ge=1, le=200_000)
    background_prune_statement_timeout_ms: int = Field(default=30_000, ge=100, le=600_000)
    # The worker's sampled gauges (docs/20 §2, #526): how often, and each statement's timeout.
    metrics_sample_interval_s: float = Field(default=15.0, ge=1, le=600)
    metrics_sample_statement_timeout_ms: int = Field(default=2_000, ge=100, le=60_000)
    # The Overview's operations alerts (docs/20 §4, #528): SSE_OUTBOX_LAG when the oldest event
    # the api's event hub has not read is older than this, and BACKUP_AGE when the last
    # successful backup (`ops_backup_runs`) is older than this, or there is none.
    alert_outbox_lag_s: int = Field(default=30, ge=1, le=3_600)
    alert_backup_max_age_h: int = Field(default=36, ge=1, le=24 * 30)
    # Probe-yield drift, PROBE_YIELD_DEGRADED (docs/12 §5).
    yield_recent_days: int = Field(default=7, ge=1, le=90)
    yield_baseline_days: int = Field(default=28, ge=1, le=365)
    yield_drift_ratio: float = Field(default=0.7, gt=0, lt=1)
    yield_min_recent_count: int = Field(default=30, ge=1)
    yield_min_baseline_count: int = Field(default=30, ge=1)
    # Off-policy evaluation of the first active probe (docs/12 §3).
    ope_bootstrap_resamples: int = Field(default=1_000, ge=100, le=100_000)
    ope_min_ess: float = Field(default=30.0, gt=0)
    ope_min_support_coverage: float = Field(default=0.5, gt=0, le=1)
    # RUN_LEARNING's Dirichlet update (docs/12 §2): no forgetting by default (0.98 for drift
    # experiments), the ESS cap, the held-out share, and how many sessions and cases it reads.
    learning_decay: float = Field(default=1.0, gt=0, le=1)
    learning_max_ess: float = Field(default=500.0, ge=2, le=500)
    learning_holdout_share: float = Field(default=0.2, ge=0, lt=1)
    learning_max_subjects: int = Field(default=50_000, ge=1, le=1_000_000)
    # docs/12 §2: a learning candidate whose held-out log loss is worse than its parent's by
    # more than this (nats) needs an override reason to be promoted
    learning_promotion_max_loss_increase: float = Field(default=0.02, ge=0, le=10)
    # Investigator trace analytics on the Learning page (docs/09 §5, docs/12 §6, #122).
    trace_stall_minutes: float = Field(default=10.0, gt=0, le=24 * 60)
    trace_heatmap_positions: int = Field(default=8, ge=2, le=50)
    trace_stall_list_limit: int = Field(default=10, ge=1, le=100)
    trace_analytics_cache_s: int = Field(default=60, ge=0, le=3_600)
    # How long a request waits for another's refresh before 429 RATE_LIMITED (one at a time).
    trace_analytics_wait_s: float = Field(default=10.0, gt=0, le=60)
    # Each statement of a refresh is cut off after this long (SET LOCAL statement_timeout).
    trace_analytics_statement_timeout_ms: int = Field(default=5_000, ge=100, le=120_000)

    http_host: str = "0.0.0.0"  # nosec B104: binds inside the pod only (docs/23 §4)
    http_port: Port = 8000
    metrics_port: Port = 9000

    @field_validator("database_url", "sim_database_url", "migrate_database_url")
    @classmethod
    def _postgres_only(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith(_POSTGRES_SCHEMES):
            msg = "must be a PostgreSQL URL (postgresql://user:password@host:port/db)"
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _retention_covers_probe_yield(self) -> Settings:
        # PROBE_YIELD_DAILY rebuilds its range from the probe runs (docs/12 §5): a shorter
        # retention would delete runs it still reads.
        needed = 2 * (self.yield_recent_days + self.yield_baseline_days)
        if self.background_retention_days < needed:
            msg = (
                f"background_retention_days must be at least {needed}: the probe-yield range,"
                " 2 × (yield_recent_days + yield_baseline_days)"
            )
            raise ValueError(msg)
        return self

    @property
    def background_retention(self) -> timedelta:
        return timedelta(days=self.background_retention_days)

    @property
    def queue_config(self) -> QueueConfig:
        return QueueConfig(
            lease=timedelta(seconds=self.job_lease_s),
            retry_backoff=timedelta(seconds=self.job_retry_backoff_s),
            default_max_attempts=self.job_max_attempts,
        )

    @property
    def allowed_dataset_profiles(self) -> frozenset[str]:
        return frozenset(p.strip() for p in self.dataset_profiles.split(",") if p.strip())

    @property
    def session_policy(self) -> SessionPolicy:
        return SessionPolicy(
            idle=timedelta(hours=self.session_idle_h),
            absolute=timedelta(days=self.session_absolute_days),
        )

    @property
    def login_window(self) -> timedelta:
        return timedelta(minutes=self.login_window_min)

    @property
    def session_sweep_grace(self) -> timedelta:
        return timedelta(seconds=self.session_sweep_grace_s)

    @property
    def outbox_retention(self) -> timedelta:
        return timedelta(hours=self.outbox_retention_h)

    @property
    def alert_outbox_lag(self) -> timedelta:
        return timedelta(seconds=self.alert_outbox_lag_s)

    @property
    def alert_backup_max_age(self) -> timedelta:
        return timedelta(hours=self.alert_backup_max_age_h)

    @property
    def idempotency_retention(self) -> timedelta:
        return timedelta(hours=self.idempotency_retention_h)

    @property
    def otp_key(self) -> bytes:
        """The key for the OTP digest. ``demo`` must set ``DELPHI_SECRET_KEY``; dev and test fall
        back to a fixed development key. Read only where the Guardian is built, so a process
        that runs no Guardian starts without it."""
        if self.secret_key is not None:
            return self.secret_key.get_secret_value().encode()
        if self.env is Environment.DEMO:
            raise SettingsError("invalid configuration:\n  DELPHI_SECRET_KEY: required in demo")
        return _DEVELOPMENT_SECRET_KEY

    @property
    def effective_migrate_url(self) -> str:
        return self.migrate_database_url or self.database_url


def load_settings() -> Settings:
    """Read and validate settings from the environment, or raise ``SettingsError``."""
    try:
        return Settings()  # type: ignore[call-arg]  # required fields come from the environment
    except ValidationError as exc:
        problems = []
        for error in exc.errors():
            field = ".".join(str(part) for part in error["loc"]) or "settings"
            problems.append(f"DELPHI_{field.upper()}: {error['msg']}")
        raise SettingsError("invalid configuration:\n  " + "\n  ".join(problems)) from None


def sqlalchemy_url(url: str) -> str:
    """Use the psycopg 3 driver whatever scheme the operator wrote."""
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url.removeprefix("postgresql://")
    return url


def libpq_url(url: str) -> str:
    """The plain libpq form (``postgresql://``) for drivers used without SQLAlchemy."""
    return "postgresql://" + url.split("://", 1)[1]
