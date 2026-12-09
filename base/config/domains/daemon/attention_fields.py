# meiva:link base/agents/inbox/attention/README.md

from __future__ import annotations

from typing import Annotated

from pydantic import Field, field_validator
from pydantic.config import JsonDict
from pydantic_settings import NoDecode

_GATEWAY_AND_SCHEDULE: JsonDict = {
    "capability": "common",
    "restart_required": "all",
    "writable": True,
    "sensitive": False,
    "scope": "cluster-pinned",
}


class AttentionFields:
    attention_quiet_start_hour: int = Field(
        title="Quiet hours start (hour, cluster time)",
        default=0,
        ge=0,
        le=23,
        alias="MEIVA_ATTENTION_QUIET_START_HOUR",
        description=(
            "First hour of the user's quiet hours in the cluster timezone. Time spent looking at the "
            "console inside quiet hours is counted as late-night use in the Usage panel and the "
            "hourly attention report. The window may cross midnight (22 to 6)."
        ),
        json_schema_extra=_GATEWAY_AND_SCHEDULE,
    )

    attention_quiet_end_hour: int = Field(
        title="Quiet hours end (hour, cluster time)",
        default=6,
        ge=0,
        le=23,
        alias="MEIVA_ATTENTION_QUIET_END_HOUR",
        description=(
            "Hour the user's quiet hours end, exclusive, in the cluster timezone. Equal to the start "
            "hour means there are no quiet hours."
        ),
        json_schema_extra=_GATEWAY_AND_SCHEDULE,
    )

    attention_report_agents: Annotated[list[int], NoDecode] = Field(
        title="Attention report recipients (agent ids)",
        default_factory=list[int],
        alias="MEIVA_ATTENTION_REPORT_AGENTS",
        description=(
            "Comma-separated agent ids the `attention-report` schedule sends its hourly report to, "
            "for example an agent that looks after the user's planning or wellbeing. Empty sends "
            "nothing. The report states facts only; the receiving agent decides whether and how to act."
        ),
        json_schema_extra={**_GATEWAY_AND_SCHEDULE, "restart_required": "schedule"},
    )

    @field_validator("attention_report_agents", mode="before")
    @classmethod
    def _split_report_agents(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        return [part.strip() for part in value.split(",") if part.strip()]

    @field_validator("attention_report_agents")
    @classmethod
    def _positive_report_agents(cls, value: list[int]) -> list[int]:
        for agent_id in value:
            if agent_id <= 0:
                raise ValueError(f"attention report agent ids must be positive, got {agent_id}")
        if len(set(value)) != len(value):
            raise ValueError("attention report agent ids must not repeat")
        return value
