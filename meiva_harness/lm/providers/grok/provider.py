"""Grok models on the OpenAI-compatible Responses API."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import SecretStr

if TYPE_CHECKING:
    from langchain_core.language_models.chat_models import BaseChatModel

from base.api_contracts.harness.model.model_catalog import ModelSpec, ModelTuning
from base.api_contracts.harness.model.reasoning_effort import validate_effort
from meiva_harness.lm.provider_api import BuildContext, ProviderBinding, ProviderContribution

_KEY_ENV = "XAI_API_KEY"


def build(ctx: BuildContext) -> BaseChatModel:
    from meiva_harness.lm.compat.provider_sdks.openai_chat import OpenAIChat

    api_key = ctx.keys.require(_KEY_ENV)
    spec = ctx.spec
    if spec is None or spec.effort_levels is None:
        raise ValueError(
            f"unknown Grok model {ctx.model!r}; expected one of {ctx.provider_model_ids}"
        )

    thinking_disabled = ctx.thinking is not None and ctx.thinking["type"] == "disabled"
    # Grok requires reasoning. The binary switch uses the least expensive supported effort.
    effort = (
        spec.effort_levels[0]
        if thinking_disabled
        else (ctx.resolved_effort or spec.tuning.reasoning_effort)
    )
    reasoning = {} if thinking_disabled else {"summary": "auto"}
    if effort:
        reasoning["effort"] = validate_effort(effort, spec.effort_levels, target=ctx.model)
    headers = {"x-grok-conv-id": ctx.prompt_cache_key} if ctx.prompt_cache_key else None
    return OpenAIChat(
        model=ctx.model,
        api_key=SecretStr(api_key),
        base_url="https://api.grok.com/v1",
        use_responses_api=True,
        reasoning=reasoning,
        store=False,
        include=["reasoning.encrypted_content"],
        default_headers=headers,
        disable_streaming=ctx.disable_streaming,
        timeout=ctx.timeout,
    )


PROVIDERS = (
    ProviderContribution(
        binding=ProviderBinding(
            prefix="grok-",
            display_name="Grok",
            key_env=_KEY_ENV,
            build=build,
            vision=True,
        ),
        models={
            "grok-4.7": ModelSpec(
                provider="grok",
                spawnable=True,
                context_window=500_000,
                knowledge_cutoff="2026-05",
                effort_levels=("low", "medium", "high", "xhigh"),
                thinking_always_on=True,
                media_types=frozenset({"image"}),
                tuning=ModelTuning(reasoning_effort="high"),
            ),
            "grok-5-beta": ModelSpec(
                provider="grok",
                # API access is granted per enterprise team. The vendor checks the credential.
                spawnable=True,
                context_window=576_000,
                max_output_tokens=128_000,
                effort_levels=("low", "medium", "high", "max"),
                thinking_always_on=True,
                media_types=frozenset({"image"}),
                tuning=ModelTuning(reasoning_effort="medium"),
            ),
        },
    ),
)
