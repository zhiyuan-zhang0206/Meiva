"""The model catalog: every model, binding and stop vocabulary a process knows, and the prices.

A `ModelCatalog` is an immutable value. `CatalogBuilder` is how one is made: the provider
registry (`meiva_harness/lm/providers/registry.py`) installs each built-in provider's `ProviderContribution`
into a builder and takes `build()`, which validates the whole graph. Nothing is registered at
import and nothing is mutated after `build()`; a failed installation discards the builder, so
a retry starts from scratch. Each process composition root retains the catalog it built and passes it explicitly
to provider consumers.

The prefix map is flat: a duplicate prefix, or one that nests inside another (``foo-`` vs
``foo-bar-``), fails fast, as does a duplicate model id or stop vocabulary key — two claimants
have no precedence order to resolve them.

Decision models are a separate value, ``decisions`` (``base/lm/decision``). They never appear in
``models``, so no chat path (spawn validation, ``build_chat_model``, the model dropdown) can reach
them. A chat prefix may overlap a decision prefix only of the same vendor.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from functools import cached_property
from types import MappingProxyType

from base.api_contracts.harness.model.model_catalog import (
    ModelSpec,
    resolve_available_model,
    validate_models,
    validate_spec,
)
from base.api_contracts.harness.model.operations import ModelFacts
from base.api_contracts.harness.model.reasoning_effort import ReasoningEffort, nearest_effort
from base.lm.decision.catalog import DecisionCatalog
from base.lm.decision.provider import (
    ProviderRegistrationError,
    prefixes_overlap,
    require_prefix_form,
)
from base.lm.pricing import PriceBook
from base.lm.usage.recording import CallRecorder
from meiva_harness.lm.catalog.provider_contract import ProviderBinding, ProviderContribution
from meiva_harness.lm.compat.stop import StopSpec


@dataclass(frozen=True)
class ModelCatalog:
    """The registered models, provider bindings, terminal-reason vocabularies and prices."""

    models: Mapping[str, ModelSpec]
    bindings: Mapping[str, ProviderBinding]
    stops: Mapping[str, StopSpec]
    prices: PriceBook
    decisions: DecisionCatalog
    """The decision models. Disjoint from ``models`` by construction."""
    recorder: CallRecorder | None = field(default=None, repr=False, compare=False)
    """Books each finished call for the Agent that made it."""

    def recording(self, recorder: CallRecorder) -> ModelCatalog:
        """This catalog, with every chat and decision call made through it given to `recorder`."""
        decisions = replace(self.decisions, recorder=recorder)
        return replace(self, decisions=decisions, recorder=recorder)

    @property
    def vision_prefixes(self) -> Mapping[str, bool]:
        return MappingProxyType(
            {prefix: binding.vision for prefix, binding in self.bindings.items()}
        )

    @cached_property
    def supported_models(self) -> Mapping[str, list[str]]:
        """Models offered in the frontend spawn dropdown + per-agent overlay, by provider.

        Registration order within a provider. Provider availability still depends on the
        corresponding API key being set on the host.
        """
        grouped: dict[str, list[str]] = {}
        for model_id, spec in self.models.items():
            if spec.spawnable:
                grouped.setdefault(spec.provider, []).append(model_id)
        return MappingProxyType(grouped)

    @cached_property
    def context_windows(self) -> Mapping[str, int]:
        """Max input tokens per model; a model without a known window is absent."""
        return MappingProxyType(
            {
                model_id: spec.context_window
                for model_id, spec in self.models.items()
                if spec.context_window is not None
            }
        )

    @cached_property
    def knowledge_cutoffs(self) -> Mapping[str, str]:
        """Knowledge cutoff (YYYY-MM) per model, for the system prompt; absent = no line."""
        return MappingProxyType(
            {
                model_id: spec.knowledge_cutoff
                for model_id, spec in self.models.items()
                if spec.knowledge_cutoff is not None
            }
        )

    @cached_property
    def identities(self) -> Mapping[str, str]:
        """Per-model identity note, injected before the knowledge cutoff in the system prompt."""
        return MappingProxyType(
            {
                model_id: spec.model_identity
                for model_id, spec in self.models.items()
                if spec.model_identity is not None
            }
        )

    # meiva:note
    # The effort to run `model` at when the caller chose the effort but not the model, as in
    # `meiva.understand` and `meiva.web.fetch`: the nearest level the model has. `none` stays
    # `none`, the providers' own switch for no thinking; it is not one of a model's levels.
    def effort_for(self, model: str, effort: str) -> str:
        spec = self.models.get(resolve_available_model(model, models=self.models))
        if effort == ReasoningEffort.NONE or spec is None or not spec.effort_levels:
            return effort
        return nearest_effort(effort, spec.effort_levels)

    # meiva:note
    # The env name of every provider key, chat and decision, each once in install order.
    @cached_property
    def key_envs(self) -> tuple[str, ...]:
        names: list[str] = []
        for binding in self.bindings.values():
            names.append(binding.key_env)
            names.extend(binding.extra_key_envs)
        names.extend(self.decisions.key_envs)
        return tuple(dict.fromkeys(names))

    def provider_key_of(self, model: str) -> str | None:
        """Provider key of a dispatch prefix match: the binding's explicit key or its prefix
        without the trailing dash. None for an unregistered prefix."""
        for prefix, binding in self.bindings.items():
            if model.startswith(prefix):
                return binding.provider_key or prefix.rstrip("-")
        return None


def model_key_alias(model: str, catalog: ModelCatalog) -> str | None:
    """The name of the provider credential `model` needs, or None for an unknown model."""
    if model not in catalog.models:
        return None
    return next(
        (
            binding.key_env
            for prefix, binding in catalog.bindings.items()
            if model.startswith(prefix)
        ),
        None,
    )


def _check_prefix(
    plugin: str,
    binding: ProviderBinding,
    existing_prefixes: Iterable[str],
    decisions: DecisionCatalog,
) -> None:
    """Reject a malformed, duplicate or nested prefix, and one that overlaps the decision prefix
    of another vendor."""
    prefix = binding.prefix
    require_prefix_form(prefix, plugin)
    for existing, provider in decisions.providers.items():
        if provider.display_name != binding.display_name and prefixes_overlap(prefix, existing):
            raise ProviderRegistrationError(
                f"provider {plugin!r}: prefix {prefix!r} collides with decision prefix "
                f"{existing!r} of {provider.display_name!r} (chat and decision providers share "
                "one prefix namespace across vendors)"
            )
    for existing in existing_prefixes:
        if prefix == existing:
            raise ProviderRegistrationError(
                f"provider {plugin!r}: prefix {prefix!r} already claimed "
                "by another plugin — the prefix map is flat and a "
                "collision is an error, not a precedence order"
            )
        if prefixes_overlap(prefix, existing):
            raise ProviderRegistrationError(
                f"provider {plugin!r}: prefix {prefix!r} nests inside "
                f"existing prefix {existing!r} — nested prefixes are an ordered "
                "fallback chain wearing another name; rejected"
            )


class CatalogBuilder:
    """Accumulates provider declarations; `build()` validates and freezes them."""

    def __init__(self, prices: PriceBook, decisions: DecisionCatalog) -> None:
        self._models: dict[str, ModelSpec] = {}
        self._bindings: dict[str, ProviderBinding] = {}
        self._stops: dict[str, StopSpec] = {}
        self._decisions = decisions
        self._prices = prices

    def install(self, plugin: str, contribution: ProviderContribution) -> None:
        """Install one declared provider. Models validate first, then the stop
        vocabulary and the binding.

        A contract violation raises `ProviderRegistrationError` (a ValueError): installation
        is fail-fast, not best-effort, and the loader propagates this class instead of
        containing it — the flat maps cannot pick a winner between two claimants.
        """
        self._install(plugin, contribution)

    def _install(self, plugin: str, contribution: ProviderContribution) -> None:
        binding = contribution.binding
        models = contribution.models
        _check_prefix(plugin, binding, self._bindings, self._decisions)
        self._validate_model_declarations(plugin, contribution)
        for model_id, spec in models.items():
            if spec.fast_of is not None and binding.served_speed is None:
                raise ProviderRegistrationError(
                    f"Fast model {model_id!r} needs a served_speed adapter"
                )
            try:
                validate_spec(
                    model_id,
                    spec,
                    anthropic_protocol=binding.anthropic_protocol,
                    prices=self._prices,
                )
            except (ValueError, RuntimeError) as exc:
                raise ProviderRegistrationError(str(exc)) from exc
        stop_spec = binding.stop_spec
        if stop_spec is not None and stop_spec.provider_key in self._stops:
            raise ProviderRegistrationError(
                f"provider {plugin!r}: stop vocabulary key {stop_spec.provider_key!r} already "
                "registered — bind the existing client class's entry instead of "
                "re-declaring it"
            )

        self._models.update(models)
        if stop_spec is not None:
            self._stops[stop_spec.provider_key] = stop_spec
        self._bindings[binding.prefix] = binding

    def _validate_model_declarations(self, plugin: str, contribution: ProviderContribution) -> None:
        """Reject declaration ownership collisions before changing the builder."""
        binding = contribution.binding
        models = contribution.models
        provider = binding.provider_key or binding.prefix.rstrip("-")

        for model_id, spec in models.items():
            if not model_id.startswith(binding.prefix):
                raise ProviderRegistrationError(
                    f"provider {plugin!r}: model id {model_id!r} must start with "
                    f"the binding prefix {binding.prefix!r} so factory dispatch can reach it"
                )
            if spec.provider != provider:
                raise ProviderRegistrationError(
                    f"provider {plugin!r}: model {model_id!r} declares "
                    f"provider {spec.provider!r} but the binding prefix {binding.prefix!r} "
                    f"implies {provider!r} — fix the ModelSpec.provider"
                )
            if model_id in self._models:
                raise ProviderRegistrationError(
                    f"model id {model_id!r} is already registered by an earlier plugin — "
                    "model ids are flat and a duplicate is an error"
                )
            if model_id in self._decisions.models:
                raise ProviderRegistrationError(
                    f"model id {model_id!r} is already a decision model id — "
                    "chat and decision ids are disjoint"
                )

    def build(self) -> ModelCatalog:
        """Validate the complete model graph and freeze it."""
        anthropic_protocol_by_model = {
            model_id: binding.anthropic_protocol
            for prefix, binding in self._bindings.items()
            for model_id in self._models
            if model_id.startswith(prefix)
        }
        validate_models(
            self._models,
            prices=self._prices,
            anthropic_protocol_by_model=anthropic_protocol_by_model,
        )
        return ModelCatalog(
            models=MappingProxyType(dict(self._models)),
            bindings=MappingProxyType(dict(self._bindings)),
            stops=MappingProxyType(dict(self._stops)),
            prices=self._prices,
            decisions=self._decisions,
        )


def require_model_catalog(catalog: ModelFacts) -> ModelCatalog:
    if not isinstance(catalog, ModelCatalog):
        raise TypeError("Meiva Harness requires a bound model catalog")
    return catalog
