from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from base.agents.messages.quote import Quote, QuoteV2
from base.agents.upload_delivery.models import FILE_ID_PATTERN


class UploadSendRequest(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    file_ids: list[Annotated[str, Field(pattern=FILE_ID_PATTERN)]] = Field(
        min_length=1, max_length=1000
    )
    text: str = Field(default="", max_length=1_048_576)
    quote: Quote | None = None
    quote_v2: QuoteV2 | None = None
