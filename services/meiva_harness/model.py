"""Bind the Meiva Harness's chat model from its launch spec."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from langchain_core.language_models import BaseChatModel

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


def _read_private_key(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise ValueError("credential file must be private to its owner")
        raw = os.read(fd, 1025)
    finally:
        os.close(fd)
    if len(raw) > 1024:
        raise ValueError("credential file is too large")
    key = raw.decode("ascii").strip()
    if not key or not key.isprintable() or any(character.isspace() for character in key):
        raise ValueError("credential file must contain one private credential")
    return key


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
    key_file = spec.model_key_file
    if key_file is None:
        raise HarnessModelUnavailableError(f"missing model credential {alias} for {spec.model}")
    try:
        key = _read_private_key(key_file)
    except (OSError, ValueError) as error:
        raise HarnessModelUnavailableError(
            f"Meiva Harness model profile {spec.model} is unavailable ({type(error).__name__})"
        ) from error
    if not key:
        raise HarnessModelUnavailableError(f"missing model credential {alias} for {spec.model}")
    keys = ProviderKeys({**spec.provider_keys, alias: key})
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


__all__ = ["BoundModel", "HarnessModelUnavailableError", "bind_harness_model"]
