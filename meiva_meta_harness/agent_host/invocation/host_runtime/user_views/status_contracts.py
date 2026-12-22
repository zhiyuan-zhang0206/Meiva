from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from base.api_contracts.agent_contract import Harness


class HostStatusAck(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    ok: Literal[True]
    node: str
    harnesses: tuple[Harness, ...]
    release: str | None
