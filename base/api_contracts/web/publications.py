from __future__ import annotations

from pydantic import BaseModel

from base.api_contracts.user_delivery import UserDeliveryMode, UserMessage


class UserMessageFeed(BaseModel):
    mode: UserDeliveryMode
    seen_id: int
    items: list[UserMessage]
