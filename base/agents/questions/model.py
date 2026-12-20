from __future__ import annotations

from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict

from base.api_contracts.harness.values import OpenQuestion


class PendingQuestion(OpenQuestion):
    created_at: AwareDatetime


class OpenQuestionsFeed(BaseModel):
    model_config = ConfigDict(extra="forbid")

    open: list[PendingQuestion]


class QuestionsChanged(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: Literal["questions_changed"]
    open: list[PendingQuestion]
