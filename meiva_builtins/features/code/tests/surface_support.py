from collections.abc import Callable
from dataclasses import replace
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel

from base.agents.context.extensions import ExtensionRegistry
from base.agents.sdk.tests.sampling_owners import fixed_sampling_owner
from base.config.service_read import FIELD_DOMAINS, ConfigAuthority
from base.lm.catalog import ModelCatalog
from base.lm.catalog.provider_contract import BuildContext
from base.packages.tests.model_catalog import inert_keys
from meiva.sdk_surface.installation import SdkSurface, SdkWrap


# meiva:note
# `catalog` with the provider binding that serves `model` rebuilt by `build`: the catalog is the
# seam a test uses to answer a fixed model (`meiva.understand`'s are module constants) without
# reaching a provider.
def catalog_answering(
    catalog: ModelCatalog, model: str, build: Callable[[BuildContext], BaseChatModel]
) -> ModelCatalog:
    prefix = max((p for p in catalog.bindings if model.startswith(p)), key=len)
    binding = replace(catalog.bindings[prefix], build=build)
    return replace(catalog, bindings={**catalog.bindings, prefix: binding})


def code_registry() -> ExtensionRegistry:
    from meiva_builtins.features.code import agent_runtime

    return ExtensionRegistry(features=(("meiva_code", agent_runtime.contribute()),))


# meiva:note
# Install meiva_code's SDK surface (plus the `others` wraps) over this test's catalog and
# configuration authority, with a sampling policy that never reaches for the gateway.
def install_code_surface(
    catalog: ModelCatalog, authority: ConfigAuthority, *others: SdkWrap
) -> None:
    from meiva.sdk_surface import install
    from meiva_builtins.features.code import surface

    own = surface.surface()
    install.install(
        SdkSurface(wraps=(*own.wraps, *others), skill_sources=own.skill_sources),
        catalog=catalog,
        provider_keys=inert_keys(catalog),
        authority=authority,
        sampling=fixed_sampling_owner(),
    )


# meiva:note
# A copy of `authority` whose models carry `fields` (configuration field name to value): the
# configuration an SDK process would have booted with, without touching the process settings.
def authority_with(authority: ConfigAuthority, **fields: Any) -> ConfigAuthority:
    all_domains: Any = authority.all_domains
    runtime_model: Any = authority.runtime
    complete: Any = all_domains.model_copy(deep=True)
    runtime: Any = complete if runtime_model is all_domains else runtime_model.model_copy(deep=True)
    for name, value in fields.items():
        domain = FIELD_DOMAINS[name]
        for model in (complete, runtime):
            if model.has_domain(domain):
                setattr(getattr(model, domain), name, value)
    return ConfigAuthority(runtime, complete, authority.env_path)
