from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)

from base.host.boundary.json_values import is_object_dict


class UserDeliveryMode(StrEnum):
    NAIVE = "naive"
    PREFIX = "prefix"


class PublishMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str | None = Field(max_length=100_000)
    suggestions: list[str] = Field(default_factory=list, max_length=3)

    @field_validator("content")
    @classmethod
    def nonblank_content(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("content must be nonblank; use null to declare no user update")
        return value

    @field_validator("suggestions")
    @classmethod
    def valid_suggestions(cls, values: list[str]) -> list[str]:
        if any(not value.strip() or len(value) > 500 for value in values):
            raise ValueError("suggestions must be nonblank and at most 500 characters")
        if len({value.strip() for value in values}) != len(values):
            raise ValueError("suggestions must be distinct")
        return values

    @model_validator(mode="after")
    def coherent_delivery(self) -> "PublishMessage":
        if self.content is None and self.suggestions:
            raise ValueError("no update requires suggestions=[]")
        return self


StepStatus = Literal["pending", "in_progress", "paused", "done", "skipped"]

MAX_AGENT_STEPS = 30
MAX_STEP_TITLE_CHARS = 200
MAX_STEP_GOAL_CHARS = MAX_STEP_TITLE_CHARS


def _collapse_step_text(value: str) -> str:
    return " ".join(value.split())


def _clean_step_goal(value: str) -> str:
    cleaned = _collapse_step_text(value)
    if not cleaned:
        raise ValueError("steps require a non-empty goal; pass goal with the steps")
    if len(cleaned) > MAX_STEP_GOAL_CHARS:
        raise ValueError(f"goal must be at most {MAX_STEP_GOAL_CHARS} characters")
    return cleaned


def _clean_step_title(value: str) -> str:
    cleaned = _collapse_step_text(value)
    if not cleaned:
        raise ValueError("step title must be nonblank")
    if len(cleaned) > MAX_STEP_TITLE_CHARS:
        raise ValueError(f"step title must be at most {MAX_STEP_TITLE_CHARS} characters")
    return cleaned


def _normalize_step_goal(value: object) -> object:
    return _clean_step_goal(value) if isinstance(value, str) else value


def _normalize_step_title(value: object) -> object:
    return _clean_step_title(value) if isinstance(value, str) else value


StepGoal = Annotated[
    str,
    Field(min_length=1, max_length=MAX_STEP_GOAL_CHARS),
    BeforeValidator(_normalize_step_goal),
]
StepTitle = Annotated[
    str,
    Field(min_length=1, max_length=MAX_STEP_TITLE_CHARS),
    BeforeValidator(_normalize_step_title),
]


def parse_step_goal(goal: object) -> str:
    if not isinstance(goal, str):
        raise TypeError("goal must be a string")
    return _clean_step_goal(goal)


def validate_steps_goal(goal: str | None, *, has_steps: bool) -> None:
    if has_steps and goal is None:
        raise ValueError("steps require a non-empty goal; pass goal with the steps")
    if not has_steps and goal is not None:
        raise ValueError("clearing steps takes no goal")


def reject_goal_when_clearing(data: object) -> object:
    if not is_object_dict(data):
        return data
    steps = data.get("steps")
    if data.get("goal") is not None and isinstance(steps, (list, tuple)) and not steps:
        raise ValueError("clearing steps takes no goal")
    return data


class StepItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: StepTitle
    status: StepStatus


class StepItem(StepItemIn):
    status_changed_at: datetime


class SetStepsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal: StepGoal | None = None
    steps: list[StepItemIn] = Field(max_length=MAX_AGENT_STEPS)

    @model_validator(mode="before")
    @classmethod
    def _clearing_goal(cls, data: object) -> object:
        return reject_goal_when_clearing(data)

    @model_validator(mode="after")
    def _goal_matches_steps(self) -> Self:
        validate_steps_goal(self.goal, has_steps=bool(self.steps))
        return self


class AgentStepsSnapshot(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_serialization_defaults_required=True,
        json_schema_extra={
            "allOf": [
                {
                    "if": {
                        "properties": {"steps": {"type": "array", "minItems": 1}},
                        "required": ["steps"],
                    },
                    "then": {
                        "properties": {"goal": {"type": "string"}},
                        "required": ["goal"],
                    },
                    "else": {
                        "properties": {"goal": {"type": "null"}},
                        "required": ["goal"],
                    },
                }
            ]
        },
    )

    goal: StepGoal | None
    steps: list[StepItem]
    updated_at: datetime | None
    max_visible_items: int = Field(default=6, ge=1, le=MAX_AGENT_STEPS)

    @model_validator(mode="before")
    @classmethod
    def _clearing_goal(cls, data: object) -> object:
        return reject_goal_when_clearing(data)

    @model_validator(mode="after")
    def _goal_matches_steps(self) -> Self:
        validate_steps_goal(self.goal, has_steps=bool(self.steps))
        return self


_RAW_STEP_LIST: TypeAdapter[list[object]] = TypeAdapter(list[object])


def parse_set_steps(goal: object, steps: object) -> SetStepsRequest:
    if not isinstance(steps, list):
        raise TypeError("steps must be a list of dicts")
    raw = _RAW_STEP_LIST.validate_python(steps, strict=True)
    if len(raw) > MAX_AGENT_STEPS:
        raise ValueError(f"steps must contain at most {MAX_AGENT_STEPS} items")
    return SetStepsRequest.model_validate({"goal": goal, "steps": raw})
