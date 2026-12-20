from collections.abc import Callable
from dataclasses import replace
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel

from base.host.env.tests.configuration import SettingValues
from meiva.sdk_surface.installation import SdkSurface, SdkWrap
from meiva.support.context.extensions import ExtensionRegistry
from meiva.support.sdk.tests.sampling_owners import fixed_sampling_owner
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.catalog.provider_contract import BuildContext
from meiva_harness.lm.tests.packages.model_catalog import inert_keys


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
    from meiva_harness.features.code import agent_runtime

    return ExtensionRegistry(features=(("meiva_code", agent_runtime.contribute()),))


# meiva:note
# Install meiva_code's SDK surface (plus the `others` wraps) over this test's catalog and
# configuration authority, with a sampling policy that never reaches for the gateway.
def install_code_surface(catalog: ModelCatalog, authority: SettingValues, *others: SdkWrap) -> None:
    from meiva.sdk_surface import install
    from meiva_harness.features.code import surface

    own = surface.surface()
    install.install(
        SdkSurface(wraps=(*own.wraps, *others), skill_sources=own.skill_sources),
        catalog=catalog,
        provider_keys=inert_keys(catalog),
        authority=authority,
        sampling=fixed_sampling_owner(),
    )


# meiva:note
# A copy of `authority` whose setting values carry `fields` (setting name to value): the
# configuration an SDK process would have booted with, without touching the process settings.
def authority_with(authority: SettingValues, **fields: Any) -> SettingValues:
    return authority.with_fields(**fields)
