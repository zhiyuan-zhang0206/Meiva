import pytest
from pydantic import ValidationError

from base.api_contracts.conversation.user_delivery import (
    MAX_STEP_GOAL_CHARS,
    MAX_STEP_TITLE_CHARS,
    AgentStepsSnapshot,
    SetStepsRequest,
    parse_set_steps,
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


def test_goal_and_title_normalize_internal_whitespace() -> None:
    request = parse_set_steps(
        "  Ship\n the\tfix ",
        [{"title": " Run\n the\t tests ", "status": "pending"}],
    )
    assert request.goal == "Ship the fix"
    assert request.steps[0].title == "Run the tests"


@pytest.mark.parametrize(
    ("field", "message", "limit"),
    [
        ("goal", "goal must be at most 200 characters", MAX_STEP_GOAL_CHARS),
        ("title", "step title must be at most 200 characters", MAX_STEP_TITLE_CHARS),
    ],
)
def test_goal_and_title_bound_the_normalized_value(field: str, message: str, limit: int) -> None:
    too_long = "x" * (limit + 1)
    with pytest.raises(ValidationError, match=message):
        _ = _request(too_long) if field == "goal" else _request("ok", too_long)
    exact = "x" * limit
    if field == "goal":
        assert _request(exact).goal == exact
    else:
        assert _request("ok", exact).steps[0].title == exact


@pytest.mark.parametrize("supplied_goal", ["", "   ", "No steps", "g" * 201])
def test_clearing_steps_rejects_any_supplied_goal(supplied_goal: str) -> None:
    with pytest.raises(ValidationError, match="clearing steps takes no goal") as raised:
        _ = SetStepsRequest.model_validate({"goal": supplied_goal, "steps": []})
    assert [error["msg"] for error in raised.value.errors()] == [
        "Value error, clearing steps takes no goal"
    ]
    with pytest.raises(ValidationError, match="clearing steps takes no goal") as snapshot_raised:
        _ = AgentStepsSnapshot.model_validate(
            {
                "goal": supplied_goal,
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
