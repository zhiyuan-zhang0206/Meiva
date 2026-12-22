"""Lightweight provider declaration values shared by SDK and model catalogs.

This module owns the provider contract types. ``provider_api`` preserves the
plugin-author API by exposing these same objects alongside its key and model
helpers. Importing declarations never imports the chat-model runtime stack.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict

if TYPE_CHECKING:
    # Annotation-only reference (`ProviderBinding.build`): the registration
    # path must not import the LangChain chat-model stack (exec-child boot,

    # does not use the type).
    from langchain_core.language_models.chat_models import BaseChatModel

from base.api_contracts.harness.model.model_catalog import ModelSpec
from base.host.env.agent_env import ModelOverrides, PromptCacheTtl
from base.lm.decision_types import DecisionBinding, DecisionBuildContext, DecisionModelSpec
from base.lm.pricing.catalog import (
    PricePeriod as PricePeriod,
)
from base.lm.pricing.catalog import (
    PriceRates as PriceRates,
)
from base.lm.pricing.catalog import (
    PriceTier as PriceTier,
)
from base.lm.pricing.catalog import (
    PriceWindow as PriceWindow,
)
from base.lm.provider_keys import ProviderKeys
from meiva_harness.lm.compat.stop import StopSpec

# Increment for breaking contract changes; additive optional fields stay on the
# current version. A plugin written against an older shape keeps working —
# consumers of a new field must degrade when it is absent. (Mirrors the
# plugin-spec-v2 ``engines.meiva`` host-compatibility idea.)
PROVIDER_API_VERSION = 4


class InferenceSpeed(StrEnum):
    """Actual service speed normalized by a provider's response adapter."""

    STANDARD = "standard"
    FAST = "fast"


class ThinkingConfig(TypedDict):
    """The Anthropic extended-thinking config passed to `build_chat_model`.

    `{"type": "disabled"}` turns thinking off (short-text paths); `{"type":
    "enabled", "budget_tokens": N}` turns it on with a token budget;
    `{"type": "adaptive"}` (adaptive-thinking claude models only) lets the
    model decide whether to think, with `display` choosing summarized text
    vs signature-only. Only the claude / deepseek branches pass the dict
    through on the wire; every other branch reads `type` and mirrors
    disabled onto its own switch (the providers own those switches);
    kimi logs a warning instead.
    """

    type: Literal["enabled", "disabled", "adaptive"]
    budget_tokens: NotRequired[int]
    display: NotRequired[Literal["summarized", "omitted"]]


@dataclass(frozen=True)
class BuildContext:
    """Construction inputs, including optional effort and media-provider knobs."""

    model: str
    spec: ModelSpec | None  # the registered ModelSpec for `model` (None = unregistered id)
    thinking: ThinkingConfig | None  # caller-passed thinking switch (Anthropic shape)
    resolved_effort: str  # explicit env/overlay wins, else per-model default, else ""
    disable_streaming: bool
    timeout: float | None
    thinking_budget_tokens: int
    keys: ProviderKeys
    provider_model_ids: tuple[str, ...] = ()
    """Registered IDs for this binding, used in provider validation diagnostics."""
    effort_levels: tuple[str, ...] | None = None
    media_resolution: str | None = None
    media_thinking_level: str | None = None
    base_url: str | None = None
    # The agent's explicit tuning values; a builder resolves its per-agent settings through them.
    overrides: ModelOverrides | None = None
    # A one-shot call never re-reads its prefix, so only a conversation asks for "1h".
    cache_ttl: PromptCacheTtl = "5m"


def _empty_file_size_limits() -> dict[str, int]:
    return {}


@dataclass(frozen=True)
class AttachPolicy:
    """Provider-owned limits and wire shape for local file attachments.

    ``file_size_limits`` narrows the core ``ATTACH_MAX_FILE_BYTES`` ceiling
    for a media type; entries above that ceiling are inert while it stands.
    """

    file_size_limits: Mapping[str, int] = field(default_factory=_empty_file_size_limits)
    image_dimension_tiers: tuple[tuple[int, int], ...] = ()
    pdf_document_block: bool = False


@dataclass(frozen=True)
class ProviderBinding:
    """One dispatch prefix's client binding and optional provider-key override."""

    prefix: str  # e.g. "foo-"; dispatch is `model.startswith(prefix)`
    display_name: str  # human-facing provider name (errors, UI text)
    key_env: str  # the API key env var, e.g. "FOO_API_KEY"
    build: Callable[[BuildContext], BaseChatModel]
    extra_key_envs: tuple[str, ...] = ()
    effort_levels: tuple[str, ...] | None = None
    vision: bool = False  # the bound endpoint accepts native image content blocks
    anthropic_protocol: bool = False  # ChatAnthropic binding — see module docstring
    stop_spec: StopSpec | None = None  # set by the plugin that owns the client
    # class's emitted model_provider string; compatible bindings share its entry
    # Usually derived from prefix.rstrip("-"); set only when a narrower legal
    # dispatch prefix differs from the stable public provider identity.
    provider_key: str | None = None
    # Absent means the core attachment defaults; older plugins and consumers
    # degrade without a provider-specific override.
    attach: AttachPolicy | None = None
    served_speed: Callable[[Mapping[str, object]], InferenceSpeed] | None = None
    """Parse the actual service receipt of a Fast call; missing or unsupported
    receipts fail before accounting. Providers without Fast IDs need none."""


class ProviderRegistrationError(ValueError):
    """A provider installation (`CatalogBuilder.install`) violated the provider-registration contract — a
    duplicate or nested prefix, a model/binding mismatch, an unpriced spawnable
    model, malformed price data.

    The loader propagates this error and arbitrary module-load errors.
    A failed catalog build never installs a partial catalog.
    """


@dataclass(frozen=True)
class ProviderContribution:
    """What one provider declares: the dispatch binding, the chat-model rows it owns and
    their live prices. A `provider.py` returns these from `contribute()`
    (`FeatureContributions.providers`); `CatalogBuilder.install` is the only thing that acts on them."""

    binding: ProviderBinding
    models: Mapping[str, ModelSpec]
    pricing: Mapping[str, PriceRates]


# meiva:note
# What one decision-model provider declares, parallel to ``ProviderContribution``.
#
# Decision models never enter the chat catalog: no ``ModelSpec``, no ``build_chat_model``
# dispatch, no spawn dropdown. ``prefix`` owns the ids in ``models`` and is checked for
# collisions against chat prefixes of other plugins as well as other decision prefixes; a
# plugin may contribute both a chat provider and a decision provider under the same vendor
# prefix. ``build(ctx)`` is a pure function of ``ctx`` that raises immediately when the key
# named by ``key_env`` is missing (``ctx.keys.require``), unless ``requires_key=False``
# declares an optional credential while retaining its secret-delivery channel.
@dataclass(frozen=True)
class DecisionProviderContribution:
    prefix: str
    display_name: str
    key_env: str
    build: Callable[[DecisionBuildContext], DecisionBinding]
    models: Mapping[str, DecisionModelSpec]
    pricing: Mapping[str, PriceRates]
    requires_key: bool = True
