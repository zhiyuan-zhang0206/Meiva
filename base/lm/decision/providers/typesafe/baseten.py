# meiva:link base/lm/decision/docs/decision-models.md

from __future__ import annotations

from collections.abc import Mapping

from base.lm.decision import systemone
from base.lm.decision.http import post_json
from base.lm.decision.provider import DecisionProviderContribution
from base.lm.decision_types import (
    Choice,
    DecisionBinding,
    DecisionBuildContext,
    DecisionInputTooLargeError,
    DecisionModelSpec,
    DecisionResponseError,
    DecisionResult,
    Question,
    YesNo,
)
from base.lm.pricing.catalog import PriceRates

_ENDPOINT = "https://inference.baseten.co/v1/systemone"
_MODEL_BISON = "baseten-bison-1"
_WIRE_MODELS: Mapping[str, str] = {
    _MODEL_BISON: "decision-models/baseten-bison-latest",
}
_MAX_OPTIONS = 512
_MAX_YES_NO_QUESTIONS = _MAX_OPTIONS // 2


def _option_count(questions: Mapping[str, Question]) -> int:
    total = 0
    for question in questions.values():
        if isinstance(question, YesNo):
            total += 2
        elif isinstance(question, Choice):
            total += len(question.options)
        else:
            total += len(question.scale)
    return total


class BasetenBinding:
    def __init__(self, ctx: DecisionBuildContext, api_key: str) -> None:
        self._ctx = ctx
        self._api_key = api_key
        self._wire_model = _WIRE_MODELS[ctx.model]

    async def decide(self, state: str, questions: Mapping[str, Question]) -> DecisionResult:
        options = _option_count(questions)
        if options > _MAX_OPTIONS:
            raise DecisionInputTooLargeError(
                f"{self._ctx.model}: request has {options} total options, over Baseten's "
                f"{_MAX_OPTIONS}-option limit"
            )
        payload = systemone.request_payload(self._wire_model, state, questions)
        body = await post_json(self._ctx, url=_ENDPOINT, api_key=self._api_key, payload=payload)
        tokens = systemone.input_tokens(body)
        try:
            return DecisionResult(systemone.parse_answers(body, questions), tokens)
        except DecisionResponseError as exc:
            raise DecisionResponseError(str(exc), input_tokens=tokens) from exc


def build_baseten(ctx: DecisionBuildContext) -> DecisionBinding:
    return BasetenBinding(ctx, ctx.keys.require("BASETEN_API_KEY"))


BASETEN_PROVIDER = DecisionProviderContribution(
    prefix="baseten-",
    display_name="Baseten",
    key_env="BASETEN_API_KEY",
    build=build_baseten,
    models={
        _MODEL_BISON: DecisionModelSpec(
            context_window=131_072,
            media_types=frozenset({"image"}),
            max_questions=_MAX_YES_NO_QUESTIONS,
        ),
    },
    pricing={
        _MODEL_BISON: PriceRates(
            cache_miss=0.10,
            cache_hit=0.10,
            output=0.0,
            source_url="https://www.baseten.co/library/bison-1/",
            source_checked_at="2026-11-29",
            vendor="baseten",
        ),
    },
)
