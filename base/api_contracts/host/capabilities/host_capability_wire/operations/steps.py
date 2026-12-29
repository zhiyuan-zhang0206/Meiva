"""Requests and replies on the Host capability socket."""

from typing import Annotated, Literal

from pydantic import (
    Field,
    model_validator,
)

from base.api_contracts.conversation.chat.user_delivery import (
    MAX_AGENT_STEPS,
    AgentStepsSnapshot,
    StepGoal,
    StepItemIn,
    reject_goal_when_clearing,
    validate_steps_goal,
)
from base.api_contracts.host.capabilities.host_capability_wire import (
    SdkWire,
)


class SetSteps(SdkWire):
    action: Literal["set_steps"] = "set_steps"
    operation_key: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    goal: StepGoal | None = None
    steps: list[StepItemIn] = Field(max_length=MAX_AGENT_STEPS)

    @model_validator(mode="before")
    @classmethod
    def _clearing_goal(cls, data: object) -> object:
        return reject_goal_when_clearing(data)

    @model_validator(mode="after")
    def _goal_matches_steps(self) -> "SetSteps":
        validate_steps_goal(self.goal, has_steps=bool(self.steps))
        return self


class StepsUpdatedResult(SdkWire):
    result: Literal["steps_updated"] = "steps_updated"
    snapshot: AgentStepsSnapshot
