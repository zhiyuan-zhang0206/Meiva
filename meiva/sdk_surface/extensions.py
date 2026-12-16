"""Load the enabled plugins and install what they declare into the SDK surface.

Base owns discovery and loading (`base.packages.plugins.loading`: which plugins are enabled,
importing their faces, building the registry of what they declare). This module only installs
that result into `meiva`: it uninstalls the previous load's SDK surface on a full load, asks base
for the faces, and hands the registry to `meiva.sdk_surface.install`, the one writer of the `meiva`
module. A plugin whose agent-runtime face declares state is validated by the caller's
`validate_state` (`agent.state.plugin_state_schema`), which only a process that runs agent code
can supply.
"""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Unpack

from base.agents.context.clients import ClientSet
from base.api_contracts.usage import UsageLedger
from base.cluster.machine import MachineIdentityReader
from base.config import ConfigBoot
from base.lm.catalog import ModelCatalog
from base.packages.plugins.loading import FaceMode, StateGate
from base.packages.plugins.loading.faces import LoadedExtensions, import_faces

from . import install as sdk_install
from .installation import Installation, InstallOptions, SamplingPolicyOwner, installed
from .pure.plans.installation.lifecycle_plan import carry_over


# meiva:note
# Keyword arguments accepted by `load_extensions` on top of `InstallOptions`.
class LoadExtensionsOptions(InstallOptions, total=False):
    report: sdk_install.Reporter | None
    sampling: SamplingPolicyOwner | None
    validate_state: StateGate | None


def _face_mode(mode: FaceMode | None, *, surface: bool, prior: Installation | None) -> FaceMode:
    if mode is not None:
        return FaceMode(mode)
    if surface:
        return FaceMode.SURFACE
    if prior is not None and prior.face_mode is FaceMode.EXTERNAL:
        return FaceMode.EXTERNAL
    return FaceMode.NATIVE


# meiva:note
# Read plugins_config.json, import the enabled plugins' faces, install what they declare.
#
# Full form (`surface=False`, the default): uninstall the previous round's SDK surface, import every
# enabled plugin's `plugin.py` followed by its `agent_runtime.py` face, build the gated registry of
# what the faces declare and install its SDK surface into `meiva` (the one place `meiva` is written:
# `meiva.sdk_surface.install`). Called at host boot and by the agent-side tooling. The returned registry
# holds the plugins admitted — one the install refused (a namespace conflict, a bad wrap target, a
# config that does not bind) is reported and absent.
#
# Surface form (`surface=True`): import only the `plugin.py` surfaces and install the surface-only
# registry — the load an agent-launched child runs. No uninstall: a child loads once per process and
# never runs the agent runtime, and the graph/LM stacks stay off its boot path.
#
# Contained plugin failures go to ``report`` (see `import_faces`). Model and configuration consumers
# receive their composition root's explicit ``catalog``, ``provider_keys`` and ``authority``.
# Inventory-only loads supply none of them; accessing those SDK capabilities still requires a bound owner.
# The root names the ``sampling`` owner the installation retains and closes. A full load that
# replaces an installation carries that installation's owner, clients and clock over unless the
# caller names its own; a first load has nothing to carry, so it refuses to run without an owner.
# ``external_caller`` is the opt-in external tool profile its root read from the process once;
# none means the process declared no external caller.
def load_extensions(
    *,
    surface: bool = False,
    mode: FaceMode | None = None,
    guard_surface: bool = False,
    home: Path,
    **options: Unpack[LoadExtensionsOptions],
) -> LoadedExtensions:
    if surface and mode is not None:
        raise ValueError("select plugin faces by mode or by surface")
    prior = installed()
    selected = _face_mode(mode, surface=surface, prior=prior)
    surface = selected is FaceMode.SURFACE
    report = options.get("report")
    carried = carry_over(
        prior if not surface else None,
        sampling=options.get("sampling"),
        clients=options.get("clients"),
        clock=options.get("clock"),
    )

    if selected is FaceMode.NATIVE:
        sdk_install.uninstall(retaining_sampling=carried.sampling)

    loaded = import_faces(
        mode=selected,
        report=report,
        validate_state=options.get("validate_state"),
        guard_surface=guard_surface,
        home=home,
    )
    if selected is FaceMode.EXTERNAL:
        sdk_install.uninstall(retaining_sampling=carried.sampling)

    try:
        admitted = sdk_install.install(
            loaded.registry,
            report,
            face_mode=selected,
            guard_surface=guard_surface,
            config_images=loaded.config_images,
            catalog=options.get("catalog"),
            provider_keys=options.get("provider_keys"),
            authority=options.get("authority"),
            clients=carried.clients,
            sampling=carried.sampling,
            clock=carried.clock,
            external_caller=options.get("external_caller"),
            disabled_entries=options.get("disabled_entries", ()),
        )
    except Exception as exc:
        if selected is FaceMode.EXTERNAL and prior is not None:
            _restore_installation(prior, exc)
        raise
    return replace(loaded, registry=admitted)


def _restore_installation(prior: Installation, failure: Exception) -> None:
    from .sdk_disable import apply_sdk_disable

    initial, *overlays = prior.disable_batches
    try:
        _ = sdk_install.install(
            prior.registry,
            face_mode=prior.face_mode,
            config_images=prior.config_images,
            catalog=prior.catalog,
            provider_keys=prior.provider_keys,
            authority=prior.authority,
            clients=prior.clients,
            sampling=prior.sampling,
            clock=prior.clock,
            external_caller=prior.external_caller,
            disabled_entries=initial,
        )
        for overlay in overlays:
            apply_sdk_disable(list(overlay))
        if prior.faces:
            sdk_install.mark_faces_loaded()
    except Exception as exc:
        failure.add_note(f"could not restore the previous SDK installation: {exc}")


def build_sdk_model_catalog(
    home: Path,
    config: ConfigBoot,
    clients: ClientSet,
    machine: MachineIdentityReader,
) -> ModelCatalog:
    from base.packages.plugin_providers import build_model_catalog

    catalog = build_model_catalog(home=home)
    return replace(catalog, usage_ledger=partial(_sdk_usage_ledger, home, config, clients, machine))


def _sdk_usage_ledger(
    home: Path,
    config: ConfigBoot,
    clients: ClientSet,
    machine: MachineIdentityReader,
) -> UsageLedger | None:
    from base.host.env.dotenv_boot import PLACEHOLDER_DB_URL

    if not clients.has_database or config.view.data_plane.db_url in ("", PLACEHOLDER_DB_URL):
        return None
    from base.db.config import db_config_from_boot
    from base.db.usage_ledger import bind_usage_ledger

    if db_config_from_boot(config).db_authority_refusal is not None:
        return None
    return bind_usage_ledger(clients.database, machine.name, home)
