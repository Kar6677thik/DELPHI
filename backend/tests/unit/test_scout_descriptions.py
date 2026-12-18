"""The Scout's typology description payload (docs/15 §7, docs/11 §2, #530): built from a stored
cluster, its template text passes every docs/15 §5 check, numbers included."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID

from delphi.llm.minimise import minimise
from delphi.llm.port import LlmRequest, LlmStatus, Purpose
from delphi.llm.schemas import SCHEMAS
from delphi.llm.template import TemplateLlm, fit_name
from delphi.llm.validators import validate
from delphi.scout.descriptions import description_key, description_payload

CLUSTER = UUID("01930000-0000-7000-8000-00000000c001")
NAME = "Candidate pattern 1: ANS:PURPOSE_QUESTION=BELIEVES_RECEIVING_MONEY, CH:UPI, F3:HOOK"


def _row(features: object) -> SimpleNamespace:
    return SimpleNamespace(id=CLUSTER, size=6, distinguishing_features=features)


def test_the_payload_follows_the_contract_and_the_template_passes_the_checks() -> None:
    features = {
        "features": [
            {
                "feature": "ANS:PURPOSE_QUESTION=BELIEVES_RECEIVING_MONEY",
                "smd": None,
                "separates": True,
                "cluster_mean": 1.0,
                "reference_mean": 0.0,
            },
            {"feature": "CH:UPI", "smd": 2.1834, "cluster_mean": 0.8333, "reference_mean": -0.25},
        ],
        "first_at": "2026-12-01T10:00:00+00:00",
        "last_at": "2026-12-01T10:05:00+00:00",
    }
    payload = minimise(description_payload(_row(features), NAME))
    assert payload == {
        "record_id": str(CLUSTER),
        "suggested_name": NAME,
        "stats": {
            "cases": 6,
            "traits": [
                "ANS:PURPOSE_QUESTION=BELIEVES_RECEIVING_MONEY: 1.0 in the cluster against 0.0"
                " in known typologies",
                "CH:UPI: 0.8333 in the cluster against -0.25 in known typologies",
            ],
        },
    }
    purpose = Purpose.TYPOLOGY_DESCRIPTION
    request = LlmRequest(purpose, "v1", "system", payload, SCHEMAS[purpose], 1024)
    result = TemplateLlm().generate(request)
    assert result.status is LlmStatus.OK
    # The run's name, cut after its last whole item that fits the schema's 80 characters.
    assert getattr(result.parsed, "name", None) == (
        "Candidate pattern 1: ANS:PURPOSE_QUESTION=BELIEVES_RECEIVING_MONEY, CH:UPI…"
    )
    assert f"[{CLUSTER}]" in getattr(result.parsed, "description", "")
    assert validate(purpose, result.parsed, payload).passed


def test_a_cluster_without_features_still_has_a_payload() -> None:
    """No known-typology items in the period: no features (docs/11 §2), so no traits."""
    payload = description_payload(_row({}), "Candidate pattern 2")
    assert payload["stats"] == {"cases": 6, "traits": []}
    assert description_payload(_row(None), "x")["stats"]["traits"] == []
    assert description_key(CLUSTER) == f"typology-description:{CLUSTER}"


def test_a_name_that_fits_is_kept_and_a_long_one_is_cut_at_a_word() -> None:
    assert fit_name("Candidate pattern 3") == "Candidate pattern 3"
    assert fit_name("x" * 80) == "x" * 80
    assert fit_name("x" * 81) == "x" * 79 + "…"  # one word: cut inside it
    cut = fit_name("Candidate pattern 4: " + ", ".join(["SOME_LONG_FEATURE_NAME"] * 4))
    assert cut == "Candidate pattern 4: SOME_LONG_FEATURE_NAME, SOME_LONG_FEATURE_NAME…"
    assert len(cut) <= 80  # the schema's limit
