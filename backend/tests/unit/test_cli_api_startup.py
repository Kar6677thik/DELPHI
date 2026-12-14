"""``delphi api``'s startup order (#285, #431 review): the metrics port is bound before the
Guardian pool's first worker starts, so a port in use starts no worker and frees the slot."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from delphi import cli
from delphi.platform.settings import Settings


def test_a_metrics_port_in_use_starts_no_worker_and_frees_the_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class Begin:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *_: object) -> None:
            return None

    platform = SimpleNamespace(
        clock=None,
        sessions=SimpleNamespace(begin=Begin),
        close=lambda: calls.append("close"),
    )
    slot = cli.GuardianSlot(
        live=None,  # type: ignore[arg-type]
        free=lambda: calls.append("free"),
        ready_checks={},
        start_pool=lambda: calls.append("start_pool"),
    )

    def port_in_use(_port: int) -> Any:
        raise OSError("address already in use")

    monkeypatch.setattr(cli, "build_platform", lambda *_a, **_k: platform)
    monkeypatch.setattr(cli, "EventHub", lambda *_a, **_k: SimpleNamespace(subscriber_count=0))
    monkeypatch.setattr(cli, "live_guardian_for", lambda _p: slot)
    monkeypatch.setattr(cli, "ensure_bootstrap_admin", lambda *_a, **_k: None)
    monkeypatch.setattr(cli, "metrics_server", port_in_use)
    # Not the process-wide gauge: setting its function would leak into the metrics tests.
    monkeypatch.setattr(cli, "SSE_CLIENTS", SimpleNamespace(set_function=lambda _f: None))
    settings = Settings(database_url="postgresql+psycopg://u:p@localhost:5432/db")
    with pytest.raises(OSError):
        cli._api(settings)
    assert calls == ["free", "close"]
