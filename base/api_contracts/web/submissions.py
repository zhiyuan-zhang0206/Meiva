"""JSON request bodies accepted at the browser edge."""

from typing import Annotated, Final, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictStr,
    TypeAdapter,
    model_validator,
)

from base.api_contracts.conversation.ask import AnswerQuestions
from base.api_contracts.conversation.inbox_delivery import StrictInboxDelivery

MAX_LABEL_LENGTH = 256


def _checked(value: object) -> object:
    if not isinstance(value, str):
        return value
    text = value.strip()
    if any(not char.isprintable() for char in text):
        raise ValueError("a label holds no control characters or line breaks")
    return text


# The text a user sets; the empty string clears the label.
type LabelText = Annotated[
    str, Field(strict=True, max_length=MAX_LABEL_LENGTH), BeforeValidator(_checked)
]

# A non-empty label required at agent creation and identity claim boundaries.
type RequiredLabel = Annotated[
    str,
    Field(strict=True, min_length=1, max_length=MAX_LABEL_LENGTH, pattern=r"\S"),
    BeforeValidator(_checked),
]

REQUIRED_LABEL_ADAPTER: Final[TypeAdapter[RequiredLabel]] = TypeAdapter(RequiredLabel)


class BrowserInboxBody[Quote, Attachments: tuple[UUID, ...]](BaseModel):
    # FastAPI passes decoded JSON, so AttachmentIds reads the array and UUID strings.
    model_config = ConfigDict(extra="forbid")

    operation_key: Annotated[StrictStr, Field(min_length=1)]
    content: StrictStr
    quote: Quote | None = None
    delivery: StrictInboxDelivery | None = None
    attachment_ids: Annotated[Attachments, Field(default_factory=tuple)]

    @model_validator(mode="after")
    def require_input(self) -> Self:
        if not self.content and not self.attachment_ids:
            raise ValueError("A Chat send requires text or attachments")
        return self


class QuestionSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    operation_key: Annotated[str, Field(min_length=1)]
    answers: AnswerQuestions


class MoveSubmission(BaseModel):
    """Move an Agent to another Host, or finish or cancel an unfinished move."""

    model_config = ConfigDict(extra="forbid", strict=True)

    to: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    message: Annotated[str, Field(min_length=1, max_length=4000)] | None = None
    """Why it moves; omitted to finish a committed move with the one it was committed with."""
    cancel: bool = False


class LabelSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    label: LabelText
