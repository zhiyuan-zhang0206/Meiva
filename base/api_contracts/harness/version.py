"""ARP wire version and strict model configuration."""

from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict

from base.api_contracts.runtime_event import require_integer_version

MAX_HARNESS_FRAME_BYTES = 16 * 1024 * 1024

type HarnessVersion = Annotated[Literal[2], BeforeValidator(require_integer_version)]


class HarnessWire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class HarnessFrameModel(HarnessWire):
    version: HarnessVersion
