import pytest
from pydantic import ValidationError

from base.api_contracts.conversation.chat.user_delivery import (
    AgentStepsSnapshot,
    SetStepsRequest,
)


def _request(goal: object, title: object = "x") -> SetStepsRequest:
    return SetStepsRequest.model_validate(
        {"goal": goal, "steps": [{"title": title, "status": "pending"}]}
    )


def test_goal_and_title_collapse_whitespace_before_the_length_bound() -> None:
    over_raw = "a" + " " * 240
    request = _request(over_raw, over_raw)
    assert request.goal == "a"
    assert request.steps[0].title == "a"


def test_clearing_steps_rejects_any_supplied_goal() -> None:
    with pytest.raises(ValidationError, match="clearing steps takes no goal") as raised:
        _ = SetStepsRequest.model_validate({"goal": "No steps", "steps": []})
    assert [error["msg"] for error in raised.value.errors()] == [
        "Value error, clearing steps takes no goal"
    ]
    with pytest.raises(ValidationError, match="clearing steps takes no goal") as snapshot_raised:
        _ = AgentStepsSnapshot.model_validate(
            {
                "goal": "No steps",
                "steps": [],
                "updated_at": None,
                "max_visible_items": 6,
            }
        )
    assert [error["msg"] for error in snapshot_raised.value.errors()] == [
        "Value error, clearing steps takes no goal"
    ]


def test_clearing_steps_accepts_omitted_or_none_goal() -> None:
    assert SetStepsRequest.model_validate({"steps": []}).goal is None
    assert SetStepsRequest.model_validate({"goal": None, "steps": []}).goal is None
