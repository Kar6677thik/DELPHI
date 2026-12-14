"""One evaluation end to end on the `test` profile (docs/22 §1, #124): every policy is replayed,
its holds worked through the queue (§3), and the report states every target (§5)."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from delphi import cli as cli_module
from delphi.cli import main
from delphi.engine import compile_profile
from delphi.evaluation import pipeline as pipeline_module
from delphi.evaluation.config import load_evaluation_config
from delphi.evaluation.outcomes import Decision, FinalStatus, LabelRecord, PaymentOutcome
from delphi.evaluation.pipeline import (
    CASE,
    Evaluation,
    evaluate,
    evaluate_dataset,
    investigation,
    released,
    settle_to_fixed_point,
)
from delphi.evaluation.queue import DISPOSITION_LABEL, QUEUED_DECISIONS, evidence_keys
from delphi.kb.model import KnowledgeBase
from delphi.sim.dataset import Dataset, generate_dataset
from delphi.sim.generator_config import load_generator_config
from delphi.sim.response_models import load_response_models
from delphi.sim.scenarios import ScenarioType

SEED = 7
POLICIES = {"B1", "B2", "DELPHI", "DELPHI-myopic", "DELPHI-no-active"}


@pytest.fixture(scope="module")
def dataset(kb: KnowledgeBase) -> Dataset:
    return generate_dataset(load_generator_config(), "test", kb=kb)


@pytest.fixture(scope="module")
def run(dataset: Dataset, kb: KnowledgeBase) -> Evaluation:
    return evaluate_dataset(
        dataset,
        kb,
        load_generator_config(),
        load_response_models(),
        load_evaluation_config(),
        seed=SEED,
        workers=1,
    )


def test_every_policy_is_evaluated_on_the_same_stream(run: Evaluation, dataset: Dataset) -> None:
    assert set(run.outcomes) == set(run.results) == POLICIES
    stream = {p.id for p in dataset.history.window.payments}  # type: ignore[union-attr]
    for outcomes in run.outcomes.values():
        assert {o.payment_id for o in outcomes} == stream
    assert sum(o.decision in QUEUED_DECISIONS for o in run.outcomes["DELPHI"]) > 0


def test_every_policy_is_chased(run: Evaluation) -> None:
    """docs/22 §4: the Chase rows, for DELPHI's Chase and the manual baseline, in every policy."""
    for results in run.results.values():
        for suffix in ("", "_manual"):
            assert results[f"wrongful_liens{suffix}"].value is not None
            assert f"golden_hour_recovery_ratio{suffix}" in results
            assert f"tracing_delay_minutes_median{suffix}" in results


def test_a_hold_is_settled_by_its_case_or_stays_held(run: Evaluation) -> None:
    """§3: a finished case executes or declines its payment and gives a disposition label; a
    case the run ends on stays HELD, unresolved, with no label."""
    for name, outcomes in run.outcomes.items():
        labelled = {label.payment_id for label in run.labels[name]}
        disposed = {
            label.payment_id for label in run.labels[name] if label.source == DISPOSITION_LABEL
        }
        for o in outcomes:
            if o.decision not in QUEUED_DECISIONS:
                assert o.held_at is None and o.payment_id not in labelled
            elif o.resolved_at is None:
                assert o.final_status is FinalStatus.HELD and o.payment_id not in labelled
            else:
                assert o.final_status in (FinalStatus.EXECUTED, FinalStatus.DECLINED)
                assert o.held_at is not None and o.resolved_at >= o.held_at
                assert o.payment_id in disposed


def test_the_baselines_work_the_whole_checklist(run: Evaluation, kb: KnowledgeBase) -> None:
    """§3: B1/B2 fetch every evidence item; DELPHI stops when the planner says so."""
    case = compile_profile(kb, CASE)
    checklist = sum(kb.sources[k].expected_minutes or 0.0 for k in evidence_keys(case))
    resolved = [o for o in run.outcomes["B1"] if o.resolved_at is not None]
    assert resolved
    assert all(math.isclose(o.evidence_minutes, checklist) for o in resolved)
    delphi = [o for o in run.outcomes["DELPHI"] if o.resolved_at is not None]
    assert delphi and all(o.evidence_minutes <= checklist for o in delphi)


def test_the_run_is_reproducible(run: Evaluation, dataset: Dataset, kb: KnowledgeBase) -> None:
    again = evaluate_dataset(
        dataset,
        kb,
        load_generator_config(),
        load_response_models(),
        load_evaluation_config(),
        seed=SEED,
        workers=1,
    )
    assert again.outcomes == run.outcomes and again.labels == run.labels


def test_workers_finish_each_policy_as_one_process_does(
    run: Evaluation, dataset: Dataset, kb: KnowledgeBase
) -> None:
    """Each policy's queue and metrics run as soon as its replay ends in a worker (#302), in
    whatever order the replays end: the same outcomes, labels and metrics as in one process.
    Two policies keep it quick: a baseline and a planner-led one."""
    names = ("B1", "DELPHI-myopic")
    two = evaluate_dataset(
        dataset,
        kb,
        load_generator_config(),
        load_response_models(),
        load_evaluation_config(),
        seed=SEED,
        workers=2,
        names=names,
    )
    assert set(two.outcomes) == set(names)
    for name in names:
        assert two.outcomes[name] == run.outcomes[name]
        assert two.labels[name] == run.labels[name]
        assert two.results[name] == run.results[name]


def test_the_report_states_every_target(kb: KnowledgeBase) -> None:
    _, report = evaluate(
        "test",
        kb,
        load_generator_config(),
        load_response_models(),
        load_evaluation_config(),
        seed=SEED,
        generator_version=17,
        git_sha="abc1234",
        on=date(2026, 11, 29),
        workers=1,
    )
    assert report.startswith("# Evaluation report, 2026-11-29")
    for heading in ("## Results", "### Ablations", "## Pre-registered targets", "## Caveats"):
        assert heading in report
    assert "| Metric | B1 | B2 | DELPHI |" in report
    assert "Code: `abc1234`" in report and "(generator 17)" in report


def test_the_cli_writes_the_report(tmp_path: Path) -> None:
    out = tmp_path / "evaluation.md"
    assert main(["evaluate", "--profile", "test", "--workers", "1", "--out", str(out)]) == 0
    assert out.read_text(encoding="utf-8").startswith("# Evaluation report, ")


def test_an_eval_report_must_name_its_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#329 review: an `eval` report is committed, so without --git-sha or DELPHI_VERSION the
    run is refused before it starts (nothing is generated, nothing written)."""
    monkeypatch.delenv("DELPHI_VERSION", raising=False)
    out = tmp_path / "evaluation.md"
    assert main(["evaluate", "--profile", "eval", "--out", str(out)]) == 2
    assert "--git-sha" in capsys.readouterr().err
    assert not out.exists()


def test_the_myopic_ablation_plans_at_depth_one_in_the_investigation_too(
    kb: KnowledgeBase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#329 review: DELPHI-myopic's case work plans at depth 1 too; DELPHI keeps the KB's."""
    case = compile_profile(kb, CASE)
    depths: dict[str, int] = {}

    def recording(profile: Any, *args: Any, **kw: Any) -> Any:
        depths[current] = profile.lookahead_depth
        return lambda item: None

    monkeypatch.setattr(pipeline_module, "navigator", recording)
    config = load_evaluation_config()
    for current in ("DELPHI", "DELPHI-myopic"):
        investigation(current, case, kb, lambda p, k: "", config, seed=7)
    assert depths == {"DELPHI": case.lookahead_depth, "DELPHI-myopic": 1}
    assert case.lookahead_depth > 1


def test_a_bad_worker_count_fails_only_the_evaluation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#329 review: DELPHI_EVAL_WORKERS is read by `evaluate` itself, so a bad value does not
    break building the parser for every other command."""
    monkeypatch.setenv("DELPHI_EVAL_WORKERS", "four")
    assert main(["kb", "validate", str(Path(__file__).resolve().parents[3] / "kb")]) == 0
    out = tmp_path / "evaluation.md"
    assert main(["evaluate", "--profile", "test", "--out", str(out)]) == 2
    assert "DELPHI_EVAL_WORKERS" in capsys.readouterr().err and not out.exists()


def test_an_unwritable_report_destination_fails_before_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#330: the destination is checked first, so a long run never fails at its very end."""
    ran: list[bool] = []
    monkeypatch.setattr(cli_module, "evaluate", lambda *a, **kw: ran.append(True))
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("", encoding="utf-8")
    out = blocker / "evaluation.md"  # its parent is a file
    assert main(["evaluate", "--profile", "test", "--workers", "1", "--out", str(out)]) == 2
    assert "cannot write the report" in capsys.readouterr().err
    assert ran == []


def test_a_failed_run_leaves_the_earlier_report_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#330: the report replaces the old one only once it is written in full."""

    def failing(*args: Any, **kw: Any) -> Any:
        raise RuntimeError("interrupted")

    monkeypatch.setattr(cli_module, "evaluate", failing)
    out = tmp_path / "reports" / "evaluation.md"
    out.parent.mkdir()
    out.write_text("# The earlier report", encoding="utf-8")
    with pytest.raises(RuntimeError):
        main(["evaluate", "--profile", "test", "--workers", "1", "--out", str(out)])
    assert out.read_text(encoding="utf-8") == "# The earlier report"
    assert [p.name for p in out.parent.iterdir()] == ["evaluation.md"]  # no temporary left


def _held_outcome(n: int, resolved: datetime | None) -> PaymentOutcome:
    at = datetime(2026, 7, 1, tzinfo=UTC)
    return PaymentOutcome(
        payment_id=UUID(int=n),
        customer_id=UUID(int=100 + n),
        vulnerable=False,
        amount_paise=1000,
        scenario=ScenarioType.GENUINE_ROUTINE,
        otp_would_pass=True,
        decision=Decision.HOLD_FOR_REVIEW,
        decided_at=at,
        final_status=FinalStatus.EXECUTED if resolved else FinalStatus.HELD,
        held_at=at,
        resolved_at=resolved,
    )


class _Passes:
    """A fake queue and replay: pass ``k`` releases the holds ``releases[k]`` (by payment
    number), each an hour in; the replays seen are kept."""

    def __init__(self, releases: list[set[int]]) -> None:
        self.releases = releases
        self.passes = 0
        self.replayed: list[dict[UUID, datetime]] = []

    def settle(self, name: str, outcomes: Any) -> tuple[list[PaymentOutcome], list[LabelRecord]]:
        out = self.releases[min(self.passes, len(self.releases) - 1)]
        self.passes += 1
        hour = datetime(2026, 7, 1, 1, tzinfo=UTC)
        return [_held_outcome(n, hour if n in out else None) for n in range(3)], []

    def again(self, releases: Any) -> tuple[PaymentOutcome, ...]:
        self.replayed.append(dict(releases))
        return ()


def test_a_policy_that_reads_no_money_settles_once() -> None:
    fake = _Passes([{0}])
    done, _ = settle_to_fixed_point("B2", (), fake.settle, None, max_passes=5)
    assert fake.passes == 1 and released(done).keys() == {UUID(int=0)}


def test_a_policy_that_reads_money_is_replayed_until_its_releases_stop_changing() -> None:
    """docs/22 §3, #124: replayed with releases R, its queue must release R."""
    fake = _Passes([{0}, {0, 1}, {0, 1}])
    done, _ = settle_to_fixed_point("B1", (), fake.settle, fake.again, max_passes=5)
    assert [set(r) for r in fake.replayed] == [{UUID(int=0)}, {UUID(int=0), UUID(int=1)}]
    assert released(done) == fake.replayed[-1]
    assert fake.passes == 3


def test_a_policy_with_no_release_is_not_replayed() -> None:
    fake = _Passes([set()])
    settle_to_fixed_point("B1", (), fake.settle, fake.again, max_passes=5)
    assert fake.replayed == [] and fake.passes == 1


def test_releases_that_never_settle_fail_the_run() -> None:
    fake = _Passes([{0}, {1}, {0}, {1}])
    with pytest.raises(RuntimeError, match="still changed after 3 replays"):
        settle_to_fixed_point("B1", (), fake.settle, fake.again, max_passes=3)
    assert len(fake.replayed) == 2
