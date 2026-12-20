from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel

from base.api_contracts.harness.arp.jsonl import SDKModelRequest, UnderstandRequest
from base.clock.tests.fakes import system_clock
from base.clock.tests.seeded_rng import seeded_rng
from base.host.env.tests.configuration import SettingValues
from base.lm.provider_keys import ProviderKeys
from base.paths import meiva_home
from meiva.support.context.extensions import ExtensionRegistry
from meiva.support.sdk.tests.sampling_owners import fixed_sampling_owner
from meiva.understand.plans import Plan, TargetSpec
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.catalog.provider_contract import BuildContext
from meiva_harness.lm.tests.packages.model_catalog import inert_keys
from meiva_harness.sdk.understand import answer, wiring


@dataclass(frozen=True)
class _UnderstandEndpoint:
    """Run the MH implementation with the test's model catalog."""

    home: Path
    catalog: ModelCatalog

    def execute(self, request: SDKModelRequest) -> list[str]:
        assert isinstance(request, UnderstandRequest)
        clock = system_clock()
        output = (
            answer.OutputSite(request.output_directory, clock)
            if request.output_directory is not None
            else None
        )
        deps = wiring.understand_deps_for(
            catalog=self.catalog,
            keys=ProviderKeys(request.credentials),
            overrides=request.overrides,
            base_dir=request.workspace,
            output=output,
            now=clock.now,
            rng=seeded_rng(),
        )
        plan = Plan(
            tuple(
                TargetSpec(target.prompt, target.text, target.paths) for target in request.targets
            ),
            request.effort,
            request.max_concurrent,
        )
        return answer.run(plan, deps)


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
# Install meiva_code's SDK surface over this test's catalog and
# configuration authority, with a sampling policy that never reaches for the gateway.
def install_code_surface(catalog: ModelCatalog, authority: SettingValues) -> None:
    from meiva.sdk_surface import install
    from meiva_harness.features.code import surface

    install.install(
        surface.surface(),
        model_endpoint=_UnderstandEndpoint(meiva_home(), catalog),
        clock=system_clock(),
        provider_keys=inert_keys(catalog),
        authority=authority,
        sampling=fixed_sampling_owner(),
    )


# meiva:note
# A copy of `authority` whose setting values carry `fields` (setting name to value): the
# configuration an SDK process would have booted with, without touching the process settings.
def authority_with(authority: SettingValues, **fields: Any) -> SettingValues:
    return authority.with_fields(**fields)
