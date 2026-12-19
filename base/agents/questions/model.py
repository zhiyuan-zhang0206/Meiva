from __future__ import annotations

from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict

from base.api_contracts.question import QuestionSpec


class OpenQuestion(BaseModel):
    id: int
    title: str
    content: str | None
    question: QuestionSpec


class PendingQuestion(OpenQuestion):
    created_at: AwareDatetime


class OpenQuestionsFeed(BaseModel):
    model_config = ConfigDict(extra="forbid")

    open: list[PendingQuestion]


class QuestionsChanged(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: Literal["questions_changed"]
    open: list[PendingQuestion]
