"""Bind the Meiva Harness's chat model from its launch spec."""

from __future__ import annotations

from dataclasses import dataclass

from langchain_core.language_models import BaseChatModel

from base.host.credentials import (
    NO_CREDENTIALS,
    HostCredentials,
    read_credentials_file,
)
from base.host.env.agent_slices import AgentSlices
from base.lm.catalog import ModelCatalog
from base.lm.catalog.provider_keys import ProviderKeys
from base.lm.factory import build_chat_model_bound
from services.meiva_harness.launch_spec import HarnessLaunchSpec


class HarnessModelUnavailableError(RuntimeError):
    """The launch spec cannot bind a chat model; the turn is refused before submission."""


@dataclass(frozen=True, slots=True)
class BoundModel:
    llm: BaseChatModel
    provider_keys: ProviderKeys


def _model_key_alias(model: str, catalog: ModelCatalog) -> str | None:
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
    if spec.model_unavailable_reason is not None:
        raise HarnessModelUnavailableError(spec.model_unavailable_reason)
    alias = _model_key_alias(spec.model, catalog)
    if alias is None:
        raise HarnessModelUnavailableError(
            f"Meiva Harness model {spec.model} is not in the configured catalog"
        )
    try:
        delivered = read_spec_credentials(spec).delivered()
    except (OSError, ValueError) as error:
        raise HarnessModelUnavailableError(
            f"Meiva Harness model profile {spec.model} is unavailable ({type(error).__name__})"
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
    "read_spec_credentials",
]
