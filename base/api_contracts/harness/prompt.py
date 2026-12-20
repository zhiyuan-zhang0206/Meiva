"""Plain inputs and rendered text for MH-backed external prompt operations."""

from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, JsonValue, model_validator

from base.api_contracts.agent_contract import Harness
from base.api_contracts.harness.notes import HostedContextFrame
from base.api_contracts.harness.version import HarnessVersion, HarnessWire


class PromptFacts(HarnessWire):
    agent: UUID
    alias: int | None
    label: str | None
    node: str
    harness: Harness
    model: str
    effort: str | None
    workspace: Path
    meiva_home: Path
    host_home: Path
    user_home: Path
    settings: dict[str, JsonValue]
    hosted_context: HostedContextFrame | None
    now: AwareDatetime
    timezone: str
    timestamps_enabled: bool

    @model_validator(mode="after")
    def validate_paths(self) -> Self:
        if not all(
            path.is_absolute()
            for path in (self.workspace, self.meiva_home, self.host_home, self.user_home)
        ):
            raise ValueError("Prompt paths must be absolute")
        return self


class RenderPrompt(HarnessWire):
    version: HarnessVersion
    type: Literal["render_prompt"]
    facts: PromptFacts


class RecallPrompt(HarnessWire):
    version: HarnessVersion
    type: Literal["recall"]
    facts: PromptFacts
    text: str
    source: str
    history: tuple[str, ...]
    prompted: tuple[str, ...]
    credentials_file: Path | None
    credentials_uid: Annotated[int, Field(ge=0)] | None

    @model_validator(mode="after")
    def validate_credentials(self) -> Self:
        if (self.credentials_file is None) != (self.credentials_uid is None):
            raise ValueError("Recall credential locator requires both path and owner")
        if self.credentials_file is not None and not self.credentials_file.is_absolute():
            raise ValueError("Recall credential path must be absolute")
        return self


type PromptRequest = Annotated[RenderPrompt | RecallPrompt, Field(discriminator="type")]


class PromptResult(HarnessWire):
    version: HarnessVersion
    type: Literal["prompt_result"]
    notes: tuple[str, ...]
    identifiers: tuple[str, ...]
