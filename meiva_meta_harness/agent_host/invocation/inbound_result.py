from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class HostDeliverReply(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    delivered: Literal[True]
    inbox_id: Annotated[int, Field(gt=0)]
    host: str
