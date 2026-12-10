"""The api's Guardian runner slot (#95): built from the real parts at start-up, and the app's
lifespan resumes the sessions a restart interrupted (FR-GDN-14) before it serves."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from delphi.api.app import create_app
from delphi.cli import live_guardian_for
from delphi.guardian.api import LiveGuardian
from delphi.guardian.steps import PoolSteps, ThreadSteps
from delphi.guardian.story_prior import StoryPrior
from delphi.kb.loader import load_and_validate
from delphi.kb.model import KnowledgeBase
from delphi.platform.clock import SystemClock
from delphi.platform.db import make_session_factory
from delphi.platform.settings import Settings
from delphi.platform.wiring import Platform
from delphi.probes.registry import CLASSIFIER_NAMES
from delphi.sensing.api import SensingInference

URL = "postgresql://delphi_app:x@localhost:5432/delphi"  # never connected to here
KB_DIR = Path(__file__).resolve().parents[3] / "kb"


def _repo_kb(_platform: Platform) -> KnowledgeBase:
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


def test_the_slot_uses_the_sensing_inference_as_its_prior() -> None:
    slot = live_guardian_for(_platform(), kb_source=_repo_kb)
    live, free_pool = slot.live, slot.free
    try:
        assert isinstance(live, LiveGuardian)
        # A demo story's payment gets its scripted prior; every other, the sensing inference.
        assert isinstance(live.service._prior, StoryPrior)
        assert isinstance(live.service._prior.inner, SensingInference)
        assert set(live.service._fetchers) == {
            "BENEFICIARY_INTEL",
            "COUNTERPARTY_PHONE_RISK",
            "DEVICE_POSTURE",
            "SESSION_BEHAVIOUR",
            "CALL_STATUS",
        }
    finally:
        free_pool()


def test_start_and_plan_stay_on_threads_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # The default, not whatever this machine's environment sets.
    monkeypatch.delenv("DELPHI_GUARDIAN_POOL_WORKERS", raising=False)
    slot = live_guardian_for(_platform(), kb_source=_repo_kb)
    live, free_pool = slot.live, slot.free
    try:
        assert isinstance(live.runner._steps, ThreadSteps)
        assert slot.ready_checks == {}  # nothing to wait for on threads
    finally:
        free_pool()


def test_a_pool_size_moves_start_and_plan_into_worker_processes() -> None:
    """ADR-0016: `DELPHI_GUARDIAN_POOL_WORKERS` > 0. The pool starts its workers on first use,
    so building the slot connects to nothing."""
    slot = live_guardian_for(_platform(guardian_pool_workers=2), kb_source=_repo_kb)
    try:
        assert isinstance(slot.live.runner._steps, PoolSteps)
        assert set(slot.ready_checks) == {"guardian_pool"}  # /ready waits for a worker (#285)
    finally:
        slot.free()


class _Runner:
    def __init__(self) -> None:
        self.resumed = 0
        self.stopped = 0

    async def resume_all(self) -> list[UUID]:
        self.resumed += 1
        return [uuid4()]

    async def shutdown(self) -> None:
        self.stopped += 1


class _Live:
    def __init__(self) -> None:
        self.runner = _Runner()


def test_the_app_resumes_interrupted_sessions_at_start_and_stops_them_at_exit() -> None:
    live: Any = _Live()
    app = create_app(_platform(), guardian_runner=live)
    with TestClient(app):
        assert live.runner.resumed == 1  # before the first request is served
    assert live.runner.stopped == 1
