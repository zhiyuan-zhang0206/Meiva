# meiva:note
# The Google Gemini provider (`meiva_harness/lm/providers/google/provider.py`) constructs `ChatGoogleGenerativeAI` with `GEMINI_API_KEY` and passes `temperature=None` on every request so deprecated sampling parameters (`temperature`, `top_p`, `top_k`) are never sent, regardless of whether the model id is version-numbered (`gemini-4-argon`, `gemini-3.8-flash`) or an alias (`gemini-flash-lite-latest`). Deprecated `gemini-3.5-flash` and `gemini-3.7-flash` remain spawnable for existing agent configurations while declaring `superseded_by="gemini-3.8-flash"` to hide them in the spawn picker. Thinking depth maps through `thinking_level` (`media_thinking_level` on the media path, lowest declared rung plus `include_thoughts=False` when disabled on models that declare `effort_levels`, or `validate_effort` against the model's rungs), while models without `effort_levels` log a warning and omit thinking parameters when disabled. Promotional pricing periods activate price increases at the earliest global occurrence of the calendar date (UTC+14). `gemini-4-argon` pins `llm_stream_ttft_timeout_seconds=90.0` because two silent stretches share the 30s shared floor: Gemini emits no protocol preamble before its first thought/content chunk, and google-genai retries a 429/503 internally (6 attempts, ~31s of exponential backoff) emitting no bytes either, so a throttled-but-healthy request looks exactly like a hung one at 30s.
# meiva:link meiva_harness/lm/providers/README.md
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from google.genai.types import MediaResolution
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_google_genai import ChatGoogleGenerativeAI

from loguru import logger
from pydantic import SecretStr

from base.api_contracts.harness.model.model_catalog import ModelSpec, ModelTuning
from base.api_contracts.harness.model.reasoning_effort import validate_effort
from meiva_harness.lm.compat.stop import StopSpec
from meiva_harness.lm.provider_api import (
    BuildContext,
    PricePeriod,
    PriceRates,
    PriceTier,
    ProviderBinding,
    ProviderContribution,
)

from .decision import DECISION_PROVIDER

_GEMINI_EFFORT_LEVELS = ("minimal", "low", "medium", "high")


def _thinking_level(ctx: BuildContext, *, thinking_disabled: bool) -> str | None:
    thinking_level: str | None = None
    if ctx.media_thinking_level is not None:
        return ctx.media_thinking_level
    if thinking_disabled:
        spec = ctx.spec
        if spec is not None and spec.effort_levels is not None:
            thinking_level = spec.effort_levels[0] if spec.effort_levels else "minimal"
        else:
            logger.warning(
                f"{ctx.model} does not support the thinking_level vocabulary; "
                f"thinking={{'type': 'disabled'}} ignored"
            )
    if ctx.resolved_effort and not thinking_disabled:
        spec = ctx.spec
        levels = (
            spec.effort_levels
            if spec is not None and spec.effort_levels
            else (ctx.effort_levels if ctx.effort_levels is not None else _GEMINI_EFFORT_LEVELS)
        )
        thinking_level = validate_effort(
            ctx.resolved_effort,
            levels,
            target="gemini",
        )
    return thinking_level


def _media_resolution(setting: str | None) -> MediaResolution | None:
    # meiva:note
    # `google.genai` costs ~300ms to import and the enum is only needed when a media resolution is
    # configured, so it loads here rather than with this module. Every exec child imports this
    # provider (the model catalog is built at boot) and never calls a model, so a module-level
    # import put that cost on each `execute_code` call. See
    # `docs/conventions/import-layering.md`.
    #
    # It loads through `meiva_harness.lm.compat.provider_sdks.genai_sdk`: a provider build runs wherever its caller
    # runs, and a thread that entered this SDK while another one was still importing it failed the
    # import instead of waiting.
    from meiva_harness.lm.compat.provider_sdks.genai_sdk import genai

    if setting is None:
        return None
    resolution = genai.types.MediaResolution
    resolutions = {
        "low": resolution.MEDIA_RESOLUTION_LOW,
        "medium": resolution.MEDIA_RESOLUTION_MEDIUM,
        "high": resolution.MEDIA_RESOLUTION_HIGH,
    }
    try:
        return resolutions[setting]
    except KeyError:
        raise ValueError(
            f"media_resolution must be one of {sorted(resolutions)}, got {setting!r}"
        ) from None


def build(ctx: BuildContext) -> BaseChatModel:
    return build_gemini(ctx, api_key=ctx.keys.require("GEMINI_API_KEY"))


def build_gemini(ctx: BuildContext, *, api_key: str) -> ChatGoogleGenerativeAI:
    from langchain_google_genai import ChatGoogleGenerativeAI

    thinking_disabled = ctx.thinking is not None and ctx.thinking.get("type") == "disabled"
    thinking_level = _thinking_level(ctx, thinking_disabled=thinking_disabled)
    if ctx.media_thinking_level is not None:
        include_thoughts: bool | None = None
    elif thinking_disabled and thinking_level is None:
        include_thoughts = None
    else:
        include_thoughts = not thinking_disabled
    # meiva:note
    # `media_resolution` and `base_url` are passed as `None` when unset because that is the field
    # default, which keeps the call free of a `**kwargs` bag whose `Any` values would turn every
    # constructor argument into an untyped one.
    return ChatGoogleGenerativeAI(
        model=ctx.model,
        google_api_key=SecretStr(api_key),
        include_thoughts=include_thoughts,
        thinking_level=thinking_level,
        disable_streaming=ctx.disable_streaming,
        timeout=ctx.timeout,
        temperature=None,
        media_resolution=_media_resolution(ctx.media_resolution),
        base_url=ctx.base_url,
    )


PROVIDER = ProviderContribution(
    binding=ProviderBinding(
        prefix="gemini-",
        display_name="Google",
        key_env="GEMINI_API_KEY",
        build=build,
        effort_levels=_GEMINI_EFFORT_LEVELS,
        vision=True,
        stop_spec=StopSpec(
            "google_genai",
            "finish_reason",
            frozenset({"STOP"}),
            frozenset({"MAX_TOKENS"}),
        ),
    ),
    models={
        "gemini-3.8-flash": ModelSpec(
            provider="gemini",
            spawnable=True,
            context_window=1_048_576,
            knowledge_cutoff="2026-03",
            effort_levels=("low", "medium", "high"),
            tuning=ModelTuning(
                reasoning_effort="medium",
            ),
            media_types=frozenset({"image", "pdf", "audio", "video"}),
        ),
        "gemini-3.7-flash": ModelSpec(
            provider="gemini",
            spawnable=True,
            superseded_by="gemini-3.8-flash",
            context_window=1_048_576,
            knowledge_cutoff="2026-03",
            effort_levels=("minimal", "low", "medium", "high"),
            tuning=ModelTuning(reasoning_effort="medium"),
            media_types=frozenset({"image", "pdf", "audio", "video"}),
        ),
        "gemini-3.5-flash": ModelSpec(
            provider="gemini",
            spawnable=True,
            superseded_by="gemini-3.8-flash",
            context_window=1_048_576,
            knowledge_cutoff="2025-01",
            effort_levels=("minimal", "low", "medium", "high"),
            tuning=ModelTuning(
                reasoning_effort="medium",
            ),
            media_types=frozenset({"image", "pdf", "audio", "video"}),
        ),
        "gemini-flash-lite-latest": ModelSpec(
            provider="gemini",
            spawnable=True,
            context_window=1_048_576,
            knowledge_cutoff="2026-03",
            effort_levels=("minimal", "low", "medium", "high"),
            tuning=ModelTuning(reasoning_effort="minimal"),
            media_types=frozenset({"image", "pdf", "audio", "video"}),
        ),
        "gemini-3.1-pro-preview": ModelSpec(
            provider="gemini",
            spawnable=True,
            context_window=1_048_576,
            knowledge_cutoff="2025-01",
            effort_levels=("low", "medium", "high"),
            tuning=ModelTuning(
                reasoning_effort="high",
                llm_retry_max_attempts=10,
                llm_stream_ttft_timeout_seconds=90.0,
            ),
            media_types=frozenset({"image", "pdf", "audio", "video"}),
        ),
        "gemini-4-argon": ModelSpec(
            provider="gemini",
            spawnable=True,
            context_window=1_048_576,
            knowledge_cutoff="2026-03",
            effort_levels=("low", "medium", "high"),
            tuning=ModelTuning(
                reasoning_effort="medium",
                llm_stream_ttft_timeout_seconds=90.0,
            ),
            media_types=frozenset({"image", "pdf", "audio", "video"}),
        ),
        "gemini-4-carbon": ModelSpec(
            provider="gemini",
            spawnable=True,
            context_window=1_048_576,
            knowledge_cutoff="2026-03",
            effort_levels=("low", "medium", "high"),
            tuning=ModelTuning(
                reasoning_effort="medium",
                llm_stream_ttft_timeout_seconds=90.0,
            ),
            media_types=frozenset({"image", "pdf", "audio", "video"}),
        ),
        "gemini-4-hydrogen": ModelSpec(
            provider="gemini",
            spawnable=True,
            superseded_by="gemini-helium",
            context_window=1_048_576,
            knowledge_cutoff="2026-03",
            # meiva:note
            # Google documents an `xhigh` rung for Hydrogen on the Interactions API and `agy`,
            # while `ChatGoogleGenerativeAI.thinking_level` validates `minimal|low|medium|high`
            # only; native sessions cap at `high` and Antigravity probes `xhigh` from `agy models`.
            effort_levels=("low", "medium", "high"),
            tuning=ModelTuning(
                reasoning_effort="high",
                llm_stream_ttft_timeout_seconds=90.0,
            ),
            media_types=frozenset({"image", "pdf", "audio", "video"}),
        ),
        "gemini-helium": ModelSpec(
            provider="gemini",
            spawnable=True,
            context_window=1_048_576,
            knowledge_cutoff="2026-03",
            # meiva:note
            # Google documents `minimal` through `xhigh` (default `high`); the same
            # `ChatGoogleGenerativeAI.thinking_level` ceiling as Hydrogen caps native sessions at
            # `high` (checked 2026-12-22).
            # https://aistudio.google.com/docs/models/gemini-helium
            effort_levels=("minimal", "low", "medium", "high"),
            tuning=ModelTuning(
                reasoning_effort="high",
                llm_stream_ttft_timeout_seconds=90.0,
            ),
            media_types=frozenset({"image", "pdf", "audio", "video"}),
        ),
        "gemini-4-neon": ModelSpec(
            provider="gemini",
            spawnable=True,
            context_window=1_048_576,
            knowledge_cutoff="2026-03",
            # meiva:note
            # Google documents an `xhigh` rung for Neon on the Interactions API and `agy`,
            # while `ChatGoogleGenerativeAI.thinking_level` validates `minimal|low|medium|high`
            # only; native sessions cap at `high` and Antigravity probes `xhigh` from `agy models`.
            effort_levels=("low", "medium", "high"),
            tuning=ModelTuning(
                reasoning_effort="high",
                llm_stream_ttft_timeout_seconds=90.0,
            ),
            media_types=frozenset({"image", "pdf", "audio", "video"}),
        ),
    },
    pricing={
        "gemini-3.8-flash": PriceRates(
            cache_miss=0.75,
            cache_hit=0.075,
            output=3.75,
            source_url="https://ai.google.dev/gemini-api/docs/pricing",
            source_checked_at="2026-09-03",
            vendor="google",
            periods=(
                PricePeriod(
                    effective_from=None,
                    effective_until="2026-12-31T10:00:00Z",
                    tiers=(
                        PriceTier(
                            input_tokens_min=0,
                            input_tokens_max=None,
                            cache_miss="0.75",
                            cache_hit="0.075",
                            output="3.75",
                        ),
                    ),
                ),
                PricePeriod(
                    effective_from="2026-12-31T10:00:00Z",
                    effective_until=None,
                    tiers=(
                        PriceTier(
                            input_tokens_min=0,
                            input_tokens_max=None,
                            cache_miss="1.50",
                            cache_hit="0.15",
                            output="7.50",
                        ),
                    ),
                ),
            ),
        ),
        "gemini-3.7-flash": PriceRates(
            cache_miss=0.75,
            cache_hit=0.075,
            output=3.75,
            source_url="https://ai.google.dev/gemini-api/docs/pricing",
            source_checked_at="2026-08-18",
            vendor="google",
            periods=(
                PricePeriod(
                    effective_from=None,
                    effective_until="2026-12-31T10:00:00Z",
                    tiers=(
                        PriceTier(
                            input_tokens_min=0,
                            input_tokens_max=None,
                            cache_miss="0.75",
                            cache_hit="0.075",
                            output="3.75",
                        ),
                    ),
                ),
                PricePeriod(
                    effective_from="2026-12-31T10:00:00Z",
                    effective_until=None,
                    tiers=(
                        PriceTier(
                            input_tokens_min=0,
                            input_tokens_max=None,
                            cache_miss="1.50",
                            cache_hit="0.15",
                            output="7.50",
                        ),
                    ),
                ),
            ),
        ),
        "gemini-3.5-flash": PriceRates(
            cache_miss=1.5,
            cache_hit=0.15,
            output=9.0,
            source_url="https://ai.google.dev/gemini-api/docs/pricing",
            source_checked_at="2026-06-27",
            vendor="google",
        ),
        "gemini-flash-lite-latest": PriceRates(
            cache_miss=0.30,
            cache_hit=0.03,
            output=2.50,
            source_url="https://ai.google.dev/gemini-api/docs/pricing",
            source_checked_at="2026-09-10",
            vendor="google",
        ),
        "gemini-3.1-pro-preview": PriceRates(
            cache_miss=2.0,
            cache_hit=0.2,
            output=12.0,
            source_url="https://ai.google.dev/gemini-api/docs/pricing",
            source_checked_at="2026-06-27",
            vendor="google",
            periods=(
                PricePeriod(
                    effective_from=None,
                    effective_until=None,
                    tiers=(
                        PriceTier(
                            input_tokens_min=0,
                            input_tokens_max=200000,
                            cache_miss="2.0",
                            cache_hit="0.2",
                            output="12.0",
                        ),
                        PriceTier(
                            input_tokens_min=200001,
                            input_tokens_max=None,
                            cache_miss="4.0",
                            cache_hit="0.4",
                            output="18.0",
                        ),
                    ),
                ),
            ),
        ),
        "gemini-4-argon": PriceRates(
            cache_miss=4.0,
            cache_hit=0.20,
            output=20.0,
            source_url="https://ai.google.dev/gemini-api/docs/pricing",
            source_checked_at="2026-10-14",
            vendor="google",
            periods=(
                PricePeriod(
                    effective_from=None,
                    effective_until="2026-11-30T10:00:00Z",
                    tiers=(
                        PriceTier(
                            input_tokens_min=0,
                            input_tokens_max=None,
                            cache_miss="2.0",
                            cache_hit="0.10",
                            output="10.0",
                        ),
                    ),
                ),
                PricePeriod(
                    effective_from="2026-11-30T10:00:00Z",
                    effective_until=None,
                    tiers=(
                        PriceTier(
                            input_tokens_min=0,
                            input_tokens_max=None,
                            cache_miss="4.0",
                            cache_hit="0.20",
                            output="20.0",
                        ),
                    ),
                ),
            ),
        ),
        "gemini-4-carbon": PriceRates(
            cache_miss=4.0,
            cache_hit=0.20,
            output=20.0,
            source_url="https://ai.google.dev/gemini-api/docs/pricing",
            source_checked_at="2026-11-16",
            vendor="google",
            periods=(
                PricePeriod(
                    effective_from=None,
                    effective_until="2026-11-30T10:00:00Z",
                    tiers=(
                        PriceTier(
                            input_tokens_min=0,
                            input_tokens_max=None,
                            cache_miss="2.0",
                            cache_hit="0.10",
                            output="10.0",
                        ),
                    ),
                ),
                PricePeriod(
                    effective_from="2026-11-30T10:00:00Z",
                    effective_until=None,
                    tiers=(
                        PriceTier(
                            input_tokens_min=0,
                            input_tokens_max=None,
                            cache_miss="4.0",
                            cache_hit="0.20",
                            output="20.0",
                        ),
                    ),
                ),
            ),
        ),
        "gemini-4-hydrogen": PriceRates(
            cache_miss=1.50,
            cache_hit=0.075,
            output=7.50,
            source_url="https://ai.google.dev/gemini-api/docs/pricing",
            source_checked_at="2026-11-16",
            vendor="google",
        ),
        "gemini-helium": PriceRates(
            cache_miss=1.50,
            cache_hit=0.075,
            output=7.50,
            source_url="https://ai.google.dev/gemini-api/docs/pricing",
            source_checked_at="2026-12-22",
            vendor="google",
        ),
        "gemini-4-neon": PriceRates(
            cache_miss=3.0,
            cache_hit=0.15,
            output=15.0,
            source_url="https://ai.google.dev/gemini-api/docs/pricing",
            source_checked_at="2026-11-22",
            vendor="google",
        ),
    },
)


PROVIDERS = (PROVIDER,)
DECISION_PROVIDERS = (DECISION_PROVIDER,)
