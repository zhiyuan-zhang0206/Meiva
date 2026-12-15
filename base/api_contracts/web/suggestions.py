from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints

MAX_SUGGESTION_CHARS = 500

ReplyText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_SUGGESTION_CHARS)
]

SuggestionReason = Literal[
    "disabled",
    "agent_not_idle",
    "no_agent_text",
    "not_useful",
    "gate_failed",
    "generation_failed",
    "invalid_generation",
    "client_disconnected",
]


class ReplySuggestionResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "Drafted replies, or the reason there are none.\n"
                "\n"
                "`suggestions` is nonempty exactly when `reason` is None. Every non-error outcome is a 200: a\n"
                "missing suggestion is an ordinary result, never a failure of the request."
            )
        }
    )

    offer_id: int | None = None
    suggestions: list[ReplyText]
    reason: SuggestionReason | None = None
