"""The ``delphi`` command (docs/04 §4): ``api``, ``worker``, ``migrate``, ``seed``, ``openapi``,
``kb validate``, ``sim freeze-response-models`` and ``sim stats``.

This module is the process entrypoint and the only importer of ``delphi.api``. Configuration
errors exit with status 2 and a message naming the variable (fail fast, docs/24 §1).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import UUID

import uvicorn
from alembic import command
from pydantic import ValidationError
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from delphi.api.app import create_app
from delphi.api.contract import OPENAPI_FILE, openapi_document
from delphi.chase.api import placed_lien_totals
from delphi.chase.candidates import Scored, StoredMuleScores
from delphi.chase.jobs import register_chase_jobs
from delphi.evaluation.config import load_evaluation_config
from delphi.evaluation.harness import WORKERS as EVAL_WORKERS
from delphi.evaluation.jobs import register_evaluation_jobs
from delphi.evaluation.pipeline import evaluate
from delphi.guardian.api import (
    LiveGuardian,
    SweepConfig,
    WorkerGuardian,
    case_trail,
    live_guardian,
    register_guardian_jobs,
    worker_guardian,
)
from delphi.guardian.service import GuardianService
from delphi.guardian.steps import PoolSteps, install_service
from delphi.guardian.story_prior import StoryPrior
from delphi.kb.canonical import content_sha256
from delphi.kb.issues import KbValidationError
from delphi.kb.loader import load_and_validate
from delphi.kb.model import KnowledgeBase
from delphi.kb.question_variants import register_question_variant_jobs
from delphi.kb.store import active_version, active_version_id, ensure_kb_v1
from delphi.learning.api import ope_config
from delphi.learning.dirichlet import LearningParams
from delphi.learning.drift import DriftConfig
from delphi.learning.jobs import register_learning_jobs, restore_probe_yield_gauge
from delphi.llm.evaluation import CASES_FILE, load_cases, render_report, run_eval
from delphi.llm.service import LlmService, primary_provider
from delphi.navigator.api import OUTREACH as OUTREACH_SOURCE
from delphi.navigator.api import refresh_chased_cases, request_evidence, sample_case_gauges
from delphi.navigator.campaign_store import Limits as CampaignLimits
from delphi.navigator.jobs import register_navigator_jobs
from delphi.navigator.reviews import SweepLimits
from delphi.platform.accounts import BootstrapError, ensure_bootstrap_admin
from delphi.platform.audit import verify as audit_verify
from delphi.platform.clock import SystemClock
from delphi.platform.db import (
    alembic_config,
    current_revision,
    make_engine,
    make_session_factory,
    migration_head,
)
from delphi.platform.errors import DelphiError
from delphi.platform.events import EventHub
from delphi.platform.health import ExtraCheck
from delphi.platform.jobs import JobRegistry
from delphi.platform.logging import configure_logging, get_logger
from delphi.platform.metrics import KB_ACTIVE_VERSION, SSE_CLIENTS, metrics_server
from delphi.platform.settings import Settings, SettingsError, libpq_url, load_settings
from delphi.platform.wiring import Platform, build_platform
from delphi.platform.worker import (
    GaugeSampler,
    build_registry,
    install_stop_handlers,
    run_worker,
)
from delphi.probes.api import (
    SimBeneficiaryIntel,
    SimPhoneRisk,
    SimSessionTelemetry,
    passive_executor,
    passive_fetchers,
)
from delphi.probes.registry import CLASSIFIER_NAMES
from delphi.scout.jobs import register_scout_jobs
from delphi.sensing.api import SensingInference, retrain_obsolete
from delphi.sensing.config import load_sensing_config
from delphi.sensing.jobs import register_sensing_jobs
from delphi.sensing.mule_scores import MuleSweepLimits
from delphi.sim.api import (
    PROFILES,
    S4Step,
    dataset_exists,
    request_dataset,
    s4_step,
    scripted_priors,
)
from delphi.sim.background import submit_orphans
from delphi.sim.customer import LiveCustomer
from delphi.sim.dataset import generate_dataset
from delphi.sim.generator_config import load_generator_config
from delphi.sim.jobs import register_sim_jobs
from delphi.sim.prune import register_prune_job
from delphi.sim.reset import register_reset_job
from delphi.sim.response_models import (
    GENERATED_FILE,
    dump_yaml,
    freeze,
    load_config,
    load_response_models,
)
from delphi.sim.stats import dataset_stats, format_report
from delphi.sim.stories import register_story_job

EXIT_CONFIG_ERROR = 2
# src/delphi/cli.py → the repository's kb/ (KB v1)
_REPO_KB_DIR = Path(__file__).resolve().parents[3] / "kb"
log = get_logger(__name__)


def _kb_validate(args: argparse.Namespace) -> int:
    try:
        kb = load_and_validate(Path(args.path), CLASSIFIER_NAMES)
    except KbValidationError as exc:
        for issue in exc.issues:
            print(issue, file=sys.stderr)
        print(f"KB invalid: {len(exc.issues)} issue(s)", file=sys.stderr)
        return 1
    print(
        f"KB valid: {kb.name} - {len(kb.hypotheses)} hypotheses, {len(kb.sources)} sources, "
        f"sha256 {content_sha256(kb)}"
    )
    return 0


def _openapi(args: argparse.Namespace) -> int:
    out = Path(args.out)
    document = openapi_document()
    if args.check:
        if not out.is_file() or out.read_text(encoding="utf-8") != document:
            print(f"{out} is out of date: run `uv run delphi openapi`", file=sys.stderr)
            return 1
        print(f"{out} is up to date")
        return 0
    out.write_text(document, encoding="utf-8", newline="\n")
    print(f"wrote {out}")
    return 0


def _freeze_response_models(args: argparse.Namespace) -> int:
    try:
        kb = load_and_validate(Path(args.kb), CLASSIFIER_NAMES)
    except KbValidationError as exc:
        print(f"KB invalid: {len(exc.issues)} issue(s); run `delphi kb validate`", file=sys.stderr)
        return 1
    text = dump_yaml(freeze(kb, load_config()))
    out = Path(args.out)
    if args.check:
        if not out.is_file() or out.read_text(encoding="utf-8") != text:
            print(
                f"{out} is out of date: run `uv run delphi sim freeze-response-models`",
                file=sys.stderr,
            )
            return 1
        print(f"{out} is up to date")
        return 0
    out.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {out}")
    return 0


def _sim_stats(args: argparse.Namespace) -> int:
    """Generate a profile in memory and print its stats report (docs/25 M2)."""
    kb = load_and_validate(Path(args.kb), CLASSIFIER_NAMES)
    config = load_generator_config()
    created_at = datetime.now(UTC) if args.profile == "demo" else None
    dataset = generate_dataset(config, args.profile, kb=kb, created_at=created_at)
    print(format_report(dataset_stats(dataset, config)))
    return 0


def _with_settings(run: Callable[[Settings], int]) -> Callable[[argparse.Namespace], int]:
    def command(_args: argparse.Namespace) -> int:
        try:
            settings = load_settings()
        except SettingsError as exc:
            print(f"delphi: {exc}", file=sys.stderr)
            return EXIT_CONFIG_ERROR
        configure_logging(settings.log_level)
        try:
            return run(settings)
        except SettingsError as exc:
            print(f"delphi: {exc}", file=sys.stderr)
            return EXIT_CONFIG_ERROR

    return command


def _quiet_alembic() -> None:
    # /ready reads the schema revision through Alembic, which logs at INFO on every call.
    logging.getLogger("alembic.runtime.migration").setLevel(logging.WARNING)


def _api(settings: Settings) -> int:
    _quiet_alembic()
    platform = build_platform(settings, process="api")
    hub = EventHub(platform.sessions, libpq_url(settings.database_url))
    slot = live_guardian_for(platform)
    live, free_pool = slot.live, slot.free
    try:
        password = settings.bootstrap_admin_password
        with platform.sessions.begin() as session:
            ensure_bootstrap_admin(
                session,
                platform.clock,
                username=settings.bootstrap_admin_username,
                password=password.get_secret_value() if password else None,
            )
    except BootstrapError as exc:
        free_pool()
        platform.close()
        raise SettingsError(str(exc)) from None
    SSE_CLIENTS.set_function(lambda: hub.subscriber_count)
    try:
        metrics = metrics_server(settings.metrics_port)
    except BaseException:  # a port in use: nothing has started yet, so just clean up (#431)
        free_pool()
        platform.close()
        raise
    threading.Thread(target=metrics.serve_forever, name="metrics", daemon=True).start()
    try:
        # A pool's first worker starts in the background (#285), inside the cleanup scope.
        slot.start_pool()
        app = create_app(platform, event_hub=hub, guardian_runner=live)
        app.state.ready_checks = slot.ready_checks
        app.state.chase_candidates = chase_candidates_for()
        uvicorn.run(
            app,
            host=settings.http_host,
            port=settings.http_port,
            log_config=None,  # logging is configured by configure_logging (docs/20 §1)
            access_log=False,
            server_header=False,
        )
    finally:
        metrics.shutdown()
        free_pool()
        platform.close()
    return 0


def chase_candidates_for() -> Scored:
    """The api's chase candidates (docs/10 §4, #112): scored with the mule scores the sweep
    stored, read on the operation's own connection. Time runs REAL, as for the Guardian
    (`DELPHI_TIME_MODE` is not a setting yet)."""
    return Scored(
        StoredMuleScores(), p_mule_fallback=load_sensing_config().features.mule_score_fallback
    )


def _active_kb(platform: Platform) -> KnowledgeBase:
    """The ACTIVE KB version from the database (TD-3 repaid by #15)."""
    with platform.sessions() as session:
        active = active_version(session)
    if active is None:
        raise SettingsError("no ACTIVE KB version: run `delphi migrate` first (docs/07 §1)")
    return active.kb


def _s4_step(platform: Platform) -> S4Step:
    """Story S-4's next step, read when its job starts (docs/14 §10)."""
    with platform.sessions() as session:
        return s4_step(session)


def _guardian_service(
    platform: Platform, kb: KnowledgeBase
) -> tuple[GuardianService, Callable[[], None]]:
    """The Guardian service both runners use (#95, docs/08 §2): the sensing inference as the
    prior (#92) and the simulated passive adapters over the bank (docs/08 §5). Returns it with a
    function that frees its thread pool.

    Time runs REAL (`demo_time=False`): `DELPHI_TIME_MODE` (docs/07) is not a setting yet."""
    settings = platform.settings
    timeout_ms = (
        kb.config.guardrails.passive_adapter_timeout_ms + settings.passive_statement_margin_ms
    )
    inference = SensingInference(platform.engine, platform.clock)
    telemetry = SimSessionTelemetry(platform.engine, timeout_ms)
    fetchers = passive_fetchers(
        SimBeneficiaryIntel(platform.engine, inference, timeout_ms),
        SimPhoneRisk(platform.engine, timeout_ms),
        telemetry,
        telemetry,
    )
    executor = passive_executor(settings.passive_probe_threads)
    # A demo story's payment starts from the story's scripted prior (docs/06 §17, #291).
    prior = StoryPrior(inference, scripted_priors())
    service = GuardianService(
        platform.sessions,
        platform.clock,
        prior,
        fetchers,
        executor,
        otp_key=settings.otp_key,
    )
    return service, executor.shutdown


@dataclass
class GuardianSlot:
    """``live_guardian_for``'s result: the slot, a function that frees its pools, the
    ``/ready`` checks the slot adds and a function that starts its pool's first worker in the
    background (the step pool's, #285; nothing to start on threads)."""

    live: LiveGuardian
    free: Callable[[], None]
    ready_checks: dict[str, ExtraCheck]
    start_pool: Callable[[], None] = lambda: None


def live_guardian_for(
    platform: Platform, *, kb_source: Callable[[Platform], KnowledgeBase] = _active_kb
) -> GuardianSlot:
    """The api's Guardian runner slot (#95, docs/08 §2): an API runner for the mock phone's
    LIVE sessions.

    With ``DELPHI_GUARDIAN_POOL_WORKERS`` > 0, start and plan run in that many worker processes
    (ADR-0016), each with its own service built by ``_init_guardian_step_worker``. Building the
    slot starts no worker; ``/ready`` reports the pool not ready until one has run a step, and
    the api starts the first one in the background (``PoolSteps.start_warming``, #285)."""
    service, free_threads = _guardian_service(platform, kb_source(platform))
    workers = platform.settings.guardian_pool_workers
    if workers == 0:
        live = live_guardian(service, platform.sessions, platform.clock)
        return GuardianSlot(live, free_threads, {})
    steps = PoolSteps(
        workers,
        partial(_init_guardian_step_worker, platform.settings),
        shutdown_timeout_s=platform.settings.guardian_pool_shutdown_timeout_s,
        warm_retry_s=platform.settings.guardian_pool_warm_retry_s,
    )
    timeout_s = platform.settings.guardian_pool_warm_timeout_s

    def free_pools() -> None:
        steps.shutdown()
        free_threads()

    return GuardianSlot(
        live_guardian(service, platform.sessions, platform.clock, steps),
        free_pools,
        {"guardian_pool": lambda _conn: steps.readiness(timeout_s)},
        lambda: steps.start_warming(timeout_s),
    )


def _init_guardian_step_worker(settings: Settings) -> None:
    """A Guardian step worker's composition root (ADR-0016): its own platform (database
    engine), the ACTIVE KB and the same service the api builds. It reads the ACTIVE KB as the
    api does at start-up; a KB switch reaches both at the next restart."""
    platform = build_platform(settings, process="guardian-step")
    service, _free_threads = _guardian_service(platform, _active_kb(platform))
    install_service(lambda: service)  # lives as long as the worker process


@dataclass
class WorkerParts:
    """What the worker's composition root builds: the job handlers, and with the simulator's
    pool that pool and the WORKER Guardian runner (#95, #101)."""

    registry: JobRegistry
    sim_engine: Engine | None = None
    guardian: WorkerGuardian | None = None
    free_pool: Callable[[], None] | None = None
    # With the background payments: submit those a tick left without a session (#385). Called
    # once the Guardian runner has started.
    submit_orphans: Callable[[], list[UUID]] | None = None

    def close(self) -> None:
        if self.guardian is not None:
            self.guardian.stop()
        if self.free_pool is not None:
            self.free_pool()
        if self.sim_engine is not None:
            self.sim_engine.dispose()


def worker_registry(
    platform: Platform, *, kb_source: Callable[[Platform], KnowledgeBase] = _active_kb
) -> WorkerParts:
    """The worker's handlers: the platform's and sensing's, plus the simulator's when it has its
    `delphi_sim` pool (`DELPHI_SIM_DATABASE_URL`, docs/17 §2). The api never gets that pool.
    The simulator's jobs use the ACTIVE KB (``kb_source``).

    With the pool comes the worker's Guardian runner (runner WORKER, docs/08 §1): simulated
    customers answer its AUTOPLAY sessions, which read ground truth through `delphi_sim`, and
    `DEMO_STORY` submits the story payments to it. The caller starts it (``guardian.start()``
    resumes its unfinished sessions, FR-GDN-14) and closes the parts."""
    registry = build_registry(platform)
    settings = platform.settings
    register_sensing_jobs(
        registry,
        engine=platform.engine,
        sessions=platform.sessions,
        clock=platform.clock,
        mule_sweep=MuleSweepLimits.of(settings),
    )
    register_guardian_jobs(
        registry,
        sessions=platform.sessions,
        clock=platform.clock,
        config=SweepConfig(
            grace=settings.session_sweep_grace,
            max_per_run=settings.session_sweep_max_per_run,
            statement_timeout_ms=settings.session_sweep_statement_timeout_ms,
        ),
    )
    register_chase_jobs(
        registry,
        sessions=platform.sessions,
        clock=platform.clock,
        tickets_per_run=settings.chase_tickets_per_run,
        retrace_batch=settings.chase_retrace_batch,
        retrace_max_per_run=settings.chase_retrace_max_per_run,
        candidates=chase_candidates_for(),
        # docs/09 §7 (#512): a settled ticket or a closed chase changes its cases' DD packs.
        on_changed=lambda ids: refresh_chased_cases(platform.sessions, ids, case_trail),
    )
    register_evaluation_jobs(
        registry,
        sessions=platform.sessions,
        clock=platform.clock,
        git_sha=settings.version,
        allowed_profiles=settings.allowed_dataset_profiles,
    )
    register_learning_jobs(
        registry,
        sessions=platform.sessions,
        clock=platform.clock,
        params=LearningParams(
            decay=settings.learning_decay,
            max_ess=settings.learning_max_ess,
            holdout_share=settings.learning_holdout_share,
        ),
        max_subjects=settings.learning_max_subjects,
        drift=DriftConfig.of(settings),
        ope=ope_config(settings),
    )
    llm = LlmService(
        platform.sessions,
        platform.clock,
        primary_provider(settings),
        settings.llm_daily_token_budget,
    )
    register_navigator_jobs(
        registry,
        sessions=platform.sessions,
        llm=llm,
        trail=case_trail,
        clock=platform.clock,
        campaign_limits=CampaignLimits.of(settings),
        p_mule_fallback=load_sensing_config().features.mule_score_fallback,
        review_limits=SweepLimits.of(settings),
    )
    register_question_variant_jobs(
        registry, sessions=platform.sessions, clock=platform.clock, llm=llm
    )
    register_scout_jobs(
        registry,
        sessions=platform.sessions,
        clock=platform.clock,
        max_items=settings.scout_max_items,
        failure_backoff=timedelta(minutes=settings.scout_failure_backoff_min),
        backtest_max_items=settings.scout_backtest_max_items,
        llm=llm,
    )
    if settings.simulation_enabled and settings.sim_database_url is None:
        # The api accepts simulated calls on this flag; a worker without the simulator's pool
        # would leave them queued for ever (docs/09 §3).
        raise SettingsError(
            "DELPHI_SIMULATION_ENABLED is set but DELPHI_SIM_DATABASE_URL is not: the worker"
            " could not run the simulator's jobs."
        )
    if settings.sim_database_url is None:
        log.warning("worker.sim_jobs_disabled", reason="DELPHI_SIM_DATABASE_URL is not set")
        return WorkerParts(registry)
    kb = kb_source(platform)
    sim_engine = make_engine(
        settings.sim_database_url,
        pool_size=settings.db_pool_size,
        connect_timeout_s=settings.db_connect_timeout_s,
        application_name="delphi-worker-sim",
        ping_idle_s=settings.db_ping_idle_s,
    )
    service, free_pool = _guardian_service(platform, kb)
    customer = LiveCustomer(sim_engine, load_response_models(), kb.config.classifiers)
    guardian = worker_guardian(service, customer, platform.sessions, platform.clock)
    register_sim_jobs(
        registry,
        sim_engine=sim_engine,
        clock=platform.clock,
        kb=kb,
        allowed_profiles=settings.allowed_dataset_profiles,
        record_outreach=_outreach_recorder(platform),
        # SIM_TICK moves the mule network and makes background payments only in a simulated
        # deployment (docs/14 §8); the worker's Guardian runner decides those payments.
        held=placed_lien_totals if settings.simulation_enabled else None,
        background_submit=guardian.submit if settings.simulation_enabled else None,
    )
    register_story_job(
        registry,
        sim_engine=sim_engine,
        clock=platform.clock,
        customer=customer,
        submit=guardian.submit,
        held=placed_lien_totals,
        s4_step=partial(_s4_step, platform),
        thresholds=kb.config.classifiers,
    )
    register_reset_job(
        registry,
        sim_engine=sim_engine,
        clock=platform.clock,
        timeout_s=settings.demo_reset_timeout_s,
        drop_sessions=guardian.abandon,
    )
    orphans = None
    if settings.simulation_enabled:
        # with the background payments it prunes (#379)
        register_prune_job(
            registry,
            sim_engine=sim_engine,
            clock=platform.clock,
            retention=settings.background_retention,
            batch=settings.background_prune_batch,
            max_per_run=settings.background_prune_max_per_run,
            statement_timeout_ms=settings.background_prune_statement_timeout_ms,
        )
        orphans = partial(
            submit_orphans,
            sim_engine,
            guardian.submit,
            batch=settings.sim_orphan_submit_batch,
            limit=settings.sim_orphan_submit_max,
        )
    return WorkerParts(registry, sim_engine, guardian, free_pool, orphans)


def gauge_sampler(platform: Platform) -> GaugeSampler:
    """The worker's database gauges (docs/20 §2, #526): the open cases and the ACTIVE KB."""

    def sample(session: Session, now: datetime) -> Callable[[], None]:
        publish_cases = sample_case_gauges(session, now)
        version = active_version_id(session) or 0

        def publish() -> None:
            publish_cases()
            KB_ACTIVE_VERSION.set(version)

        return publish

    return GaugeSampler(
        platform.sessions,
        platform.clock,
        sample,
        interval_s=platform.settings.metrics_sample_interval_s,
        statement_timeout_ms=platform.settings.metrics_sample_statement_timeout_ms,
    )


def _outreach_recorder(platform: Platform) -> Callable[[UUID, str], None]:
    """A simulated outreach answer recorded as the case's evidence, as the app role (docs/09
    §3): the same evidence fetch an investigator's recorded result goes through."""

    def record_outreach(case_id: UUID, outcome: str) -> None:
        with platform.sessions.begin() as session:
            request_evidence(
                session,
                platform.clock,
                case_id,
                OUTREACH_SOURCE,
                requested_by=None,
                recorded_outcome=outcome,
                note="Simulated outreach call.",
            )

    return record_outreach


def _worker(settings: Settings) -> int:
    _quiet_alembic()
    stop = threading.Event()
    install_stop_handlers(stop)
    platform = build_platform(settings, process="worker")
    parts = worker_registry(platform)
    try:
        # The probe-yield gauge is process-local: set it from the stored rows (#406).
        restore_probe_yield_gauge(
            platform.sessions, platform.clock, DriftConfig.of(platform.settings)
        )
        with platform.sessions.begin() as session:
            retrain_obsolete(session, platform.clock)  # models an older release stored
        if parts.guardian is not None:
            parts.guardian.start()
            if parts.submit_orphans is not None:
                parts.submit_orphans()  # after the resumed sessions: none of theirs is an orphan
            # Stop the session tasks when asked to stop, before the platform's pool closes.
            threading.Thread(
                target=_on_stop, args=(stop, parts.guardian.stop), name="guardian-stop", daemon=True
            ).start()
        run_worker(platform, stop, registry=parts.registry, gauges=gauge_sampler(platform))
    finally:
        parts.close()
    return 0


def _on_stop(stop: threading.Event, then: Callable[[], None]) -> None:
    stop.wait()
    then()


def _seed(settings: Settings, args: argparse.Namespace) -> int:
    """Queue `GENERATE_DATASET` for the worker and exit (docs/23 §4: the PostSync hook runs it on
    every deploy). The key names the profile and seed, so running it again is harmless."""
    seed = (
        args.seed if args.seed is not None else load_generator_config().profiles[args.profile].seed
    )
    params: dict[str, object] = {"profile": args.profile, "seed": seed}
    if args.personas is not None:
        params["personas"] = args.personas
    platform = build_platform(settings, process="seed")
    try:
        with platform.sessions.begin() as session:
            if args.if_empty and dataset_exists(session):
                print("delphi seed: the database already holds a dataset; nothing to do")
                return 0
            queued = request_dataset(
                session,
                platform.clock,
                idempotency_key=f"GENERATE_DATASET:{args.profile}:seed-{seed}",
                params=params,
                allowed_profiles=settings.allowed_dataset_profiles,
            )
    except DelphiError as exc:
        print(f"delphi seed: {exc}", file=sys.stderr)
        return 1
    finally:
        platform.close()
    state = (
        "queued"
        if queued.created
        else "queued again (it had failed)"
        if queued.requeued
        else "already queued"
    )
    print(f"GENERATE_DATASET job {queued.job_id} {state} ({args.profile}, seed {seed})")
    return 0


def _migrate(settings: Settings) -> int:
    if not settings.migrations_dir.is_dir():
        raise SettingsError(f"DELPHI_MIGRATIONS_DIR: {settings.migrations_dir} is not a directory")
    command.upgrade(alembic_config(settings.migrations_dir, settings.effective_migrate_url), "head")
    # Then KB v1, if no KB version exists yet (docs/07 §1, docs/23 §4): idempotent, so the
    # migrate Job can run on every deploy.
    try:
        kb = load_and_validate(_REPO_KB_DIR, CLASSIFIER_NAMES)
    except KbValidationError as exc:
        for issue in exc.issues:
            print(f"delphi migrate: KB v1: {issue}", file=sys.stderr)
        return 1
    engine = make_engine(settings.effective_migrate_url, application_name="delphi-migrate")
    try:
        with make_session_factory(engine).begin() as session:
            created = ensure_kb_v1(session, SystemClock(), kb)
    finally:
        engine.dispose()
    if created is not None:
        log.info("migrate.kb_v1_loaded", kb_version_id=created, content_sha256=content_sha256(kb))
    log.info("migrate.done")
    return 0


LLM_EVAL_REPORTS = _REPO_KB_DIR.parent / "docs" / "reports"


def _llm_eval(args: argparse.Namespace) -> int:
    """docs/15 §8: run the fixed cases through the real model and write the report. Needs
    DELPHI_LLM_PROVIDER=anthropic and ANTHROPIC_API_KEY; it uses no database."""
    try:
        settings = Settings(  # the eval reads no database; any other DELPHI_* comes from env
            database_url=os.environ.get("DELPHI_DATABASE_URL", "postgresql://unused/llm-eval")
        )
    except ValidationError as exc:
        print(f"delphi: invalid configuration: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    provider = primary_provider(settings)
    if provider is None:
        print(
            "delphi llm-eval: set DELPHI_LLM_PROVIDER=anthropic and ANTHROPIC_API_KEY"
            " (the run calls the real model and costs money)",
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR
    report = run_eval(provider, load_cases(Path(args.cases)))
    today = datetime.now(UTC).date()
    out = Path(args.out) if args.out else LLM_EVAL_REPORTS / f"llm-eval-{today.isoformat()}.md"
    out.write_text(render_report(report, on=today, git_sha=settings.version), encoding="utf-8")
    print(f"llm-eval: {'PASS' if report.passed else 'FAIL'}; report written to {out}")
    return 0 if report.passed else 1


# docs/22 §1: the profiles with an evaluation window (`demo` has none).
EVAL_PROFILES = ("test", "eval")


def _git_sha(given: str | None, profile: str) -> str | None:
    """The report's commit: ``--git-sha``, else `DELPHI_VERSION` (the image's). An `eval`
    report is committed (docs/22 §1), so it must name its commit; a `test` run may say
    ``unknown``. None means the run is refused."""
    sha = given or os.environ.get("DELPHI_VERSION")
    if sha:
        return sha
    return None if profile == "eval" else "unknown"


def _evaluate(args: argparse.Namespace) -> int:
    """docs/22 §1: one evaluation run in memory, written as the report. It uses no database:
    the dataset is generated, and the policies replayed, in this process."""
    workers = args.workers
    if workers is None:
        # Read here, not while the parser is built: a bad value fails this command only.
        env = os.environ.get("DELPHI_EVAL_WORKERS", str(EVAL_WORKERS))
        try:
            workers = int(env)
        except ValueError:
            print(
                f"evaluate: DELPHI_EVAL_WORKERS must be a whole number, not {env!r}",
                file=sys.stderr,
            )
            return 2
    git_sha = _git_sha(args.git_sha, args.profile)
    if git_sha is None:
        print(
            "evaluate: an eval report names its commit: pass --git-sha (e.g. the output of"
            " `git rev-parse --short HEAD`) or set DELPHI_VERSION",
            file=sys.stderr,
        )
        return 2
    today = datetime.now(UTC).date()
    # The profile is in the name, so a `test` run never overwrites an `eval` report.
    name = f"evaluation-{args.profile}-{today.isoformat()}.md"
    out = Path(args.out) if args.out else LLM_EVAL_REPORTS / name
    # Checked before the run, which can take half an hour: the report goes to a temporary file
    # beside it, then replaces it whole, so a failure never leaves a truncated report.
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(prefix=f".{out.name}.", dir=out.parent)
    except OSError as error:
        print(f"evaluate: cannot write the report to {out}: {error}", file=sys.stderr)
        return 2
    os.close(handle)
    pending = Path(temporary)
    try:
        report_path = _run_evaluation(args, git_sha, workers, today, pending)
        os.replace(report_path, out)
    finally:
        pending.unlink(missing_ok=True)
    print(f"evaluate: {args.profile}; report written to {out}")
    return 0


def _run_evaluation(
    args: argparse.Namespace, git_sha: str, workers: int, today: date, pending: Path
) -> Path:
    """The run itself, its report written to ``pending``."""
    kb = load_and_validate(Path(args.kb), CLASSIFIER_NAMES)
    config = load_evaluation_config()
    run, report = evaluate(
        args.profile,
        kb,
        load_generator_config(),
        load_response_models(),
        config,
        seed=config.replay_seed if args.seed is None else args.seed,
        generator_version=load_config().generator_version,
        git_sha=git_sha,
        on=today,
        workers=workers,
    )
    pending.write_text(report, encoding="utf-8")
    held = {name: sum(o.held_at is not None for o in rows) for name, rows in run.outcomes.items()}
    print(f"evaluate: holds per policy {held}")
    return pending


# The schemas whose tables the restore check counts (docs/17).
RESTORE_SCHEMAS = ("delphi", "bank")


def verify_restore_report(settings: Settings) -> dict[str, object]:
    """docs/23 §8 restore drill: is the database at DELPHI_DATABASE_URL a usable restore? It is
    if its migrations are at this build's head, exactly one KB version is ACTIVE, the audit chain
    verifies end to end, and it has users. Also counts every table's rows, for the drill report."""
    engine = make_engine(settings.database_url, application_name="delphi-verify-restore")
    try:
        with make_session_factory(engine)() as session:
            conn = session.connection()
            names = conn.execute(
                text(
                    "SELECT table_schema || '.' || table_name FROM information_schema.tables"
                    " WHERE table_schema = ANY(:schemas) AND table_type = 'BASE TABLE'"
                    " ORDER BY 1"
                ),
                {"schemas": list(RESTORE_SCHEMAS)},
            ).scalars()
            # The names come from the catalog, not from input; quoted as identifiers anyway.
            counts = {
                name: int(
                    conn.execute(
                        text(
                            "SELECT count(*) FROM {}.{}".format(  # nosec B608
                                *(f'"{p}"' for p in name.split("."))
                            )
                        )
                    ).scalar_one()
                )
                for name in names
            }
            revision = current_revision(conn)
            active = conn.execute(
                text("SELECT count(*) FROM delphi.kb_versions WHERE status = 'ACTIVE'")
            ).scalar_one()
            chain = audit_verify(session)
    finally:
        engine.dispose()
    head = migration_head(settings.migrations_dir)
    checks = {
        "migrations_at_head": revision is not None and revision == head,
        "one_active_kb": active == 1,
        "audit_chain_verifies": chain.ok,
        "has_users": counts.get("delphi.users", 0) > 0,
    }
    return {
        "ok": all(checks.values()),
        "checks": checks,
        "revision": revision,
        "head": head,
        "audit_entries_checked": chain.checked,
        "audit_first_bad_id": chain.first_bad_id,
        "row_counts": counts,
    }


def _verify_restore(settings: Settings) -> int:
    report = verify_restore_report(settings)
    # One JSON line, like the log lines around it on stdout.
    print(json.dumps({"event": "verify_restore.report", **report}, sort_keys=True))
    return 0 if report["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="delphi")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("api", help="serve the HTTP API").set_defaults(func=_with_settings(_api))
    sub.add_parser("worker", help="run the job worker").set_defaults(func=_with_settings(_worker))
    sub.add_parser("migrate", help="apply database migrations (alembic upgrade head)").set_defaults(
        func=_with_settings(_migrate)
    )
    seed = sub.add_parser("seed", help="queue dataset generation for the worker (docs/23 §4)")
    seed.add_argument("--profile", default="demo", choices=PROFILES)
    seed.add_argument("--seed", type=int, help="default: the profile's seed")
    seed.add_argument(
        "--personas",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="default: on for the profiles personas.yaml lists (demo)",
    )
    seed.add_argument(
        "--if-empty", action="store_true", help="do nothing if a dataset is already there"
    )
    seed.set_defaults(func=lambda args: _with_settings(lambda s: _seed(s, args))(args))

    llm_eval = sub.add_parser(
        "llm-eval", help="evaluate the LLM path against the real model (docs/15 §8; costs money)"
    )
    llm_eval.add_argument("--cases", default=str(CASES_FILE), help="the eval cases (JSONL)")
    llm_eval.add_argument("--out", help="default: docs/reports/llm-eval-<date>.md")
    llm_eval.set_defaults(func=_llm_eval)

    evaluation = sub.add_parser(
        "evaluate", help="run the evaluation in memory and write its report (docs/22)"
    )
    evaluation.add_argument("--profile", default="test", choices=EVAL_PROFILES)
    evaluation.add_argument(
        "--seed", type=int, help="the replay's seed (default: evaluation/config.yaml)"
    )
    evaluation.add_argument(
        "--workers",
        type=int,
        help="replay worker processes (default: DELPHI_EVAL_WORKERS, else 4; 1 uses the least"
        " memory)",
    )
    evaluation.add_argument(
        "--kb", default=str(_REPO_KB_DIR), help="KB v1 directory (default: kb/)"
    )
    evaluation.add_argument(
        "--git-sha", help="for the report (default: DELPHI_VERSION; required for eval)"
    )
    evaluation.add_argument("--out", help="default: docs/reports/evaluation-<profile>-<date>.md")
    evaluation.set_defaults(func=_evaluate)

    sub.add_parser(
        "verify-restore",
        help="check that the database at DELPHI_DATABASE_URL is a usable restore (docs/23 §8)",
    ).set_defaults(func=_with_settings(_verify_restore))
    openapi = sub.add_parser("openapi", help="write the OpenAPI contract (docs/16)")
    openapi.add_argument("--out", default=str(OPENAPI_FILE), help="default: backend/openapi.json")
    openapi.add_argument(
        "--check", action="store_true", help="fail if the file differs instead of writing it"
    )
    openapi.set_defaults(func=_openapi)

    kb = sub.add_parser("kb", help="knowledge base tools").add_subparsers(
        dest="kb_command", required=True
    )
    validate = kb.add_parser("validate", help="validate a KB YAML tree (docs/07 §3)")
    validate.add_argument("path", nargs="?", default="kb")
    validate.set_defaults(func=_kb_validate)

    sim = sub.add_parser("sim", help="simulator tools").add_subparsers(
        dest="sim_command", required=True
    )
    frz = sim.add_parser(
        "freeze-response-models", help="regenerate the frozen response models (docs/14 §5.2)"
    )
    frz.add_argument("--kb", default=str(_REPO_KB_DIR), help="KB v1 directory (default: kb/)")
    frz.add_argument("--out", default=str(GENERATED_FILE))
    frz.add_argument("--check", action="store_true", help="fail if the file differs")
    frz.set_defaults(func=_freeze_response_models)
    stats = sim.add_parser("stats", help="generate a profile and print its stats (docs/25 M2)")
    stats.add_argument("--profile", default="test", choices=("test", "demo", "eval"))
    stats.add_argument("--kb", default=str(_REPO_KB_DIR), help="KB v1 directory (default: kb/)")
    stats.set_defaults(func=_sim_stats)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
