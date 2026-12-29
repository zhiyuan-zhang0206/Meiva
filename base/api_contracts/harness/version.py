"""ARP wire version and strict model configuration."""

from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from base.api_contracts.runtime.events import require_integer_version

MAX_HARNESS_FRAME_BYTES = 16 * 1024 * 1024

type HarnessVersion = Annotated[Literal[3], BeforeValidator(require_integer_version)]


type Nonempty = Annotated[str, Field(min_length=1)]

ARP_CONFIG = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class HarnessWire(BaseModel):
    model_config = ARP_CONFIG
