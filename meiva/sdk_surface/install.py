# meiva:note
# The one writer of the `meiva` module: install a process root's SDK surface, undo it, nothing else.
#
# The framework namespaces (`meiva.files`, `meiva.memory`, ...) are ordinary submodules. What a
# root adds on top is an `SdkSurface` value (`installation.py`): the wraps and skill-root
# providers of the built-in features that root runs (the exec child names its own; a process
# that names none installs the framework surface alone). `install(surface)` applies them through
# the primitives in `wraps.py` / `skill_sources.py`; each returns the record of what it did,
# which the installation keeps as its reversal ledger. Why this exists at all: agent code reaches
# the SDK as attribute access on the singleton `meiva` module, so the module itself is the one
# thing that cannot be passed around as a value — the write to it is concentrated here, once per
# process.
#
# `install` produces one **`Installation`** (defined in `installation.py`, which also owns the
# slot and the `installed()` read every lower SDK module uses): the wrap layers, the skill
# providers, the metering ledger, sampling owner, SDK-disable entries and the reversal records.
# Metadata is frozen; runtime owners retain their own synchronization. The holder is a single
# slot on the `meiva` module (`__sdk_installation__`); a change (an additive SDK-disable entry, a
# scoped skill root) builds a new value and swaps the holder. `uninstall` reverses the surface and
# empties the slot.
#
# Before any wrap applies, the env's `MEIVA_SDK_DISABLE` entries are applied; later additions
# (per-agent config overlay, the eval-isolation boundary) apply additively on the installed value
# (`sdk_disable.apply_sdk_disable`). After the last wrap the SDK-usage recorder is installed over
# the final surface, so it sits outermost of any wrap layer (one count per agent call);
# `uninstall` removes it first for the same reason.
#
# A declaration the installer cannot apply (a wrap target that does not exist) is a programming
# error in a statically wired feature: every reversal is attempted and the error propagates.
#
# `install` refuses to run twice: the one installation must be `uninstall`ed before the next,
# which is what a reload is. Nothing here triggers a reload at runtime; the host loads once per
# process.


from __future__ import annotations

import atexit
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Unpack, assert_never

from . import meiva_module, wraps
from .installation import (
    LOADING,
    SLOT,
    Installation,
    InstallOptions,
    Loading,
    MeteringAdded,
    ProviderAdded,
    Reversal,
    SamplingPolicyOwner,
    SDKDisabled,
    SdkSurface,
    SkillProvider,
    WrapAdded,
    WrapLayer,
    installed,
    slot,
)
from .pure.plans.installation.lifecycle_plan import rollback_outcome
from .wraps import (
    clear_load_attempt as clear_load_attempt,
)
from .wraps import (
    load_attempted as load_attempted,
)
from .wraps import (
    mark_load_attempt as mark_load_attempt,
)


# meiva:note
# Record a failed load in the slot, where `sdk_disable.raise_load_failure` finds it.
def mark_load_failed(exc: BaseException) -> None:
    setattr(meiva_module(), SLOT, Loading(installed(), exc))


# meiva:note
# Take a layer off a wrap ledger; an emptied target leaves the ledger.
def _drop_layer(layers: dict[str, list[WrapLayer]], layer: WrapLayer) -> None:
    target_layers = layers[layer.target]
    target_layers.remove(layer)
    if not target_layers:
        del layers[layer.target]


# meiva:note
# The mutable ledger `install` fills while it applies the surface; frozen into the Installation.
@dataclass(frozen=True)
class Build:
    layers: dict[str, list[WrapLayer]] = field(default_factory=dict[str, list[WrapLayer]])
    providers: list[SkillProvider] = field(default_factory=list[SkillProvider])
    undo: list[Reversal] = field(default_factory=list[Reversal])

    # meiva:note
    # The ledger of an installed surface, rebuilt from the frozen snapshots the installation kept,
    # so an installed surface is reversed through the same records and lists as an unfinished build.
    @classmethod
    def of(cls, installation: Installation) -> Build:
        return cls(
            layers={target: list(layers) for target, layers in installation.wrap_layers.items()},
            providers=list(installation.skill_providers),
        )

    # meiva:note
    # Reverse one ledger record and take it out of this build's lists (a wrap layer, a skill
    # provider). A wrap puts the original callable back only when its parent still holds the wrap's
    # own `chained` function, so a target replaced since is left alone.
    def revert(self, record: Reversal) -> None:
        match record:
            case WrapAdded():
                _drop_layer(self.layers, record.layer)
                if getattr(record.parent, record.attr, None) is record.chained:
                    setattr(record.parent, record.attr, record.original)
            case ProviderAdded():
                self.providers.remove(record.provider)
            case SDKDisabled():
                record.restore()
            case MeteringAdded():
                from . import metering

                metering.uninstall(record.targets)
            case _:
                assert_never(record)


# meiva:note
# Attempt every reversal, newest first; preserve a primary failure or raise the first cleanup
# failure.
def _run(undo: list[Reversal], build: Build, primary: BaseException | None = None) -> None:
    failures: list[BaseException] = []
    while undo:
        record = undo.pop()
        try:
            build.revert(record)
        except BaseException as exc:
            failures.append(exc)
    settled = rollback_outcome(primary, failures)
    if settled is not None:
        raise settled


# meiva:note
# Install `surface` into `meiva` over the framework namespaces. `resolve_properties` is False for
# a process that must not evaluate a dynamic namespace's property surface while metering
# (an external harness process, the shared host). Raises `RuntimeError` when a
# previous installation is still in place (`uninstall()` first), or `BaseException` on an
# application/cleanup failure after undoing the applied pieces.
def install(
    surface: SdkSurface,
    *,
    sampling: SamplingPolicyOwner,
    resolve_properties: bool = True,
    **options: Unpack[InstallOptions],
) -> None:
    if installed() is not None:
        raise RuntimeError(
            "the SDK surface is already installed; uninstall() it before installing another surface"
        )
    from . import metering, sdk_disable

    prior = slot()
    setattr(meiva_module(), SLOT, LOADING)
    build = Build()
    disabled = list(options.get("disabled_entries", ()))
    try:
        if disabled:
            # meiva:note
            # Apply the supplied entries before any wrap, so a disabled namespace is disabled
            # before a wrap on it is applied.
            sdk_disable.apply_entries(disabled, undo=build.undo)
        for wrap in surface.wraps:
            build.undo.append(
                wraps.apply_wrap(
                    wrap.target, wrap.wrapper, wrap.feature, build.layers, root=meiva_module()
                )
            )
        for provider in surface.skill_sources:
            build.providers.append(provider)
            build.undo.append(ProviderAdded(provider))
        metered = metering.install(
            sampling,
            surface=metering.read_surface(meiva_module(), resolve_properties=resolve_properties),
        )
        build.undo.append(MeteringAdded(metered))
    except BaseException as exc:
        _run(build.undo, build, exc)
        setattr(meiva_module(), SLOT, prior)
        raise
    installation = Installation(
        wrap_layers=MappingProxyType(
            {target: tuple(layers) for target, layers in build.layers.items()}
        ),
        skill_providers=tuple(build.providers),
        metered=metered,
        sampling=sampling,
        disabled=frozenset(disabled),
        disable_batches=(tuple(disabled),),
        undo=tuple(build.undo),
        catalog=options.get("catalog"),
        model_endpoint=options.get("model_endpoint"),
        provider_keys=options.get("provider_keys"),
        credentials=options.get("credentials"),
        authority=options.get("authority"),
        clock=options.get("clock"),
        external_caller=options.get("external_caller"),
    )
    setattr(meiva_module(), SLOT, installation)


# meiva:note
# Remove the surface and return its owners. A replacement names the exact sampling owner it
# retains so that root keeps its existing exit cleanup even if loading the replacement fails.
# An ordinary uninstall removes the installed owner's registration.
def uninstall(*, retaining_sampling: SamplingPolicyOwner | None = None) -> Installation | None:
    installation = installed()
    if installation is None:
        # A `LOADING` marker is not an installation: leave it in place (a load may be
        # in flight; a failed attempt stays un-retried), a fresh install overwrites it.
        return None
    # meiva:link meiva/docs/sdk-surface/install-lifetime.md
    if installation.sampling is not retaining_sampling:
        atexit.unregister(installation.sampling.close)
    setattr(meiva_module(), SLOT, None)
    _run(list(installation.undo), Build.of(installation))
    return installation
