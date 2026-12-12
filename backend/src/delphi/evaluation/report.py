"""The evaluation report (docs/22 §5–6): results tables, an honest statement for every
pre-registered target, the caveats, and the reproducibility block, as markdown for
``docs/reports/evaluation-<date>.md``.

Every target gets a statement, met or not (docs/22 §5). Verdicts compare point estimates. Where
a single-policy target's 95% CI crosses its threshold, the statement says so. A target whose
metric this run cannot compute says "not measured", never "met".
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from delphi.evaluation.config import TargetsConfig
from delphi.evaluation.metrics import INFO_YIELD, Estimate

B1, B2, DELPHI = "B1", "B2", "DELPHI"
HEADLINE = (B1, B2, DELPHI)
ABLATIONS = ("DELPHI-myopic", "DELPHI-no-active")
_PAISE_PER_RUPEE = 100
_PERCENT = 100

Results = Mapping[str, Mapping[str, Estimate]]  # policy → metric → estimate


class Kind(StrEnum):
    RUPEES = "RUPEES"  # the metric is in paise; shown in ₹
    SHARE = "SHARE"  # shown as a percentage
    MINUTES = "MINUTES"
    NUMBER = "NUMBER"
    COUNT = "COUNT"


# docs/22 §4, in its order: (metric, row label, how it is shown)
ROWS: tuple[tuple[str, str, Kind], ...] = (
    ("fraud_prevented_paise", "Fraud ₹ prevented", Kind.RUPEES),
    ("fraud_recall_count", "Fraud recall (count)", Kind.SHARE),
    ("fraud_recall_amount", "Fraud recall (₹)", Kind.SHARE),
    ("coercion_catch_rate", "Coercion catch rate", Kind.SHARE),
    ("genuine_hold_rate", "Genuine-hold rate", Kind.SHARE),
    ("genuine_hold_rate_vulnerable", "Genuine-hold rate (vulnerable)", Kind.SHARE),
    ("hold_resolution_minutes_median", "Median hold resolution time", Kind.MINUTES),
    ("hold_resolution_minutes_p90", "p90 hold resolution time", Kind.MINUTES),
    ("friction_per_fraud_paise_prevented", "Friction cost per fraud ₹ prevented", Kind.NUMBER),
    ("active_probes_per_genuine_payment", "Active probes per genuine payment", Kind.NUMBER),
    ("label_coverage_held", "Label coverage (held, 7 days)", Kind.SHARE),
    (
        "uncertainty_reduced_bits_per_investigator_minute",
        "Uncertainty reduced per investigator minute (bits)",
        Kind.NUMBER,
    ),
    ("dd_pack_completeness", "Due-diligence completeness", Kind.SHARE),
    ("golden_hour_recovery_ratio", "Golden-hour recovery ratio (Chase)", Kind.SHARE),
    (
        "golden_hour_recovery_ratio_manual",
        "Golden-hour recovery ratio (manual baseline)",
        Kind.SHARE,
    ),
    ("tracing_delay_minutes_median", "Median tracing delay (Chase)", Kind.MINUTES),
    (
        "tracing_delay_minutes_median_manual",
        "Median tracing delay (manual baseline)",
        Kind.MINUTES,
    ),
    ("wrongful_liens", "Wrongful liens (Chase)", Kind.COUNT),
    ("wrongful_liens_manual", "Wrongful liens (manual baseline)", Kind.COUNT),
    ("typology_attribution_accuracy", "Typology attribution accuracy", Kind.SHARE),
)
# docs/22 §4 metrics a run without Chase (``chases`` not given) leaves out, and why.
NO_CHASE = (
    (
        "Golden-hour recovery ratio, tracing delay, wrongful liens",
        "this run did not chase the reported frauds",
    ),
)
# Listed with them when the run leaves it undefined, as the replay does today.
NO_DD_PACK = (
    "Due-diligence completeness",
    "the replay opens no cases, so there is no DD pack to check (docs/09 §7)",
)
_NO_DD_PACK = (
    "Not measured: the replay opens no cases, so there is no DD pack to check (docs/09 §7)."
)
CAVEATS = (
    "The data is synthetic, and fraud is oversampled.",
    "The response models are perturbations of KB v1, so the KB is roughly right by "
    "construction. A real deployment must elicit its own numbers.",
    "The engine assumes naive Bayes: observations are independent given the hypothesis.",
    "Unresolved holds count as +∞ in the hold resolution times (docs/22 §4).",
    "Evidence is read from one reference bank in which nothing is stopped (docs/22 §3). A "
    "fraud's earlier payments went through there, so a later one can show a payee "
    "relationship that hides it, and its mule's account shows inbound fan-in, fast dwell and "
    "shared devices that expose it. Either can favour or count against the policy that stops "
    "more; the net direction is mixed.",
    "Chase ranks every candidate with the fallback mule score (docs/13 §6): the harness has no "
    "mule scorer, so a lien's expected wrongful cost is high and small losses are not worth "
    "one. A lien does not hold back later transfers in the harness's ledger, which counts "
    "against Chase and the manual baseline alike (docs/22 §4).",
)


class Verdict(StrEnum):
    MET = "Met"
    MISSED = "Missed"
    NOT_MEASURED = "Not measured"


@dataclass(frozen=True, slots=True)
class TargetResult:
    target: str
    threshold: str
    verdict: Verdict
    statement: str


@dataclass(frozen=True, slots=True)
class Reproducibility:
    dataset_id: str
    generator_version: str
    seeds: Mapping[str, int]
    kb_version: str
    kb_sha256: str
    git_sha: str


# --------------------------------------------------------------------------- formatting


def fmt(value: float | None, kind: Kind) -> str:
    if value is None:
        return "n/a"
    if math.isinf(value):
        return "∞"
    match kind:
        case Kind.RUPEES:
            return f"₹{value / _PAISE_PER_RUPEE:,.0f}"
        case Kind.SHARE:
            return f"{value * _PERCENT:.1f}%"
        case Kind.MINUTES:
            return f"{value:,.1f} min"
        case Kind.NUMBER:
            return f"{value:.3g}"
        case Kind.COUNT:
            return f"{value:,.0f}"


def cell(estimate: Estimate | None, kind: Kind) -> str:
    if estimate is None or estimate.value is None:
        return "n/a"
    if estimate.low is None or estimate.high is None:
        return fmt(estimate.value, kind)
    return f"{fmt(estimate.value, kind)} [{fmt(estimate.low, kind)}, {fmt(estimate.high, kind)}]"


def _table(results: Results, policies: Sequence[str]) -> list[str]:
    lines = [
        "| Metric | " + " | ".join(policies) + " |",
        "|---|" + "---|" * len(policies),
    ]
    for key, label, kind in ROWS:
        cells = [cell(results.get(p, {}).get(key), kind) for p in policies]
        lines.append(f"| {label} | " + " | ".join(cells) + " |")
    return lines


# --------------------------------------------------------------------------- targets


def _value(results: Results, policy: str, metric: str) -> float | None:
    estimate = results.get(policy, {}).get(metric)
    return None if estimate is None else estimate.value


def _values(results: Results, needs: Sequence[tuple[str, str]]) -> list[float] | str:
    """The point values, or why the target cannot be measured."""
    values = [_value(results, p, m) for p, m in needs]
    gaps = [f"{p} {m}" for (p, m), v in zip(needs, values, strict=True) if v is None]
    if gaps:
        return f"Not measured: undefined in this run: {', '.join(gaps)}."
    return [v for v in values if v is not None]


def _ci_note(results: Results, metric: str, ok: Callable[[float], bool], kind: Kind) -> str:
    estimate = results.get(DELPHI, {}).get(metric)
    if estimate is None or estimate.low is None or estimate.high is None:
        return ""
    if ok(estimate.low) and ok(estimate.high):
        return ""
    return (
        f" The 95% CI [{fmt(estimate.low, kind)}, {fmt(estimate.high, kind)}] crosses the "
        "threshold, so the result is not conclusive."
    )


def _paired_note(
    results: Results,
    metric: str,
    other: str,
    ok: Callable[[float, float], bool],
    *,
    lower_is_better: bool,
) -> str:
    """Whether a target against a baseline holds at the ends of both 95% CIs: DELPHI's worst end
    against the baseline's best. If it does not, the point estimates alone decide the verdict,
    and the statement says so."""
    mine = results.get(DELPHI, {}).get(metric)
    theirs = results.get(other, {}).get(metric)
    if mine is None or theirs is None:
        return ""
    mine_end, their_end = (mine.high, theirs.low) if lower_is_better else (mine.low, theirs.high)
    if mine_end is None or their_end is None or ok(mine_end, their_end):
        return ""
    return (
        f" The 95% CIs of DELPHI and {other} do not separate at this threshold, so the result "
        "is not conclusive."
    )


def _with(result: TargetResult, note: str) -> TargetResult:
    return TargetResult(result.target, result.threshold, result.verdict, result.statement + note)


def _result(target: str, threshold: str, met: bool, text: str, missed: str = "") -> TargetResult:
    if met:
        return TargetResult(target, threshold, Verdict.MET, f"Met. {text}.")
    return TargetResult(target, threshold, Verdict.MISSED, f"Missed: {text}{missed}.")


def _genuine_hold(results: Results, targets: TargetsConfig) -> TargetResult:
    reduction = targets.genuine_hold_reduction_vs_b1
    target, threshold = (
        "Genuine-hold rate",
        f"≥ {reduction:.0%} lower than B1, at fraud ₹ prevented ≥ B1",
    )
    values = _values(
        results,
        [(p, m) for p in (DELPHI, B1) for m in ("genuine_hold_rate", "fraud_prevented_paise")],
    )
    if isinstance(values, str):
        return TargetResult(target, threshold, Verdict.NOT_MEASURED, values)
    d, dp, b, bp = values
    lower, prevents = d <= (1 - reduction) * b, dp >= bp
    holds = f"DELPHI holds {fmt(d, Kind.SHARE)} of genuine payments, B1 {fmt(b, Kind.SHARE)}"
    money = f"DELPHI prevents {fmt(dp, Kind.RUPEES)} of fraud, B1 {fmt(bp, Kind.RUPEES)}"
    if lower and prevents:
        # Both conditions must hold at the CI ends: fewer genuine holds, and at least B1's fraud
        # prevented (DELPHI's lower end against B1's upper end).
        note = _paired_note(
            results,
            "genuine_hold_rate",
            B1,
            lambda dh, bl: dh <= (1 - reduction) * bl,
            lower_is_better=True,
        ) or _paired_note(
            results,
            "fraud_prevented_paise",
            B1,
            lambda dl, bh: dl >= bh,
            lower_is_better=False,
        )
        return _with(_result(target, threshold, True, f"{holds}; {money}"), note)
    why = []
    if not lower:
        why.append(f"the genuine-hold rate is not {reduction:.0%} lower ({holds})")
    if not prevents:
        why.append(f"DELPHI prevents less fraud than B1 ({money})")
    return _result(target, threshold, False, "; and ".join(why))


def _coercion(results: Results, targets: TargetsConfig) -> TargetResult:
    multiple = targets.coercion_catch_multiple_vs_b2
    target, threshold = "Coercion catch rate", f"≥ {multiple:g}× B2"
    metric = "coercion_catch_rate"
    values = _values(results, [(DELPHI, metric), (B2, metric)])
    if isinstance(values, str):
        return TargetResult(target, threshold, Verdict.NOT_MEASURED, values)
    d, b = values
    text = (
        f"DELPHI catches {fmt(d, Kind.SHARE)} of coercion payments whose OTP passes, "
        f"B2 {fmt(b, Kind.SHARE)}"
    )
    result = _result(target, threshold, d >= multiple * b, text, f", below {multiple:g}× B2")
    if result.verdict is not Verdict.MET:
        return result
    return _with(
        result,
        _paired_note(
            results, metric, B2, lambda dl, bh: dl >= multiple * bh, lower_is_better=False
        ),
    )


def _resolution(results: Results, targets: TargetsConfig) -> TargetResult:
    fraction = targets.median_resolution_fraction_of_b1
    target, threshold = "Median hold resolution time", f"≤ 1/{1 / fraction:g} of B1"
    metric = "hold_resolution_minutes_median"
    values = _values(results, [(DELPHI, metric), (B1, metric)])
    if isinstance(values, str):
        return TargetResult(target, threshold, Verdict.NOT_MEASURED, values)
    d, b = values
    met = not math.isinf(d) and (math.isinf(b) or d <= fraction * b)
    text = f"DELPHI's median is {fmt(d, Kind.MINUTES)}, B1's {fmt(b, Kind.MINUTES)}"
    result = _result(target, threshold, met, text, f", above 1/{1 / fraction:g} of B1")
    if result.verdict is not Verdict.MET:
        return result
    if math.isinf(b):
        return _with(
            result,
            " B1 leaves at least half its holds unresolved, so its median is unbounded and any "
            "finite median meets this target: it says little on its own.",
        )
    return _with(
        result,
        _paired_note(
            results,
            metric,
            B1,
            lambda dh, bl: not math.isinf(dh) and (math.isinf(bl) or dh <= fraction * bl),
            lower_is_better=True,
        ),
    )


def _label_coverage(results: Results, targets: TargetsConfig) -> TargetResult:
    floor = targets.min_label_coverage_held
    target, threshold = "Label coverage (held)", f"≥ {fmt(floor, Kind.SHARE)}"
    metric = "label_coverage_held"
    values = _values(results, [(DELPHI, metric)])
    if isinstance(values, str):
        return TargetResult(target, threshold, Verdict.NOT_MEASURED, values)
    (d,) = values
    text = (
        f"DELPHI's label coverage is {fmt(d, Kind.SHARE)} "
        f"(B1 {fmt(_value(results, B1, metric), Kind.SHARE)}). DELPHI's in-session declines "
        "count as held but never reach the queue, so they have no label here, which counts "
        "against DELPHI; every policy's other holds are labelled through the same queue, so "
        "the baselines are not complaint-only as in docs/12 §4"
    )
    result = _result(target, threshold, d >= floor, text, f", below {fmt(floor, Kind.SHARE)}")
    note = _ci_note(results, metric, lambda v: v >= floor, Kind.SHARE)
    return TargetResult(target, threshold, result.verdict, result.statement + note)


def _golden_hour(results: Results, targets: TargetsConfig) -> TargetResult:
    """DELPHI's Chase against the manual baseline, both on the frauds DELPHI let through (the
    same complaints, docs/22 §4). Nothing recovered by either is no multiple: missed."""
    multiple = targets.golden_hour_multiple_vs_manual
    target, threshold = "Golden-hour recovery ratio", f"≥ {multiple:g}× the manual baseline"
    chase, manual = "golden_hour_recovery_ratio", "golden_hour_recovery_ratio_manual"
    values = _values(results, [(DELPHI, chase), (DELPHI, manual)])
    if isinstance(values, str):
        return TargetResult(target, threshold, Verdict.NOT_MEASURED, values)
    d, m = values
    text = (
        f"on the frauds DELPHI let through, its Chase recovers {fmt(d, Kind.SHARE)} of the "
        f"reported loss in the golden hour, the manual baseline {fmt(m, Kind.SHARE)}"
    )
    result = _result(
        target, threshold, d > 0 and d >= multiple * m, text, f", below {multiple:g}× the manual"
    )
    if result.verdict is not Verdict.MET:
        return result
    mine, theirs = results[DELPHI][chase], results[DELPHI][manual]
    if mine.low is None or theirs.high is None or mine.low >= multiple * theirs.high:
        return result
    return _with(
        result,
        " The 95% CIs of the Chase and the manual baseline do not separate at this threshold, "
        "so the result is not conclusive.",
    )


def _due_diligence(results: Results, targets: TargetsConfig) -> TargetResult:
    complete = targets.dd_completeness
    target, threshold = "Due-diligence completeness", fmt(complete, Kind.SHARE)
    values = _values(results, [(DELPHI, "dd_pack_completeness")])
    if isinstance(values, str):
        return TargetResult(target, threshold, Verdict.NOT_MEASURED, _NO_DD_PACK)
    (d,) = values
    text = f"{fmt(d, Kind.SHARE)} of DELPHI's decisions have a complete DD pack"
    return _result(target, threshold, d >= complete, text)


TARGETS: tuple[Callable[[Results, TargetsConfig], TargetResult], ...] = (
    _genuine_hold,
    _coercion,
    _resolution,
    _label_coverage,
    _golden_hour,
    _due_diligence,
)


def assess_targets(results: Results, targets: TargetsConfig) -> list[TargetResult]:
    """One statement per docs/22 §5 target, in its order."""
    return [assess(results, targets) for assess in TARGETS]


# --------------------------------------------------------------------------- the report


def render_report(
    results: Results,
    *,
    targets: TargetsConfig,
    reproducibility: Reproducibility,
    on: date,
) -> str:
    """``docs/reports/evaluation-<on>.md`` (docs/22 §6)."""
    lines = [f"# Evaluation report, {on.isoformat()}", ""]
    lines += ["## Results", "", "Value [95% cluster-bootstrap CI over customers].", ""]
    lines += _table(results, [p for p in HEADLINE if p in results])
    ablations = [p for p in ABLATIONS if p in results]
    if ablations:
        lines += ["", "### Ablations", ""]
        lines += _table(results, ablations)
    yields = sorted(k for k in results.get(DELPHI, {}) if k.startswith(f"{INFO_YIELD}["))
    if yields:
        lines += [
            "",
            "### Information yield per probe (DELPHI)",
            "",
            "| Probe | Bits |",
            "|---|---|",
        ]
        for key in yields:
            probe = key[len(INFO_YIELD) + 1 : -1]
            lines.append(f"| {probe} | {cell(results[DELPHI][key], Kind.NUMBER)} |")
    unmeasured: list[tuple[str, str]] = []
    # Only when no selected policy was chased: a run of B1 alone chases B1's frauds (#430 review).
    if not any("golden_hour_recovery_ratio" in metrics for metrics in results.values()):
        unmeasured += NO_CHASE
    if _value(results, DELPHI, "dd_pack_completeness") is None:
        unmeasured.append(NO_DD_PACK)
    if unmeasured:
        lines += ["", "Not measured in this run:", ""]
        lines += [f"- {metric}: {why}." for metric, why in unmeasured]
    lines += ["", "## Pre-registered targets (docs/22 §5)", ""]
    lines += ["| Target | Threshold | Verdict |", "|---|---|---|"]
    assessed = assess_targets(results, targets)
    lines += [f"| {t.target} | {t.threshold} | {t.verdict.value} |" for t in assessed]
    lines.append("")
    lines += [f"- **{t.target}.** {t.statement}" for t in assessed]
    lines += ["", "## Caveats", ""]
    lines += [f"- {c}" for c in CAVEATS]
    r = reproducibility
    seeds = ", ".join(f"{k} {v}" for k, v in sorted(r.seeds.items()))
    lines += [
        "",
        "## Reproducibility",
        "",
        f"- Dataset: `{r.dataset_id}` (generator {r.generator_version})",
        f"- Seeds: {seeds}",
        f"- KB: {r.kb_version}, sha256 `{r.kb_sha256}`",
        f"- Code: `{r.git_sha}`",
        "",
    ]
    return "\n".join(lines)
