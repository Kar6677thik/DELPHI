"""The api's chase candidates (#112): scored with the mule scores the sweep stored."""

from __future__ import annotations

from delphi.chase.candidates import Scored, StoredMuleScores
from delphi.cli import chase_candidates_for
from delphi.sensing.config import load_sensing_config


def test_the_api_scores_candidates_with_the_stored_mule_scores() -> None:
    source = chase_candidates_for()
    assert isinstance(source, Scored)
    assert source.mule == StoredMuleScores()
    assert source.p_mule_fallback == load_sensing_config().features.mule_score_fallback
    assert source.demo_time is False
