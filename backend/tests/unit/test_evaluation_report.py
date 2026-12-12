"""The evaluation report and its target statements (docs/22 §5–6, #124 part 3)."""

from __future__ import annotations

import math
from datetime import date

import pytest

from delphi.evaluation.config import load_evaluation_config
from delphi.evaluation.metrics import Estimate
from delphi.evaluation.report import (
    NO_DD_PACK,
    Kind,
    Reproducibility,
    Verdict,
    assess_targets,
    cell,
    fmt,
    render_report,
)

TARGETS = load_evaluation_config().targets
REPRO = Reproducibility("ds-1", "16", {"eval": 7, "bootstrap": 7}, "v1", "abc123", "deadbeef")


def e(value: float | None, low: float | None = None, high: float | None = None) -> Estimate:
    return Estimate(value, value if low is None else low, value if high is None else high)


def results(**delphi: Estimate) -> dict[str, dict[str, Estimate]]:
    base = {
        "B1": {
            "genuine_hold_rate": e(0.04),
            "fraud_prevented_paise": e(1_000_000),
            "hold_resolution_minutes_median": e(600.0),
            "label_coverage_held": e(0.25),
            "coercion_catch_rate": e(0.1),
        },
        "B2": {"coercion_catch_rate": e(0.2), "genuine_hold_rate": e(0.03)},
        "DELPHI": {
            "genuine_hold_rate": e(0.01),
            "fraud_prevented_paise": e(1_500_000),
            "hold_resolution_minutes_median": e(20.0),
            "label_coverage_held": e(0.9),
            "coercion_catch_rate": e(0.6),
            "dd_pack_completeness": e(1.0),
            "info_yield_bits[CALLER_CHECK]": e(0.4, 0.3, 0.5),
        },
    }
    base["DELPHI"].update(delphi)
    return base


def verdicts(r: dict[str, dict[str, Estimate]]) -> dict[str, Verdict]:
    return {t.target: t.verdict for t in assess_targets(r, TARGETS)}


def test_every_target_met_except_the_unmeasured_golden_hour() -> None:
    assert verdicts(results()) == {
        "Genuine-hold rate": Verdict.MET,
        "Coercion catch rate": Verdict.MET,
        "Median hold resolution time": Verdict.MET,
        "Label coverage (held)": Verdict.MET,
        "Golden-hour recovery ratio": Verdict.NOT_MEASURED,
        "Due-diligence completeness": Verdict.MET,
    }


@pytest.mark.parametrize(
    ("change", "target"),
    [
        ({"genuine_hold_rate": e(0.03)}, "Genuine-hold rate"),  # only 25% lower
        ({"fraud_prevented_paise": e(900_000)}, "Genuine-hold rate"),  # holds less, stops less
        ({"coercion_catch_rate": e(0.3)}, "Coercion catch rate"),  # 1.5× B2
        ({"hold_resolution_minutes_median": e(61.0)}, "Median hold resolution time"),
        ({"hold_resolution_minutes_median": e(math.inf)}, "Median hold resolution time"),
        ({"label_coverage_held": e(0.79)}, "Label coverage (held)"),
        ({"dd_pack_completeness": e(0.99)}, "Due-diligence completeness"),
    ],
)
def test_a_missed_target_says_so(change: dict[str, Estimate], target: str) -> None:
    assessed = {t.target: t for t in assess_targets(results(**change), TARGETS)}
    assert assessed[target].verdict is Verdict.MISSED
    assert assessed[target].statement.startswith("Missed:")


def test_the_missed_genuine_hold_statement_names_each_failing_part() -> None:
    r = results(genuine_hold_rate=e(0.03), fraud_prevented_paise=e(900_000))
    statement = {t.target: t.statement for t in assess_targets(r, TARGETS)}["Genuine-hold rate"]
    assert "not 50% lower" in statement and "prevents less fraud than B1" in statement


def test_an_undefined_metric_is_not_measured_never_met() -> None:
    r = results(coercion_catch_rate=e(None))
    assessed = {t.target: t for t in assess_targets(r, TARGETS)}
    assert assessed["Coercion catch rate"].verdict is Verdict.NOT_MEASURED
    assert "DELPHI coercion_catch_rate" in assessed["Coercion catch rate"].statement


def test_a_ci_across_the_threshold_is_called_inconclusive() -> None:
    r = results(label_coverage_held=e(0.82, 0.74, 0.88))
    label = {t.target: t for t in assess_targets(r, TARGETS)}["Label coverage (held)"]
    assert label.verdict is Verdict.MET and "not conclusive" in label.statement


def test_b1_never_resolving_makes_any_finite_delphi_median_a_win() -> None:
    r = results()
    r["B1"]["hold_resolution_minutes_median"] = e(math.inf)
    median = {t.target: t for t in assess_targets(r, TARGETS)}["Median hold resolution time"]
    assert median.verdict is Verdict.MET
    assert "any finite median meets this target" in median.statement  # #329 review: vacuous


def test_a_win_whose_cis_do_not_separate_from_the_baseline_is_inconclusive() -> None:
    """#329 review: a relative target met on the point estimates, but not at the ends of the
    two CIs, says it is not conclusive; one that holds at the ends does not."""
    r = results(genuine_hold_rate=e(0.01, 0.005, 0.025))
    r["B1"]["genuine_hold_rate"] = e(0.04, 0.03, 0.05)  # 0.025 > 50% of 0.03
    held = {t.target: t for t in assess_targets(r, TARGETS)}["Genuine-hold rate"]
    assert held.verdict is Verdict.MET and "do not separate" in held.statement
    clear = {t.target: t for t in assess_targets(results(), TARGETS)}
    assert all("do not separate" not in t.statement for t in clear.values())


def test_due_diligence_without_packs_says_why() -> None:
    """#329 review: the replay builds no DD packs, so the target is not measured, with a
    reason, and the report lists it among the unmeasured metrics."""
    assessed = {t.target: t for t in assess_targets(results(dd_pack_completeness=e(None)), TARGETS)}
    dd = assessed["Due-diligence completeness"]
    assert dd.verdict is Verdict.NOT_MEASURED and "no DD pack" in dd.statement


@pytest.mark.parametrize(("completeness", "listed"), [(None, True), (1.0, False)])
def test_the_dd_pack_is_listed_as_unmeasured_only_when_it_is(
    completeness: float | None, listed: bool
) -> None:
    """#329 review: the "no DD pack" line is there only when the run left the metric
    undefined; a run that measures it does not say it could not."""
    r = results(dd_pack_completeness=e(completeness))
    text = render_report(r, targets=TARGETS, reproducibility=REPRO, on=date(2026, 11, 22))
    assert (f"- {NO_DD_PACK[0]}: {NO_DD_PACK[1]}." in text) is listed


def test_a_hold_rate_win_needs_the_fraud_prevented_at_the_ci_ends_too() -> None:
    """#329 review (CodeRabbit's example): fewer genuine holds at the CI ends, but DELPHI's
    lower fraud-prevented end is below B1's upper end, so the win is not conclusive."""
    r = results(fraud_prevented_paise=e(1_500_000, 500_000, 2_000_000))
    r["B1"]["fraud_prevented_paise"] = e(1_000_000, 900_000, 1_100_000)
    held = {t.target: t for t in assess_targets(r, TARGETS)}["Genuine-hold rate"]
    assert held.verdict is Verdict.MET and "do not separate" in held.statement


def test_formatting() -> None:
    assert fmt(1_234_500, Kind.RUPEES) == "₹12,345"
    assert fmt(0.1234, Kind.SHARE) == "12.3%"
    assert fmt(math.inf, Kind.MINUTES) == "∞"
    assert fmt(None, Kind.NUMBER) == "n/a"
    assert cell(e(0.5, 0.4, 0.6), Kind.SHARE) == "50.0% [40.0%, 60.0%]"
    assert cell(Estimate(0.5, None, None), Kind.SHARE) == "50.0%"


def test_the_report_has_every_section() -> None:
    r = results()
    r["DELPHI-myopic"] = {"genuine_hold_rate": e(0.02)}
    text = render_report(r, targets=TARGETS, reproducibility=REPRO, on=date(2026, 11, 22))
    for heading in (
        "# Evaluation report, 2026-11-22",
        "## Results",
        "### Ablations",
        "### Information yield per probe (DELPHI)",
        "## Pre-registered targets (docs/22 §5)",
        "## Caveats",
        "## Reproducibility",
    ):
        assert heading in text
    assert "| Metric | B1 | B2 | DELPHI |" in text
    assert "| CALLER_CHECK | 0.4 [0.3, 0.5] |" in text
    assert "Golden-hour recovery ratio | ≥ 2× the manual baseline | Not measured" in text
    assert "- Seeds: bootstrap 7, eval 7" in text and "`deadbeef`" in text
    assert "DELPHI-no-active" not in text  # an ablation that was not run is left out


GOLDEN = "Golden-hour recovery ratio"


def chased(chase: Estimate, manual: Estimate) -> dict[str, dict[str, Estimate]]:
    return results(golden_hour_recovery_ratio=chase, golden_hour_recovery_ratio_manual=manual)


def golden(r: dict[str, dict[str, Estimate]]) -> tuple[Verdict, str]:
    [t] = [t for t in assess_targets(r, TARGETS) if t.target == GOLDEN]
    return t.verdict, t.statement


def test_the_golden_hour_target_compares_chase_with_the_manual_baseline() -> None:
    verdict, statement = golden(chased(e(0.30, 0.25, 0.35), e(0.10, 0.08, 0.12)))
    assert verdict is Verdict.MET and "not conclusive" not in statement
    assert "30.0%" in statement and "10.0%" in statement
    verdict, statement = golden(chased(e(0.15), e(0.10)))
    assert verdict is Verdict.MISSED and "below 2× the manual" in statement
    verdict, statement = golden(chased(e(0.30, 0.15, 0.35), e(0.10, 0.08, 0.12)))
    assert verdict is Verdict.MET and "not conclusive" in statement


def test_nothing_recovered_by_either_misses_the_golden_hour_target() -> None:
    assert golden(chased(e(0.0), e(0.0)))[0] is Verdict.MISSED


def test_the_report_shows_the_chase_rows_once_measured() -> None:
    r = chased(e(0.30, 0.25, 0.35), e(0.10, 0.08, 0.12))
    r["DELPHI"]["wrongful_liens"] = e(1234.0)
    r["DELPHI"]["tracing_delay_minutes_median_manual"] = e(math.inf)
    text = render_report(r, targets=TARGETS, reproducibility=REPRO, on=date(2026, 12, 9))
    assert "| Golden-hour recovery ratio (Chase) |" in text
    assert (
        "1,234" in text
        and "| Median tracing delay (manual baseline) | n/a | n/a | ∞ [∞, ∞] |" in text
    )
    assert "did not chase" not in text
    unchased = render_report(
        results(), targets=TARGETS, reproducibility=REPRO, on=date(2026, 12, 9)
    )
    assert "this run did not chase the reported frauds" in unchased


def test_a_run_without_delphi_that_chased_has_no_unchased_notice() -> None:
    """#430 review: a run that selects B1 alone still chases B1's frauds, so its report must
    not say the run did not chase them. DELPHI's golden-hour target stays not measured."""
    r = {"B1": results()["B1"] | {"golden_hour_recovery_ratio": e(0.05)}}
    text = render_report(r, targets=TARGETS, reproducibility=REPRO, on=date(2026, 12, 12))
    assert "did not chase" not in text
    assert golden(r)[0] is Verdict.NOT_MEASURED
