"""OpenAI provider for Meiva."""

# meiva:note
# The provider face: how a ``gpt-*`` call is built, and the contributions the plugin declares.
# The models served and the Fast service list live in sibling modules of this package, so a new
# OpenAI model adds rows there instead of growing one module past its budget. Chat prices are in
# the pricing archive.

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic import SecretStr

if TYPE_CHECKING:
    # Annotation-only (`build` return): keeps the chat-model stack off the
    # provider-registration path (exec-child boot;
    # `_TYPE_CHECKING_ALLOWED`).
    from langchain_core.language_models.chat_models import BaseChatModel

from base.api_contracts.harness.model.reasoning_effort import validate_effort
from meiva_harness.lm.compat.stop import StopCategory, StopSpec
from meiva_harness.lm.provider_api import (
    BuildContext,
    InferenceSpeed,
    ProviderBinding,
    ProviderContribution,
    with_fast_variants,
)
from meiva_harness.lm.providers.openai.fast_services import FAST_MODELS, FAST_TPS
from meiva_harness.lm.providers.openai.models import EFFORT_LEVELS, MODELS


class OpenAIServiceTier(StrEnum):
    """Service receipts supported for an explicitly requested Fast call."""

    DEFAULT = "default"
    FAST = "fast"
    PRIORITY = "priority"


def served_speed(metadata: Mapping[str, object]) -> InferenceSpeed | None:
    """GPT-5.6 reports priority for Fast; ramp-rate downgrades report default."""
    match metadata.get("service_tier"):
        case OpenAIServiceTier.DEFAULT:
            return InferenceSpeed.STANDARD
        case OpenAIServiceTier.FAST | OpenAIServiceTier.PRIORITY:
            return InferenceSpeed.FAST
        case _:
            return None


def build(ctx: BuildContext) -> BaseChatModel:
    """gpt-* branch: ChatOpenAI on the Responses API. `reasoning.{effort,
    summary}` returns the reasoning summary as a canonical block; a
    caller disabling thinking drops to effort "none". (The Chat
    Completions path returns zero reasoning.)"""
    from langchain_openai import ChatOpenAI

    from meiva_harness.lm.compat.provider_sdks.usage_frames import openai_usage_apart

    # Direct construction keeps this SDK-specific path explicit.
    api_key = ctx.keys.require("OPENAI_API_KEY")
    # The Chat Completions path returns zero reasoning. The Responses API
    # with `reasoning.{effort,summary}` returns the model's reasoning
    # summary as a `{"type":"reasoning","summary":[{"type":"summary_text",
    # "text":...}]}` content block, streamed incrementally — the streaming
    # fan-out and timeline pull the visible text out of summary[].text
    # (folded to the canonical `thinking` shape by meiva_harness.lm.reasoning).
    #
    # effort must be set: the model's default reasoning effort is too low
    # to emit a summary, so `summary="auto"` alone yields zero reasoning
    # every turn (verified empirically). "medium" reliably surfaces a
    # summary; raw chain of thought stays provider-hidden, only the summary
    # is exposed. A caller disabling thinking (short-text paths) drops to
    # effort "none". Tool-call args still stream through `tool_call_chunks`,
    # so code rendering is unaffected by the API switch.
    thinking_disabled = ctx.thinking is not None and ctx.thinking.get("type") == "disabled"
    gpt_effort = "none" if thinking_disabled else (ctx.resolved_effort or "medium")
    model_levels = ctx.spec.effort_levels if ctx.spec is not None else None
    if thinking_disabled and model_levels is not None and "none" not in model_levels:
        # The binary thinking switch asks for the cheapest supported mode;
        # it is distinct from an explicit effort selection, which never remaps.
        gpt_effort = model_levels[0]
    # Validate the model's declared effort vocabulary (per-model
    # ModelSpec.effort_levels). GPT-6 Astra rejects "none" and "minimal";
    # GPT-6 Sol and Luna accept "none" but reject "minimal" (live-checked
    # 2026-09-25). An unsupported explicit effort raises. Models
    # without a declared vocabulary keep the historic verbatim passthrough.
    if model_levels is not None:
        gpt_effort = validate_effort(gpt_effort, model_levels, target=ctx.model)
    gpt_reasoning: dict[str, str] = (
        {"effort": gpt_effort} if thinking_disabled else {"effort": gpt_effort, "summary": "auto"}
    )
    model = ChatOpenAI(
        model=(ctx.spec.fast_of if ctx.spec and ctx.spec.fast_of else ctx.model),
        api_key=SecretStr(api_key),
        use_responses_api=True,
        reasoning=gpt_reasoning,
        service_tier="fast" if ctx.spec and ctx.spec.fast_of else "default",
        disable_streaming=ctx.disable_streaming,
        timeout=ctx.timeout,
    )
    return openai_usage_apart(model)


PROVIDER = ProviderContribution(
    binding=ProviderBinding(
        prefix="gpt-",
        display_name="OpenAI",
        key_env="OPENAI_API_KEY",
        build=build,
        effort_levels=EFFORT_LEVELS,
        vision=True,
        served_speed=served_speed,
        stop_spec=StopSpec(
            "openai",
            "finish_reason",
            frozenset({"stop", "tool_calls", "function_call"}),
            frozenset({"length"}),
            status_key="status",
            status_map={
                "completed": StopCategory.NORMAL,
                "incomplete": StopCategory.TRUNCATED,
            },
        ),
    ),
    models=MODELS,
)


# Standard and independently priced Fast inference services.
PROVIDERS = (with_fast_variants(PROVIDER, FAST_MODELS, reference_tps=FAST_TPS),)
