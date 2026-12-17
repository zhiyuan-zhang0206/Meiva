"""Explicit owner of boot read models and fresh unit configuration reads.

Composition roots supply both the process-profile runtime and a complete
read model. File reads use the owner's fixed path, so two roots do not share
configuration or follow a later change to MEIVA_HOME. Runtime profile access
remains restricted; only this service's complete read surface crosses domains.
Invalid file values propagate their owning model's validation error. Repair
commands use class metadata and candidate validation without constructing an
authority or validating unrelated configuration.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, overload

from dotenv import dotenv_values
from pydantic import SecretStr

from base.config.config_registry import (
    DOMAIN_MODELS,
    domain_model_classes,
    field_alias,
    fields,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.config_lite_table import FIELD_DOMAINS

__all__ = [
    "ConfigAuthority",
    "current_field_values",
]


class _ProfiledModel(Protocol):
    @property
    def profile(self) -> str | None: ...


class _RuntimeModel(_ProfiledModel, Protocol):
    def has_domain(self, name: str) -> bool: ...


def _validate_complete_model(model: _ProfiledModel) -> None:
    if model.profile is not None:
        raise ValueError("ConfigAuthority requires a profile-independent read model")


class _DeferredReadModel:
    """Memoize a supplied complete model only after successful construction."""

    profile: str | None = None

    def __init__(self, build: Callable[[], _ProfiledModel]) -> None:
        self._build: Callable[[], _ProfiledModel] | None = build
        self._model: _ProfiledModel | None = None
        self._lock = threading.Lock()

    def __getattr__(self, name: str) -> object:
        with self._lock:
            if self._build is not None:
                model = self._build()
                _validate_complete_model(model)
                self._model = model
                self._build = None
            return object_of(getattr, self._model, name)


@dataclass(frozen=True, slots=True)
class ConfigAuthority:
    """One root's explicit runtime, complete read model and unit config path.

    ``all_domains`` must be built with ``profile=None`` by the composition
    root. It may be the runtime itself when that runtime is already complete.
    Missing file fields retain this owner's validated model values. Fresh reads
    do not mutate either model and are never memoized.
    """

    runtime: _RuntimeModel
    all_domains: _ProfiledModel
    env_path: Path

    def __post_init__(self) -> None:
        _validate_complete_model(self.all_domains)
        if not self.env_path.is_absolute():
            raise ValueError("ConfigAuthority env_path must be absolute")

    @classmethod
    def deferred(
        cls,
        *,
        runtime: _RuntimeModel,
        build_all_domains: Callable[[], _ProfiledModel],
        env_path: Path,
    ) -> ConfigAuthority:
        """Retain a root's complete-model factory without forcing a lite process to upgrade.

        The first read outside the supplied runtime constructs and validates the
        complete model from the environment at that first use. Successful
        construction is memoized; failures propagate without an internal retry.
        Fresh file reads remain uncached and use this authority's fixed path.
        """
        return cls(runtime, _DeferredReadModel(build_all_domains), env_path)

    def read_env_aliases(self) -> dict[str, str]:
        """Read this authority's file once; preserve explicitly empty values."""
        if not self.env_path.exists():
            return {}
        return {
            name: value for name, value in dotenv_values(self.env_path).items() if value is not None
        }

    @overload
    def service_field_value(
        self,
        name: Literal[
            "brave_api_key",
            "deepseek_api_key",
            "jina_api_key",
        ],
    ) -> SecretStr | None: ...

    @overload
    def service_field_value(
        self,
        name: Literal[
            "chrome_binary",
            "db_url",
            "llm_override",
            "machine_host",
            "redis_url",
            "timezone",
            "understand_audio_model",
            "understand_image_model",
            "understand_media_base_url",
            "understand_media_resolution",
            "understand_media_thinking_level",
            "understand_pdf_model",
            "understand_text_model",
            "understand_video_model",
            "web_brave_search_endpoint",
            "web_deepseek_fetch_endpoint",
            "web_deepseek_search_endpoint",
            "web_fetch_model",
            "web_fetch_reader",
            "web_fetch_reasoning",
            "web_jina_reader_base",
            "web_search_provider",
        ],
    ) -> str: ...

    @overload
    def service_field_value(
        self,
        name: Literal[
            "exec_timeout_seconds",
            "llm_invoke_retry_delay_seconds",
            "llm_invoke_retry_max_delay_seconds",
            "llm_invoke_timeout_seconds",
            "provider_guard_balance_min_cny",
            "web_deepseek_qps",
            "web_fetch_timeout_seconds",
            "web_search_timeout_seconds",
        ],
    ) -> float: ...

    @overload
    def service_field_value(
        self,
        name: Literal[
            "llm_invoke_retry_attempts",
            "max_chain_depth",
            "max_document_bytes",
            "max_open_range_bytes",
            "max_references",
            "max_resource_bytes",
            "neighbors_default_depth",
            "neighbors_default_limit",
            "ops_concurrency",
            "shell_capture_default_lines",
            "telemetry_otlp_port",
            "web_deepseek_max_results",
            "web_max_search_results",
        ],
    ) -> int: ...

    @overload
    def service_field_value(
        self,
        name: Literal[
            "provider_guard_balance_enabled",
            "trace_enabled",
        ],
    ) -> bool: ...

    @overload
    def service_field_value(self, name: str) -> object: ...

    # meiva:note
    # Read an owned model value without recovering arbitrary AttributeError failures.
    def service_field_value(self, name: str) -> object:
        domain = FIELD_DOMAINS[name]
        source = self.runtime if self.runtime.has_domain(domain) else self.all_domains
        return object_of(getattr, object_of(getattr, source, domain), name)

    def flat_dump(self, mode: str = "python") -> dict[str, object]:
        """The complete boot snapshot used when binding an agent overlay."""
        out: dict[str, object] = {}
        for domain, *_rest in DOMAIN_MODELS:
            source = self.runtime if self.runtime.has_domain(domain) else self.all_domains
            out.update(_dump_domain(object_of(getattr, source, domain), domain, mode))
        return out

    def current_field_values(self) -> dict[str, object]:
        """Decode fresh file fields in complete domain batches, failing on invalid values.

        Once the complete read model is constructed, providing every domain
        field from the owned models prevents later ambient environment changes
        from supplying or poisoning values.
        Domain validation keeps field coercion and cross-field invariants.
        """
        from pydantic_settings import BaseSettings

        aliases = self.read_env_aliases()
        out: dict[str, object] = {}
        pending: dict[str, dict[str, str]] = {}
        for name, ref in fields().items():
            alias = field_alias(name)
            if alias in aliases:
                pending.setdefault(ref.domain, {})[name] = aliases[alias]
            else:
                out[name] = self.service_field_value(name)
        models = domain_model_classes()
        for domain, file_values in pending.items():
            model = models[domain]
            if not issubclass(model, BaseSettings):
                raise TypeError(f"domain {domain!r} is not a settings class")
            payload: dict[str, object] = {
                name: self.service_field_value(name) for name in model.model_fields
            }
            payload.update(file_values)
            decoded = model.model_validate(payload)
            out.update({name: object_of(getattr, decoded, name) for name in file_values})
        return out

    def _reachable_host(self) -> str:
        return self.service_field_value("machine_host").strip() or "localhost"


# meiva:note
# One domain sub-model's `model_dump(mode=...)`. The domain is a pydantic model on a full process
# and a lite read proxy that forwards `model_dump` to the real model on a lite one, so the dump
# method is looked up by name and the answer checked instead of narrowing the domain by class.
def _dump_domain(domain_model: object, domain: str, mode: str) -> dict[str, object]:
    dump = object_of(getattr, domain_model, "model_dump")
    if not callable(dump):
        raise TypeError(f"config domain {domain!r} has no model_dump")
    dumped = object_of(dump, mode=mode)
    if not is_object_dict(dumped):
        raise TypeError(f"config domain {domain!r} model_dump returned {type(dumped).__name__}")
    return dumped


def current_field_values(authority: ConfigAuthority) -> dict[str, object]:
    """Read fresh values through the caller's explicit authority."""
    return authority.current_field_values()
