"""Prometheus metrics (docs/20 §2) and the cluster-internal listener on ``metrics_port``.

Both processes serve ``GET /metrics`` on port 9000, which is never routed publicly (FR-DEP-04).
The worker serves its ``GET /health`` from the same listener (docs/20 §3).

Labels stay bounded: route templates, job types, status names. Never ids.
This module defines every metric; the module each one measures records it, in the process that
serves it: a metric set in a Guardian pool worker (ADR-0016) would never be scraped (#526).
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from prometheus_client import REGISTRY, Counter, Gauge, Histogram
from prometheus_client.exposition import CONTENT_TYPE_PLAIN_0_0_4, generate_latest

# Seconds. Jobs range from a sub-second sweep to a dataset generation of several minutes.
_JOB_BUCKETS = (0.1, 0.5, 1.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1800.0)
# Around NFR-03's 50 ms planner limit, and the passive phase's 300 ms adapter timeout (docs/08 §2).
_PLANNER_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0)
_PASSIVE_BUCKETS = (0.025, 0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 1.0, 2.5, 5.0)

HTTP_REQUESTS = Counter(
    "delphi_http_requests",
    "HTTP requests served by the api.",
    ["method", "route", "status_class"],
)
HTTP_REQUEST_DURATION = Histogram(
    "delphi_http_request_duration_seconds",
    "Time to serve an HTTP request (an SSE stream counts its whole connection).",
    ["route"],
)
JOBS = Counter(
    "delphi_jobs",
    "Job attempts finished by the worker, by outcome: SUCCEEDED, RETRY (failed, queued again),"
    " FAILED (no attempts left) or LOST (the lease was taken over).",
    ["type", "status"],
)
JOB_DURATION = Histogram(
    "delphi_job_duration_seconds",
    "Time a job handler ran, per attempt.",
    ["type"],
    buckets=_JOB_BUCKETS,
)
JOBS_QUEUED = Gauge(
    "delphi_jobs_queued",
    "Jobs waiting in the queue (status QUEUED), sampled by the worker's scheduler loop.",
    ["type"],
)
SSE_CLIENTS = Gauge("delphi_sse_clients", "Open live-event (SSE) connections to this api.")
PROBE_YIELD_DEGRADED = Gauge(
    "delphi_probe_yield_degraded",
    "1 while a source's probe yield is degraded today (docs/12 §5), else 0. Set by the worker's"
    " PROBE_YIELD_DAILY job from the daily rows it wrote.",
    ["source_key"],
)
GUARDIAN_SESSIONS = Counter(
    "delphi_guardian_sessions",
    "Guardian sessions that ended, by decision (NONE for a cancelled one) and terminal reason.",
    ["decision", "terminal_reason"],
)
GUARDIAN_PLANNER = Histogram(
    "delphi_guardian_planner_seconds",
    "Time the engine's planner took for one planning step (NFR-03).",
    buckets=_PLANNER_BUCKETS,
)
GUARDIAN_PASSIVE_PHASE = Histogram(
    "delphi_guardian_passive_phase_seconds",
    "Time of one session's passive phase: claim, probes in parallel, and apply.",
    buckets=_PASSIVE_BUCKETS,
)
PROBE_RUNS = Counter(
    "delphi_probe_runs",
    "Probe runs by final status, counted when their session ends.",
    ["probe_key", "status"],
)
CASES_OPEN = Gauge(
    "delphi_cases_open", "Cases not disposed, sampled by the worker.", ["type", "protocol"]
)
CASE_SLA_BREACHED = Gauge(
    "delphi_case_sla_breached", "Open cases past their SLA, sampled by the worker.", ["type"]
)
LLM_CALLS = Counter(
    "delphi_llm_calls",
    "LLM calls recorded, the template's included.",
    ["purpose", "status", "provider"],
)
LLM_TOKENS = Counter(
    "delphi_llm_tokens", "Tokens of the model's calls: input or output.", ["direction"]
)
KB_ACTIVE_VERSION = Gauge(
    "delphi_kb_active_version",
    "Id of the ACTIVE KB version, sampled by the worker. 0: none is ACTIVE. NaN: not sampled"
    " (always so in the api).",
)
KB_ACTIVE_VERSION.set(math.nan)  # not the default 0, which would say that none is ACTIVE


def status_class(code: int) -> str:
    return f"{code // 100}xx"


# (status code, JSON body) for GET /health, or None when the process serves no /health here.
HealthCheck = Callable[[], tuple[int, dict[str, Any]]]


def metrics_server(port: int, health: HealthCheck | None = None) -> ThreadingHTTPServer:
    """A small HTTP listener: ``GET /metrics`` and, with ``health``, ``GET /health``.
    The caller runs ``serve_forever`` in a thread and calls ``shutdown`` on exit."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/metrics":
                # The classic text format: every Prometheus-compatible scraper reads it.
                self._reply(200, CONTENT_TYPE_PLAIN_0_0_4, generate_latest(REGISTRY))
            elif self.path == "/health" and health is not None:
                code, body = health()
                self._reply(code, "application/json", json.dumps(body).encode())
            else:
                self.send_error(404)

        def _reply(self, code: int, content_type: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:  # probes and scrapes: no log noise
            return

    return ThreadingHTTPServer(("0.0.0.0", port), Handler)  # nosec B104: inside the pod only
