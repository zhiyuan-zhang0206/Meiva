# meiva:link base/lm/decision/docs/decision-models.md

from __future__ import annotations

from collections.abc import Mapping

from base.lm.decision import systemone
from base.lm.decision.billed import billed_input_tokens
from base.lm.decision.http import post_json
from base.lm.decision.provider import DecisionProviderContribution
from base.lm.decision_types import (
    DecisionBinding,
    DecisionBuildContext,
    DecisionInputTooLargeError,
    DecisionModelSpec,
    DecisionResponseError,
    DecisionResult,
    Question,
)
from base.log import logger

_ENDPOINT = "https://console.nace.ai/v1/systemone"
_MODEL_MAX = "drex-max-v1.2"
_MAX_QUESTIONS = 512


class NaceBinding:
    def __init__(self, ctx: DecisionBuildContext, api_key: str) -> None:
        self._ctx = ctx
        self._api_key = api_key

    async def decide(self, state: str, questions: Mapping[str, Question]) -> DecisionResult:
        if len(questions) > _MAX_QUESTIONS:
            raise DecisionInputTooLargeError(
                f"{self._ctx.model}: Nace.AI supports at most {_MAX_QUESTIONS} questions per request"
            )
        payload = systemone.request_payload(self._ctx.model, state, questions)
        body = await post_json(self._ctx, url=_ENDPOINT, api_key=self._api_key, payload=payload)
        tokens = billed_input_tokens(body)
        answered = body.get("model")
        if answered != self._ctx.model:
            logger.warning(
                "Nace.AI answered with model {answered!r}, not the pinned {pinned!r}",
                answered=answered,
                pinned=self._ctx.model,
            )
        try:
            return DecisionResult(systemone.parse_answers(body, questions), tokens)
        except DecisionResponseError as exc:
            raise DecisionResponseError(str(exc), input_tokens=tokens) from exc


def build_nace(ctx: DecisionBuildContext) -> DecisionBinding:
    return NaceBinding(ctx, ctx.keys.require("NACE_API_KEY"))


NACE_PROVIDER = DecisionProviderContribution(
    prefix="drex-",
    display_name="Nace",
    key_env="NACE_API_KEY",
    build=build_nace,
    models={
        _MODEL_MAX: DecisionModelSpec(
            context_window=262_144,
            media_types=frozenset({"image"}),
            max_questions=_MAX_QUESTIONS,
        ),
    },
)
