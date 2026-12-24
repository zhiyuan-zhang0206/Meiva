# meiva:link base/lm/decision/providers/typesafe/docs/systemone/systemone.md

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from base.lm.decision import systemone
from base.lm.decision.billed import billed_input_tokens
from base.lm.decision.http import post_json
from base.lm.decision.provider import DecisionProviderContribution
from base.lm.decision_types import (
    DecisionBinding,
    DecisionBuildContext,
    DecisionModelSpec,
    DecisionResponseError,
    DecisionResult,
    Question,
)
from base.log import logger

from .baseten import BASETEN_PROVIDER
from .config_image import read_local_decision_config
from .liquid import LIQUID_PROVIDER
from .local_provider import local_contribution
from .nace import NACE_PROVIDER

_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
_MODEL = "jev-1.13.0"


class JevBinding:
    """One Jev request answers all questions about the state."""

    def __init__(self, ctx: DecisionBuildContext, api_key: str) -> None:
        self._ctx = ctx
        self._api_key = api_key

    async def decide(self, state: str, questions: Mapping[str, Question]) -> DecisionResult:
        payload = systemone.request_payload(self._ctx.model, state, questions)
        body = await post_json(self._ctx, url=_ENDPOINT, api_key=self._api_key, payload=payload)
        tokens = billed_input_tokens(body)
        answered = body.get("model")
        if answered != _MODEL:
            logger.warning(
                "Jev answered with model {answered!r}, not the pinned {pinned!r}",
                answered=answered,
                pinned=_MODEL,
            )
        try:
            return DecisionResult(systemone.parse_answers(body, questions), tokens)
        except DecisionResponseError as exc:
            raise DecisionResponseError(str(exc), input_tokens=tokens) from exc


def build(ctx: DecisionBuildContext) -> DecisionBinding:
    return JevBinding(ctx, ctx.keys.require("TYPESAFE_API_KEY"))


PROVIDER = DecisionProviderContribution(
    prefix="jev-",
    display_name="TypeSafe",
    key_env="TYPESAFE_API_KEY",
    build=build,
    models={
        # 32k bounds the state plus the longest single question, 64k the state plus all
        # questions; text only (https://docs.typesafe.ai/models).
        _MODEL: DecisionModelSpec(context_window=32_000, max_request_tokens=64_000),
    },
)


def decision_providers(*, home: Path) -> tuple[DecisionProviderContribution, ...]:
    """The hosted SystemOne providers plus the local service the user registered under ``home``."""
    local = local_contribution(read_local_decision_config(home=home))
    return (PROVIDER, LIQUID_PROVIDER, BASETEN_PROVIDER, NACE_PROVIDER, local)
