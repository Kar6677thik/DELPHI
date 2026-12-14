"""Background live payments (docs/14 §8 step 2, #101): the kind of session each one is."""

from __future__ import annotations

from collections import Counter

from delphi.sim.background import draw_scenario
from delphi.sim.generator_config import load_generator_config
from delphi.sim.rng import keyed_rng
from delphi.sim.scenarios import ScenarioType

DRAWS = 200_000


def test_sessions_follow_the_generators_rates_per_10k() -> None:
    config = load_generator_config()
    rng = keyed_rng(1, "background-test")
    drawn = Counter(draw_scenario(rng, config) for _ in range(DRAWS))
    rates = {ScenarioType.GENUINE_ROUTINE: config.fraud.genuine_rate_per_10k} | {
        ScenarioType(k): v for k, v in config.fraud.rate_per_10k.items()
    }
    total = sum(rates.values())
    assert set(drawn) == set(rates)
    for scenario, rate in rates.items():
        expected = DRAWS * rate / total
        assert abs(drawn[scenario] - expected) < 5 * expected**0.5 + 1  # within 5 sigma


def test_the_same_stream_gives_the_same_sessions() -> None:
    config = load_generator_config()
    first = [draw_scenario(keyed_rng(1, "tick", "a"), config) for _ in range(3)]
    again = [draw_scenario(keyed_rng(1, "tick", "a"), config) for _ in range(3)]
    assert first == again
