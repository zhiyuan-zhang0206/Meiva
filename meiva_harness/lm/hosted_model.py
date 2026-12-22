"""Bind the Meiva Harness's chat model from its launch spec."""

from __future__ import annotations

from dataclasses import dataclass

from langchain_core.language_models import BaseChatModel

from base.api_contracts.harness.launch import HarnessLaunchSpec
from base.host.env.agent_slices import AgentSlices
from base.lm.provider_keys import ProviderKeys
from meiva.support.credentials import NO_CREDENTIALS, HostCredentials, read_credentials_file
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.factory import build_chat_model_bound


class HarnessModelUnavailableError(RuntimeError):
    """The launch spec cannot bind a chat model; the turn is refused before submission."""


@dataclass(frozen=True, slots=True)
class BoundModel:
    llm: BaseChatModel
    provider_keys: ProviderKeys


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


def read_spec_credentials(spec: HarnessLaunchSpec) -> HostCredentials:
    """Read the host credentials file named by the launch spec."""
    path = spec.credentials_file
    if path is None:
        return NO_CREDENTIALS
    uid = spec.credentials_uid
    if uid is None:
        raise ValueError("launch spec credentials_uid is missing")
    return read_credentials_file(path, uid=uid)


def bind_harness_model(
    spec: HarnessLaunchSpec, slices: AgentSlices, catalog: ModelCatalog
) -> BoundModel:
    alias = model_key_alias(spec.model, catalog)
    if alias is None:
        raise HarnessModelUnavailableError(
            f"Meiva Harness model {spec.model} is not in the configured catalog"
        )
    try:
        delivered = read_spec_credentials(spec).delivered()
    except (OSError, ValueError) as error:
        raise HarnessModelUnavailableError(
            "Meiva Harness could not read host credentials"
        ) from error
    key = delivered.get(alias)
    if not key:
        raise HarnessModelUnavailableError(f"missing model credential {alias} for {spec.model}")
    keys = ProviderKeys(
        {name: value for name in catalog.key_envs if (value := delivered.get(name)) is not None}
    )
    try:
        llm, _ = build_chat_model_bound(
            spec.model,
            overrides=slices.overrides,
            cache_ttl=slices.llm_policy.claude_cache_ttl,
            meter=False,
            catalog=catalog,
            keys=keys,
            llm_override=spec.llm_override,
        )
    except (OSError, ValueError) as error:
        raise HarnessModelUnavailableError(
            f"Meiva Harness model profile {spec.model} is unavailable ({type(error).__name__})"
        ) from error
    return BoundModel(llm, keys)


__all__ = [
    "BoundModel",
    "HarnessModelUnavailableError",
    "bind_harness_model",
    "model_key_alias",
    "read_spec_credentials",
]
