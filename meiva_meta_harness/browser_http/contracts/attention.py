from __future__ import annotations

from pydantic import UUID7, BaseModel, ConfigDict, Field


class AttentionFocusIn(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        json_schema_extra={
            "description": (
                "One change of what the console shows the user, or the same state again as a "
                "heartbeat. The unload beacon sends the same body as an application/json Blob."
            )
        },
    )

    client_id: str = Field(min_length=1, max_length=64, description="Per-tab random id.")
    agent_uuid: UUID7 | None = Field(
        description="The agent in view, or null when the user looks at no agent."
    )
