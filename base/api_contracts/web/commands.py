from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class CommandItem(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        strict=True,
        extra="forbid",
        json_schema_extra={
            "description": (
                "One composer command, as surfaced in the `/`-autocomplete: name +\n"
                "description + `instruction_hint` (placeholder for the single natural-language\n"
                "instruction typed after the name). The body is intentionally absent —\n"
                "expansion happens server-side in the agent's claim node, so the template\n"
                "never reaches the browser."
            )
        },
    )

    name: str
    description: str
    instruction_hint: str


class CommandsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    commands: list[CommandItem]
