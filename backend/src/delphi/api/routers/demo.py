"""Demo control (docs/16 §2 "Admin and jobs", docs/14 §10, #101): run a demo story, and reset
the demo to the state right after the seed.

`POST /admin/demo/scenarios/{story}/run` queues a `DEMO_STORY` job (202 with the job): the
worker holds the persona manifest (`sim_truth`), which the api never reads. For S1 and S2, in
`autoplay` the worker plays the story on its own Guardian runner; in `interactive` the job's
result is the payment the presenter's mock phone pays with `POST /guardian/sessions`, so the
session runs on this process's runner and the phone answers it. S3 is the same in both modes:
the worker writes the released payments, the ring's onward transfers and the complaint.

`POST /admin/demo/reset` queues a `DEMO_RESET` job, which the worker runs as `delphi_sim`. This
process first drops the LIVE sessions it is driving, which the reset deletes; the worker drops
its own WORKER sessions in the job.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from delphi.api.idempotency import (
    IdempotencyKey,
    RawBody,
    job_key,
    run_idempotent,
    run_idempotent_async,
)
from delphi.api.routers import API_PREFIX
from delphi.api.routers.jobs import JobView
from delphi.api.routers.status import require_initialised
from delphi.api.security import Permission, Principal, require
from delphi.guardian.api import LiveGuardian
from delphi.platform.errors import DelphiError, ProblemCode
from delphi.platform.jobs import get_job
from delphi.platform.wiring import Platform
from delphi.sim.api import (
    PHONE_STORIES,
    RUNNABLE_STORIES,
    StoryMode,
    StoryName,
    request_reset,
    request_story,
)

router = APIRouter(prefix=API_PREFIX, tags=["admin"])
# Declared first, so a caller without the permission gets 403 before any other check.
Driver = Annotated[Principal, Depends(require(Permission.DEMO_DRIVE))]
Admin = Annotated[Principal, Depends(require(Permission.ADMIN))]


class StoryRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: StoryMode


def _ready(request: Request, story: StoryName, mode: StoryMode) -> None:
    """422 for a story that does not run yet; 503 NOT_INITIALISED until the story can run."""
    if story not in RUNNABLE_STORIES:
        raise DelphiError(
            f"Story {story} cannot be run yet: only {', '.join(RUNNABLE_STORIES)} run so far.",
            code=ProblemCode.VALIDATION_FAILED,
        )
    require_initialised(request)
    platform: Platform = request.app.state.platform
    if not platform.settings.simulation_enabled:
        raise DelphiError(
            "The simulation is off (DELPHI_SIMULATION_ENABLED): no worker plays the stories.",
            code=ProblemCode.NOT_INITIALISED,
        )
    if (
        mode == "interactive"
        and story in PHONE_STORIES
        and request.app.state.guardian_runner is None
    ):
        raise DelphiError(
            "The Guardian is not running in this process yet.", code=ProblemCode.NOT_INITIALISED
        )


@router.post("/admin/demo/scenarios/{story}/run", status_code=202, response_model=JobView)
def run_story(
    *,
    driver: Driver,
    story: StoryName,
    body: StoryRunRequest,
    raw: RawBody,
    key: IdempotencyKey,
    request: Request,
) -> JSONResponse:
    """Queue a `DEMO_STORY` job for S1, S2 or S3 (202 with the job). Its result names the
    story's customer and, for S1 and S2, in `autoplay` the payment and its WORKER session, in
    `interactive` the `payment` to pay from the mock phone. For S3, in either mode, it names the
    payments released 10 minutes earlier and the complaint filed now; no chase starts until an
    investigator starts one. 422 for S4 (a later release) or an unknown mode; 409
    INVALID_STATE_TRANSITION while a demo reset is queued or running, and for S3 while an
    earlier S3 run is in flight or its payments are still in the bank (once per seed); 503
    NOT_INITIALISED until the dataset and models are ready, while the simulation is off, or (S1
    and S2 interactive) while this process has no Guardian runner."""
    _ready(request, story, body.mode)
    platform: Platform = request.app.state.platform

    def start(session: Session) -> tuple[int, Any]:
        queued = request_story(
            session,
            platform.clock,
            story=story,
            mode=body.mode,
            idempotency_key=job_key("DEMO_STORY", driver.user_id, key),
            created_by=driver.user_id,
        )
        record = get_job(session, queued.job_id)
        assert record is not None
        return 202, JobView.of(record)

    return run_idempotent(request, raw, driver, key, start)


@router.post("/admin/demo/reset", status_code=202, response_model=JobView)
async def reset_demo(
    *,
    admin: Admin,
    raw: RawBody,
    key: IdempotencyKey,
    request: Request,
) -> JSONResponse:
    """Queue a `DEMO_RESET` job (202 with the job): back to the state right after the seed
    (docs/14 §10). The LIVE sessions this process drives are dropped first. 409
    INVALID_STATE_TRANSITION without a dataset, 409 JOB_ALREADY_RUNNING while a reset is under
    way; 503 NOT_INITIALISED while `DELPHI_SIMULATION_ENABLED` is off."""
    platform: Platform = request.app.state.platform
    if not platform.settings.simulation_enabled:
        raise DelphiError(
            "The simulation is off (DELPHI_SIMULATION_ENABLED): no worker resets the demo.",
            code=ProblemCode.NOT_INITIALISED,
        )
    live: LiveGuardian | None = request.app.state.guardian_runner

    def queue() -> tuple[bool, JobView]:
        with platform.sessions.begin() as session:
            queued = request_reset(
                session,
                platform.clock,
                idempotency_key=job_key("DEMO_RESET", admin.user_id, key),
                created_by=admin.user_id,
            )
            record = get_job(session, queued.job_id)
        assert record is not None
        return queued.created, JobView.of(record)

    async def start() -> tuple[int, Any]:
        created, view = await asyncio.to_thread(queue)
        if created and live is not None:
            await live.abandon()
        return 202, view

    return await run_idempotent_async(request, raw, admin, key, start)
