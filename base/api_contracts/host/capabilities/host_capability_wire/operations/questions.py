"""Requests and replies on the Host capability socket."""

from typing import Annotated, Literal

from pydantic import (
    Field,
)

from base.api_contracts.conversation.questions.ask import AskBatch
from base.api_contracts.host.capabilities.host_capability_wire import (
    SdkWire,
)


class AskUser(SdkWire):
    action: Literal["ask_user"] = "ask_user"
    operation_key: Annotated[str, Field(min_length=1, max_length=256)]
    body: AskBatch


class CloseUserQuestion(SdkWire):
    action: Literal["close_user_question"] = "close_user_question"
    id: Annotated[int, Field(gt=0, le=2**53 - 1)]


class QuestionsAsked(SdkWire):
    result: Literal["questions_asked"] = "questions_asked"
    ids: list[int]


class QuestionClosed(SdkWire):
    result: Literal["question_closed"] = "question_closed"
