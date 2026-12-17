"""Install a process root's SDK surface into `meiva`.

The framework namespaces are ordinary modules; this module takes the `SdkSurface` a root names
(`installation.py`: the wraps and skill-root providers of the built-in features that root runs),
uninstalls the previous load's surface on a replacing load and hands the value to
`meiva.sdk_surface.install`, the one writer of the `meiva` module.
"""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Unpack

from base.agents.context.clients import ClientSet
from base.api_contracts.usage import UsageLedger
from base.cluster.machine import MachineIdentityReader
from base.lm.catalog import ModelCatalog

from . import install as sdk_install
from .installation import NO_SURFACE, InstallOptions, SamplingPolicyOwner, SdkSurface, installed
from .pure.plans.installation.lifecycle_plan import carry_over


# meiva:note
# Keyword arguments accepted by `load_extensions` on top of `InstallOptions`.
class LoadExtensionsOptions(InstallOptions, total=False):
    sampling: SamplingPolicyOwner | None
    resolve_properties: bool


# meiva:note
# Install the SDK surface: uninstall the previous round's, then install `surface` over the
# framework namespaces (the one place `meiva` is written: `meiva.sdk_surface.install`). Called at
# host boot, by an exec child and by the agent-side tooling.
#
# Model and configuration consumers receive their composition root's explicit ``catalog``,
# ``provider_keys`` and ``authority``; a load supplies none of them for an inventory-only use, and
# accessing those SDK capabilities then still requires a bound owner. The root names the
# ``sampling`` owner the installation retains and closes. A load that replaces an installation
# carries that installation's owner, clients and clock over unless the caller names its own; a first
# load has nothing to carry, so it refuses to run without an owner. ``external_caller`` is the
# opt-in external tool profile its root read from the process once; none means the process
# declared no external caller. ``resolve_properties`` is False for a process that must not
# evaluate a dynamic namespace's property surface while metering.
def load_extensions(
    surface: SdkSurface = NO_SURFACE, **options: Unpack[LoadExtensionsOptions]
) -> None:
    prior = installed()
    carried = carry_over(
        prior,
        sampling=options.get("sampling"),
        clients=options.get("clients"),
        clock=options.get("clock"),
    )
    sdk_install.uninstall(retaining_sampling=carried.sampling)
    sdk_install.install(
        surface,
        resolve_properties=options.get("resolve_properties", True),
        catalog=options.get("catalog"),
        provider_keys=options.get("provider_keys"),
        authority=options.get("authority"),
        clients=carried.clients,
        sampling=carried.sampling,
        clock=carried.clock,
        external_caller=options.get("external_caller"),
        disabled_entries=options.get("disabled_entries", ()),
    )


def build_sdk_model_catalog(
    home: Path,
    clients: ClientSet,
    machine: MachineIdentityReader,
) -> ModelCatalog:
    from base.lm.providers.registry import build_model_catalog

    catalog = build_model_catalog(home=home)
    return replace(catalog, usage_ledger=partial(_sdk_usage_ledger, home, clients, machine))


def _sdk_usage_ledger(
    home: Path,
    clients: ClientSet,
    machine: MachineIdentityReader,
) -> UsageLedger | None:
    del home, clients, machine
    return None
