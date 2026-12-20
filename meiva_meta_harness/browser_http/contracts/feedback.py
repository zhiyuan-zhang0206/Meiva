from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator


class FeedbackOutcome(StrEnum):
    ACCEPTED = "accepted"
    EDITED = "edited"
    REJECTED = "rejected"


class SuggestionFeedback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    offer_id: int = Field(gt=0)
    candidate_index: int = Field(ge=0)
    outcome: FeedbackOutcome
    sent_text: str | None = Field(default=None, max_length=100_000)

    @model_validator(mode="after")
    def check_sent_text(self) -> SuggestionFeedback:
        if self.outcome is FeedbackOutcome.REJECTED:
            if self.sent_text is not None:
                raise ValueError("rejection carries no sent text")
        elif self.sent_text is None or not self.sent_text.strip():
            raise ValueError("acceptance or edit requires the sent text")
        return self
