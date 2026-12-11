"""docs/06 §11's open-mass sum, as a KB promotion checks it (#366): the KB-only typologies of
each prior-building profile keep their open_mass_share sum at most 0.9."""

from __future__ import annotations

import io

import joblib
import pytest

from delphi.kb.model import KnowledgeBase
from delphi.kb.validate import open_mass_sum_issues
from delphi.sensing.prior import PriorModel

GUARDIAN = "GUARDIAN_PAYMENT"
REVIEW = "CASE_ACCOUNT_REVIEW"
PAYMENT_CLASSES = frozenset({"GENUINE", "ATO", "APP_DIGITAL_ARREST", "APP_INVESTMENT"})


def _with_share(kb: KnowledgeBase, key: str, share: float) -> KnowledgeBase:
    hypotheses = dict(kb.hypotheses)
    hypotheses[key] = hypotheses[key].model_copy(update={"open_mass_share": share})
    return kb.model_copy(update={"hypotheses": hypotheses})


def test_kb_v1_passes_with_or_without_a_mule_scorer(kb: KnowledgeBase) -> None:
    """Without a MULE scorer, MULE (0.5) is the one KB-only typology of the payment profile."""
    assert open_mass_sum_issues(kb, {GUARDIAN: PAYMENT_CLASSES}) == []
    assert open_mass_sum_issues(kb, {GUARDIAN: PAYMENT_CLASSES | {"MULE"}}) == []
    assert open_mass_sum_issues(kb, {REVIEW: {"MULE", "GENUINE"}}) == []


def test_a_sum_over_the_limit_is_an_issue_naming_the_profile(kb: KnowledgeBase) -> None:
    """ATO (0.5) and MULE (0.5), both KB-only, sum to 1.0."""
    [issue] = open_mass_sum_issues(kb, {GUARDIAN: PAYMENT_CLASSES - {"ATO"}})
    assert issue.code == "OPEN_MASS_SUM"
    assert issue.path == f"decision_profiles/{GUARDIAN}.yaml"
    assert "ATO" in issue.message and "MULE" in issue.message


@pytest.mark.parametrize(("share", "issues"), [(0.4, 0), (0.4000001, 1)])
def test_exactly_the_limit_passes(kb: KnowledgeBase, share: float, issues: int) -> None:
    edited = _with_share(kb, "ATO", share)  # ATO + MULE (0.5) = 0.9, then just over
    found = open_mass_sum_issues(edited, {GUARDIAN: PAYMENT_CLASSES - {"ATO"}})
    assert len(found) == issues


def test_only_typologies_of_the_profiles_context_count(kb: KnowledgeBase) -> None:
    """ACCOUNT_REVIEW has GENUINE and MULE only: the payment typologies never count there."""
    assert open_mass_sum_issues(kb, {REVIEW: {"GENUINE"}}) == []


def test_a_profile_not_given_or_unknown_is_not_checked(kb: KnowledgeBase) -> None:
    assert open_mass_sum_issues(kb, {}) == []
    assert open_mass_sum_issues(kb, {"NO_SUCH_PROFILE": set()}) == []


def test_classes_of_reads_a_prior_blob_without_its_booster() -> None:
    blob = io.BytesIO()
    joblib.dump({"format": 2, "booster": "not a model", "classes": ["GENUINE", "ATO"]}, blob)
    assert PriorModel.classes_of(blob.getvalue()) == ("GENUINE", "ATO")
    unknown = io.BytesIO()
    joblib.dump({"format": 99, "classes": []}, unknown)
    with pytest.raises(ValueError, match="unknown prior artifact format"):
        PriorModel.classes_of(unknown.getvalue())
