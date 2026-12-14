"""The DEMO_STORY runner's parameters and scripts (docs/14 §6, §10, #101), and the worker's
Guardian slot before it starts (#95)."""

from __future__ import annotations

from typing import Any

import pytest

from delphi.guardian.autoplay import WorkerGuardian
from delphi.sim.customer import AnswerStep
from delphi.sim.persona_config import StoryAnswer, load_persona_config
from delphi.sim.scenarios import ScenarioType
from delphi.sim.stories import StoryParams, even_split, scripted_steps


def test_s1_to_s4_run_in_either_mode() -> None:
    assert StoryParams.of({"story": "S2", "mode": "autoplay"}) == StoryParams("S2", "autoplay")
    assert StoryParams.of({"story": "S3", "mode": "interactive"}) == StoryParams(
        "S3", "interactive"
    )
    assert StoryParams.of({"story": "S4", "mode": "autoplay"}) == StoryParams("S4", "autoplay")
    for params, message in (
        ({"story": "S5", "mode": "autoplay"}, "story must be"),
        ({"story": "S1", "mode": "replay"}, "mode must be"),
        ({}, "story must be"),
    ):
        with pytest.raises(ValueError, match=message):
            StoryParams.of(params)


def test_the_scripts_become_the_answers_the_phone_would_send() -> None:
    """docs/08 §4 bodies, with the scripted delays and app switches (docs/14 §6)."""
    stories = load_persona_config().stories
    assert scripted_steps(stories["S1"].answers) == {
        "PURPOSE_QUESTION": [AnswerStep({"option_key": "FAMILY_OR_FRIEND"}, 6.0, 0)],
        "SPELL_BREAKER_DIGITAL_ARREST": [AnswerStep({"option_key": "NO"}, 11.0, 1)],
    }
    assert scripted_steps(stories["S2"].answers)["BIOMETRIC_STEP_UP"] == [
        AnswerStep({"biometric": "MATCH"}, 2.0, 0)
    ]
    with pytest.raises(ValueError, match="cannot script"):
        scripted_steps([StoryAnswer(probe="OTP_STEP_UP", answer="123456", after_s=1)])


def test_s2_scripts_waiting_out_a_cooling_off() -> None:
    """#473: the planner asks S-2 a cooling-off when a passive probe misses its timeout, so the
    script answers it: Arjun waits it out. It has no delay of its own (the customer sends it at the
    deadline), and only an outcome that needs no KB threshold can be scripted."""
    s2 = scripted_steps(load_persona_config().stories["S2"].answers)
    assert s2["COOLING_OFF"] == [AnswerStep({"cooling_off": {"cancelled": False}}, 0.0, 0)]
    cancel = StoryAnswer(probe="COOLING_OFF", answer="CANCELLED_BY_CUSTOMER")
    assert scripted_steps([cancel])["COOLING_OFF"][0].answer == {"cooling_off": {"cancelled": True}}
    with pytest.raises(ValueError, match="scripts a cooling-off as one of"):
        scripted_steps([StoryAnswer(probe="COOLING_OFF", answer="PERSISTED_OR_ESCALATED")])
    with pytest.raises(ValueError, match="no after_s"):
        StoryAnswer(probe="COOLING_OFF", answer="WAITED_NORMALLY", after_s=3)
    with pytest.raises(ValueError, match="needs after_s"):
        StoryAnswer(probe="PURPOSE_QUESTION", answer="MEDICAL")


def test_the_runnable_stories_say_what_their_payment_enacts() -> None:
    stories = load_persona_config().stories
    s1, s2, s3 = stories["S1"], stories["S2"], stories["S3"]
    assert (s1.scenario, s1.coached) == (ScenarioType.APP_DIGITAL_ARREST, True)
    assert (s2.scenario, s2.coached) == (ScenarioType.GENUINE_UNUSUAL, False)
    assert (s3.scenario, s3.coached) == (ScenarioType.APP_INVESTMENT, False)


def test_s3_splits_ravis_money_evenly_over_ring_7s_first_layer() -> None:
    s3 = load_persona_config().stories["S3"]
    assert s3.layer_1_payments == 4
    assert even_split(s3.amount_inr * 100, s3.layer_1_payments) == [7_500_000] * 4
    assert even_split(1003, 4) == [251, 251, 251, 250]
    assert sum(even_split(99_999, 7)) == 99_999


def test_the_worker_slot_refuses_work_before_it_starts() -> None:
    unused: Any = None
    slot = WorkerGuardian(runner=unused, channel=unused, sessions=unused)

    async def nothing() -> None:
        return None

    with pytest.raises(RuntimeError, match="not started"):
        slot._call(nothing())
    slot.stop()  # never started: nothing to stop
