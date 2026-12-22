# meiva:link base/lm/decision/docs/decision-models.md

from __future__ import annotations

from collections.abc import Mapping

from base.lm.decision import systemone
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
from base.lm.pricing.catalog import PriceRates
from base.log import logger

_ENDPOINT = "https://api.liquid.ai/decisions/v1/systemone"
_MODEL_ULTRA = "liquid-d1.2-ultra"
_MODEL_STANDARD = "liquid-d1.2"
_WIRE_MODELS: Mapping[str, str] = {
    _MODEL_ULTRA: "d1.2-ultra",
    _MODEL_STANDARD: "d1.2",
}
_MAX_QUESTIONS = 128


class LiquidBinding:
    def __init__(self, ctx: DecisionBuildContext, api_key: str) -> None:
        self._ctx = ctx
        self._api_key = api_key
        self._wire_model = _WIRE_MODELS[ctx.model]

    async def decide(self, state: str, questions: Mapping[str, Question]) -> DecisionResult:
        if len(questions) > _MAX_QUESTIONS:
            raise DecisionInputTooLargeError(
                f"{self._ctx.model}: Liquid AI supports at most {_MAX_QUESTIONS} questions per request"
            )
        payload = systemone.request_payload(self._wire_model, state, questions)
        body = await post_json(self._ctx, url=_ENDPOINT, api_key=self._api_key, payload=payload)
        tokens = systemone.input_tokens(body)
        answered = body.get("model")
        if answered != self._wire_model:
            logger.warning(
                "Liquid AI answered with model {answered!r}, not the requested {requested!r}",
                answered=answered,
                requested=self._wire_model,
            )
        try:
            return DecisionResult(systemone.parse_answers(body, questions), tokens)
        except DecisionResponseError as exc:
            raise DecisionResponseError(str(exc), input_tokens=tokens) from exc


def build_liquid(ctx: DecisionBuildContext) -> DecisionBinding:
    return LiquidBinding(ctx, ctx.keys.require("LIQUID_API_KEY"))


LIQUID_PROVIDER = DecisionProviderContribution(
    prefix="liquid-",
    display_name="Liquid",
    key_env="LIQUID_API_KEY",
    build=build_liquid,
    models={
        _MODEL_ULTRA: DecisionModelSpec(
            context_window=65_536,
            media_types=frozenset({"image", "audio"}),
            max_questions=_MAX_QUESTIONS,
        ),
        _MODEL_STANDARD: DecisionModelSpec(
            context_window=65_536,
            media_types=frozenset({"image", "audio"}),
            max_questions=_MAX_QUESTIONS,
        ),
    },
    pricing={
        _MODEL_ULTRA: PriceRates(
            cache_miss=0.042,
            cache_hit=0.042,
            output=0.0,
            source_url="https://docs.liquid.ai/lfm/models/d1",
            source_checked_at="2026-11-29",
            vendor="liquid",
        ),
        _MODEL_STANDARD: PriceRates(
            cache_miss=0.02,
            cache_hit=0.02,
            output=0.0,
            source_url="https://docs.liquid.ai/lfm/models/d1",
            source_checked_at="2026-11-29",
            vendor="liquid",
        ),
    },
)
