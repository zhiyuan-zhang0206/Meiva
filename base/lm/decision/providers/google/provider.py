# meiva:note
# Gemini Decisions API: one text input and typed questions, no generated output.
#
# Wire schema verified against Google's python-genai decisions resource and a synthetic
# live request. API keys use x-goog-api-key, never an OAuth bearer or URL query.

from __future__ import annotations

from collections.abc import Mapping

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

from . import protocol

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"
MODEL = "gemini-decision-2"
MODEL_V1 = "gemini-decision-1"
_MAX_QUESTIONS = 1000
_DECISION_SPEC = DecisionModelSpec(
    context_window=256_000,
    media_types=frozenset({"image", "audio", "video", "pdf"}),
    max_questions=_MAX_QUESTIONS,
)


class GeminiDecisionBinding:
    # meiva:note
    # An authenticated, single-request decision client.

    def __init__(self, ctx: DecisionBuildContext) -> None:
        self._ctx = ctx
        self._key = ctx.keys.require("GEMINI_API_KEY")

    async def decide(self, state: str, questions: Mapping[str, Question]) -> DecisionResult:
        if len(questions) > _MAX_QUESTIONS:
            raise DecisionInputTooLargeError(
                f"Gemini Decisions supports at most {_MAX_QUESTIONS} questions per request"
            )
        encoded = protocol.encode_questions(questions)
        body = await post_json(
            self._ctx,
            url=ENDPOINT,
            api_key=None,
            headers={"x-goog-api-key": self._key},
            payload={
                "model": self._ctx.model,
                "input": [{"type": "text", "text": state}],
                "questions": encoded.payload,
            },
        )
        tokens = protocol.input_tokens(body)
        try:
            return DecisionResult(protocol.parse_answers(body, encoded), tokens)
        except DecisionResponseError as exc:
            raise DecisionResponseError(str(exc), input_tokens=tokens) from exc


def build(ctx: DecisionBuildContext) -> DecisionBinding:
    # meiva:note
    # Build without contacting the provider; require its existing Gemini key.
    return GeminiDecisionBinding(ctx)


DECISION_PROVIDER = DecisionProviderContribution(
    prefix="gemini-",
    display_name="Google",
    key_env="GEMINI_API_KEY",
    build=build,
    models={
        MODEL: _DECISION_SPEC,
        MODEL_V1: _DECISION_SPEC,
    },
    pricing={
        MODEL: PriceRates(
            cache_miss=0.10,
            cache_hit=0.10,
            output=0.0,
            source_url=(
                "https://blog.google/innovation-and-ai/technology/developers-tools/gemini-decisions-api/"
            ),
            source_checked_at="2026-12-16",
            vendor="google",
        ),
        MODEL_V1: PriceRates(
            cache_miss=0.10,
            cache_hit=0.10,
            output=0.0,
            source_url=(
                "https://blog.google/innovation-and-ai/technology/developers-tools/gemini-decisions-api/"
            ),
            source_checked_at="2026-11-12",
            vendor="google",
        ),
    },
)
