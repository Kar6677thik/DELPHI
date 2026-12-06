"""The learning run's Dirichlet update and held-out log loss (docs/12 §2, #120 part A)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from delphi.engine import compile_profile
from delphi.kb.model import KnowledgeBase, LikelihoodRow
from delphi.kb.validate import PROB_FLOOR, validate_kb
from delphi.learning.dirichlet import (
    LabelledSubject,
    LearningParams,
    log_loss,
    split_holdout,
    update,
)
from delphi.probes.registry import CLASSIFIER_NAMES

T0 = datetime(2026, 11, 1, tzinfo=UTC)
P_MODEL = {"GENUINE": 0.7, "ATO": 0.1, "APP_DIGITAL_ARREST": 0.1, "APP_INVESTMENT": 0.1}


def subject(
    hypothesis: str,
    *observations: tuple[str, str],
    minutes: int = 0,
    label_source: str = "CUSTOMER_COMPLAINT",
) -> LabelledSubject:
    return LabelledSubject(
        "GUARDIAN_SESSION",
        uuid4(),
        hypothesis,
        label_source,
        T0 + timedelta(minutes=minutes),
        tuple(observations),
        P_MODEL,
        0.5,
    )


def test_one_observation_adds_one_to_its_alpha(kb: KnowledgeBase) -> None:
    """docs/12 §2: α_new = decay·α_old + w, here 20·(0.08, 0.12, 0.8) + (1, 0, 0)."""
    done = update(
        kb, [subject("GENUINE", ("CALL_STATUS", "ON_CALL_UNKNOWN_NUMBER"))], LearningParams()
    )
    row = done.kb.hypotheses["GENUINE"].likelihoods["CALL_STATUS"]
    assert row.ess == pytest.approx(21.0)
    assert row.probs == pytest.approx((2.6 / 21, 2.4 / 21, 16.0 / 21))
    [change] = done.changes
    assert (change.source, change.hypothesis, change.observations_added) == (
        "CALL_STATUS",
        "GENUINE",
        1,
    )
    assert change.kl_bits > 0
    assert (done.subjects, done.observations) == (1, 1)
    # Nothing else moved.
    assert done.kb.hypotheses["ATO"] == kb.hypotheses["ATO"]


def test_decay_and_the_label_source_weight_apply(kb: KnowledgeBase) -> None:
    params = LearningParams(decay=0.5, weights={"DISPOSITION": 3.0})
    done = update(
        kb,
        [subject("GENUINE", ("CALL_STATUS", "NOT_ON_CALL"), label_source="DISPOSITION")],
        params,
    )
    row = done.kb.hypotheses["GENUINE"].likelihoods["CALL_STATUS"]
    assert row.ess == pytest.approx(0.5 * 20 + 3)  # 13
    assert row.probs[2] == pytest.approx((0.5 * 16 + 3) / 13)


def test_a_row_past_the_ess_cap_is_rescaled_and_floored(kb: KnowledgeBase) -> None:
    many = [subject("GENUINE", ("CALL_STATUS", "NOT_ON_CALL")) for _ in range(2_000)]
    done = update(kb, many, LearningParams(max_ess=500.0))
    row = done.kb.hypotheses["GENUINE"].likelihoods["CALL_STATUS"]
    assert row.ess == pytest.approx(500.0, rel=1e-3)
    assert min(row.probs) >= PROB_FLOOR and min(row.alpha) >= 0.01
    assert sum(row.probs) == pytest.approx(1.0)
    assert validate_kb(done.kb, CLASSIFIER_NAMES) == []  # the candidate is a valid KB


@pytest.mark.parametrize("added", [479, 480, 481, 600, 5_000])
def test_a_row_with_an_alpha_on_the_floor_stays_valid_at_and_past_the_cap(
    kb: KnowledgeBase, added: int
) -> None:
    """α = (10, 9.99, 0.01) plus ``added`` observations of the second outcome: 20 + 480 is
    exactly the cap. Flooring after rescaling once pushed such a row's ESS past 500."""
    genuine = kb.hypotheses["GENUINE"]
    on_floor = LikelihoodRow(probs=(10 / 20, 9.99 / 20, 0.01 / 20), ess=20.0)
    kb = kb.model_copy(
        update={
            "hypotheses": {
                **kb.hypotheses,
                "GENUINE": genuine.model_copy(
                    update={"likelihoods": {**genuine.likelihoods, "CALL_STATUS": on_floor}}
                ),
            }
        }
    )
    outcome = kb.sources["CALL_STATUS"].outcomes[1]
    many = [subject("GENUINE", ("CALL_STATUS", outcome)) for _ in range(added)]
    done = update(kb, many, LearningParams(max_ess=500.0))
    row = done.kb.hypotheses["GENUINE"].likelihoods["CALL_STATUS"]
    assert row.ess == pytest.approx(min(20.0 + added, 500.0)) and row.ess <= 500.0
    assert min(row.probs) >= PROB_FLOOR and min(row.alpha) >= 0.01
    assert validate_kb(done.kb, CLASSIFIER_NAMES) == []


def _with_call_status(kb: KnowledgeBase, row: LikelihoodRow) -> KnowledgeBase:
    genuine = kb.hypotheses["GENUINE"]
    return kb.model_copy(
        update={
            "hypotheses": {
                **kb.hypotheses,
                "GENUINE": genuine.model_copy(
                    update={"likelihoods": {**genuine.likelihoods, "CALL_STATUS": row}}
                ),
            }
        }
    )


@pytest.mark.parametrize(
    ("row", "params", "weight"),
    [
        # ESS 2, decay 0.98 and one observation of weight 0.01: 1.97 before the clamp
        (LikelihoodRow(probs=(0.5, 0.495, 0.005), ess=2.0), LearningParams(decay=0.98), 0.01),
        # an extreme decay: 20 × 0.001 + 1 = 1.02 before the clamp
        (LikelihoodRow(probs=(0.08, 0.12, 0.8), ess=20.0), LearningParams(decay=0.001), 1.0),
    ],
)
def test_a_row_whose_total_falls_below_the_ess_minimum_stays_valid(
    kb: KnowledgeBase, row: LikelihoodRow, params: LearningParams, weight: float
) -> None:
    kb = _with_call_status(kb, row)
    params = LearningParams(decay=params.decay, weights={"DISPOSITION": weight})
    done = update(
        kb,
        [subject("GENUINE", ("CALL_STATUS", "NOT_ON_CALL"), label_source="DISPOSITION")],
        params,
    )
    learned = done.kb.hypotheses["GENUINE"].likelihoods["CALL_STATUS"]
    assert learned.ess == pytest.approx(2.0)
    assert min(learned.probs) >= PROB_FLOOR and min(learned.alpha) >= 0.01
    assert validate_kb(done.kb, CLASSIFIER_NAMES) == []


@pytest.mark.parametrize(
    "knobs",
    [
        {"decay": 0.0},
        {"decay": 1.5},
        {"max_ess": 1.0},
        {"max_ess": 501.0},
        {"holdout_share": 1.0},
        {"holdout_share": -0.1},
        {"weights": {"DISPOSITION": 0.0}},
        {"weights": {"DISPOSITION": float("inf")}},
        {"weights": {"DISPOSITION": float("nan")}},
        {"decay": float("nan")},
    ],
)
def test_a_bad_knob_fails_loudly(knobs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        LearningParams(**knobs)


def test_unexplained_unknown_sources_and_outcomes_teach_nothing(kb: KnowledgeBase) -> None:
    done = update(
        kb,
        [
            subject("UNEXPLAINED", ("CALL_STATUS", "NOT_ON_CALL")),
            subject("GENUINE", ("NO_SUCH_SOURCE", "X")),
            subject("GENUINE", ("CALL_STATUS", "NO_SUCH_OUTCOME")),
        ],
        LearningParams(),
    )
    assert done.changes == () and done.observations == 0
    assert done.kb == kb


def test_the_latest_subjects_are_held_out() -> None:
    subjects = [subject("GENUINE", minutes=m) for m in (5, 1, 4, 2, 3, 9, 7, 8, 6, 0)]
    train, held = split_holdout(subjects, 0.2)
    assert [s.at.minute for s in held] == [8, 9]
    assert [s.at.minute for s in train] == list(range(8))


def test_learning_from_what_happens_lowers_the_held_out_log_loss(kb: KnowledgeBase) -> None:
    """Genuine customers here are mostly on a call with a known contact, which KB v1 thinks
    rare for GENUINE (0.12). Learning it makes the held-out subjects' label more probable."""
    subjects = [
        subject("GENUINE", ("CALL_STATUS", "ON_CALL_KNOWN_CONTACT"), minutes=m) for m in range(50)
    ]
    train, held = split_holdout(subjects, 0.2)
    done = update(kb, train, LearningParams())

    def profile_for(candidate: KnowledgeBase):  # type: ignore[no-untyped-def]
        compiled = compile_profile(candidate, "GUARDIAN_PAYMENT")
        return lambda _subject: compiled

    before = log_loss(held, profile_for(kb))
    after = log_loss(held, profile_for(done.kb))
    assert before is not None and after is not None and after < before


def test_a_subject_without_a_prior_is_not_scored(kb: KnowledgeBase) -> None:
    bare = LabelledSubject("CASE", uuid4(), "GENUINE", "DISPOSITION", T0, ())
    compiled = compile_profile(kb, "GUARDIAN_PAYMENT")
    assert log_loss([bare], lambda _s: compiled) is None


def test_a_row_that_overflows_fails_loudly(kb: KnowledgeBase) -> None:
    """Two finite weights of 1e308 add up to inf: the update refuses rather than store NaN."""
    params = LearningParams(weights={"DISPOSITION": 1e308})
    heavy = [
        subject("GENUINE", ("CALL_STATUS", "NOT_ON_CALL"), label_source="DISPOSITION")
        for _ in range(2)
    ]
    with pytest.raises(ValueError, match="overflowed"):
        update(kb, heavy, params)
