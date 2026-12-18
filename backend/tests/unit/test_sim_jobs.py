"""The simulator's job wiring (#19): parameters and which handlers the worker gets."""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine

from delphi.chase.candidates import Scored
from delphi.cli import worker_registry
from delphi.guardian.api import WorkerGuardian
from delphi.guardian.store import Runner
from delphi.guardian.story_prior import StoryPrior
from delphi.kb.loader import load_and_validate
from delphi.kb.model import KnowledgeBase
from delphi.platform.clock import SystemClock
from delphi.platform.db import make_session_factory
from delphi.platform.jobs import JobType
from delphi.platform.scheduler import SCHEDULE
from delphi.platform.settings import Settings, SettingsError
from delphi.platform.wiring import Platform
from delphi.probes.registry import CLASSIFIER_NAMES
from delphi.sensing.api import SensingInference
from delphi.sim.background import submit_orphans
from delphi.sim.generator_config import load_generator_config
from delphi.sim.jobs import DatasetParams

URL = "postgresql://delphi_app:x@localhost:5432/delphi"  # never connected to here
KB_DIR = Path(__file__).resolve().parents[3] / "kb"


def _repo_kb() -> KnowledgeBase:
    # The worker reads the ACTIVE KB from the database; with no database here, use KB v1.
    return load_and_validate(KB_DIR, CLASSIFIER_NAMES)


def _platform(**settings: Any) -> Platform:
    engine = create_engine("postgresql+psycopg://")
    return Platform(
        settings=Settings(database_url=URL, **settings),
        engine=engine,
        sessions=make_session_factory(engine),
        clock=SystemClock(),
        started_at=SystemClock().now(),
        migration_head=None,
    )


def test_the_worker_registers_generate_dataset_only_with_its_sim_pool() -> None:
    parts = worker_registry(_platform())
    assert parts.sim_engine is None and JobType.GENERATE_DATASET not in parts.registry.handlers
    assert JobType.TRAIN_SENSING in parts.registry.handlers  # sensing needs no sim pool (#88)
    assert parts.guardian is None and JobType.DEMO_STORY not in parts.registry.handlers
    parts.close()
    parts = worker_registry(
        _platform(sim_database_url=URL.replace("app", "sim")), kb_source=lambda _: _repo_kb()
    )
    try:
        assert JobType.GENERATE_DATASET in parts.registry.handlers
        assert JobType.RETENTION_SWEEP in parts.registry.handlers  # the platform's are kept
        # the WORKER Guardian runner, with the sensing prior, and the story runner (#95, #101)
        assert isinstance(parts.guardian, WorkerGuardian)
        prior = parts.guardian.runner._service._prior
        assert isinstance(prior, StoryPrior)  # a story's scripted prior, else the sensing one
        assert isinstance(prior.inner, SensingInference)
        assert parts.guardian.runner._runner is Runner.WORKER
        assert JobType.DEMO_STORY in parts.registry.handlers
        # CHASE_RETRACE re-traces with the api's scored source (#112), not unscored candidates.
        assert isinstance(parts.registry.handlers[JobType.CHASE_RETRACE].candidates, Scored)
        # No background payments without the simulation, so no orphans to submit (#385).
        assert parts.submit_orphans is None
    finally:
        assert parts.sim_engine is not None
        parts.close()  # never started: closing is still safe


def test_every_scheduled_job_has_a_handler() -> None:
    """#513: the scheduler skips a type without a handler, and nothing reports it. Only the
    simulator's jobs may be missing, in a worker without the simulator."""
    simulated = {JobType.SIM_TICK, JobType.LABEL_DELIVERY, JobType.BACKGROUND_PRUNE}
    scheduled = {r.job_type for r in SCHEDULE}
    parts = worker_registry(_platform())
    try:
        assert scheduled - parts.registry.handlers.keys() == simulated
    finally:
        parts.close()
    parts = worker_registry(
        _platform(sim_database_url=URL.replace("app", "sim"), simulation_enabled=True),
        kb_source=lambda _: _repo_kb(),
    )
    try:
        assert scheduled <= parts.registry.handlers.keys()
    finally:
        parts.close()


def test_a_simulating_worker_submits_orphaned_background_payments() -> None:
    """#385: with the background payments comes the start-up submit of the ones a tick left
    without a session, bounded by the settings."""
    parts = worker_registry(
        _platform(
            sim_database_url=URL.replace("app", "sim"),
            simulation_enabled=True,
            sim_orphan_submit_batch=7,
            sim_orphan_submit_max=11,
        ),
        kb_source=lambda _: _repo_kb(),
    )
    try:
        orphans = parts.submit_orphans
        assert isinstance(orphans, partial) and orphans.func is submit_orphans
        assert orphans.args == (parts.sim_engine, parts.guardian.submit)  # type: ignore[union-attr]
        assert orphans.keywords == {"batch": 7, "limit": 11}
    finally:
        parts.close()


def test_a_worker_that_should_simulate_needs_the_sim_pool() -> None:
    """The api accepts simulated calls on DELPHI_SIMULATION_ENABLED; a worker with the flag but
    no sim pool would leave them queued for ever, so it refuses to start (#196 review)."""
    with pytest.raises(SettingsError, match="DELPHI_SIM_DATABASE_URL"):
        worker_registry(_platform(simulation_enabled=True))


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"profile": "demo"}, DatasetParams("demo")),
        ({"profile": "test", "seed": 7, "personas": True}, DatasetParams("test", 7, True)),
    ],
)
def test_dataset_params(params: dict[str, Any], expected: DatasetParams) -> None:
    assert DatasetParams.of(params, load_generator_config()) == expected


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"profile": "huge"}, "unknown profile"),
        ({}, "unknown profile"),
        ({"profile": "test", "seed": -1}, "seed must be"),
        ({"profile": "test", "seed": True}, "seed must be"),
        ({"profile": "test", "personas": "yes"}, "personas must be"),
    ],
)
def test_bad_dataset_params(params: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        DatasetParams.of(params, load_generator_config())


def test_a_seed_replaces_only_its_profiles() -> None:
    config = load_generator_config()
    seeded = DatasetParams("test", seed=42).config(config)
    assert seeded.profiles["test"].seed == 42
    assert seeded.profiles["demo"] == config.profiles["demo"]
    assert DatasetParams("test").config(config) is config
