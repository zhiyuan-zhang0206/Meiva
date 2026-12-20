"""The installed SDK surface as a value, and the one slot on the `meiva` module that holds it.

`Installation` is what `meiva.sdk_surface.install` put into the process: the wrap layers, the skill
providers, the metering ledger, the sampling owner and the SDK-disable entries. It is frozen: a change builds a new value
and swaps the holder. The holder is a single attribute on the `meiva` module (`__sdk_installation__`);
`installed()` reads it.

This module is the read side every SDK piece below the installer shares (`wraps`, `settings`,
`sdk_disable`, `skill_sources`, the agent kernel, tests). `install.py` is the one writer.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import TypedDict

from base.agents.sdk import (
    InertSamplingPolicy,
)
from base.agents.sdk import (
    SamplingPolicyLike as SamplingPolicyOwner,
)
from base.api_contracts.caller_identity import CallerIdentity
from base.api_contracts.harness.jsonl import ModelEndpoint, ModelFacts
from base.clock import Clock
from base.host.env.credential_contract import CredentialSource
from base.lm.catalog.provider_keys import ProviderKeys

from . import meiva_module


# meiva:note
# One installed wrap layer, in registration order. `target` is the dotted `meiva` path
# (`"files.read"`), `feature` the built-in feature that declared it, `wrapper` the author's
# `wrapper(inner, *args, **kwargs)` function: declared registry data, the introspectable
# artifact (`wrapper.__module__` and its source say who and what).
@dataclass(frozen=True)
class WrapLayer:
    target: str
    feature: str
    wrapper: Callable[..., object]


SkillProvider = Callable[[], list[Path]]


# meiva:note
# A wrapper around one existing `meiva` callable, declared by a built-in feature: `target` is the
# dotted SDK path (`"files.read"`), `wrapper(inner, *args, **kwargs)` the layer.
@dataclass(frozen=True)
class SdkWrap:
    feature: str
    target: str
    wrapper: Callable[..., object]


# meiva:note
# What a process root adds to the SDK surface beyond the framework namespaces: the wraps and
# the skill-root providers the process's own built-in features declare. A root names its surface
# explicitly (the exec child names its own); a process that names none installs the framework
# surface alone.
@dataclass(frozen=True)
class SdkSurface:
    wraps: tuple[SdkWrap, ...] = ()
    skill_sources: tuple[SkillProvider, ...] = ()


NO_SURFACE = SdkSurface()


def require_surface(value: object) -> SdkSurface:
    """The value a composition root hands over by module name, checked to be an `SdkSurface`."""
    if not isinstance(value, SdkSurface):
        raise TypeError(f"expected an SdkSurface, got {type(value).__name__}")
    return value


# meiva:note
# What one applied piece of an SDK installation did to the process, as data: the installer's
# ledger of reversals. Uninstalling reads the ledger newest-first and reverses each record
# (`install.Build.revert`); the records name the objects they touched, so reversing one needs
# nothing from the code that applied it.
@dataclass(frozen=True)
class WrapAdded:
    layer: WrapLayer
    parent: object
    attr: str
    chained: Callable[..., object]
    original: Callable[..., object]


@dataclass(frozen=True)
class ProviderAdded:
    provider: SkillProvider


@dataclass(frozen=True)
class SDKDisabled:
    restore: Callable[[], None]


@dataclass(frozen=True)
class MeteringAdded:
    targets: tuple[tuple[object, str], ...]


type Reversal = WrapAdded | ProviderAdded | SDKDisabled | MeteringAdded


# meiva:note
# Optional root collaborator and disable-entry keyword arguments accepted by `install` and
# forwarded by `load_extensions`. Each collaborator is named by the narrowest type this module
# needs, and for one it only stores and hands back that is `object`: the shell able to say what
# a configuration authority is -- and to refuse a value that is not one -- is
# `settings.config_authority`, which reads through it.
class InstallOptions(TypedDict, total=False):
    catalog: ModelFacts | None
    model_endpoint: ModelEndpoint | None
    provider_keys: ProviderKeys | None
    credentials: CredentialSource | None
    authority: object | None
    clock: Clock | None
    external_caller: CallerIdentity | None
    disabled_entries: Sequence[str]


# meiva:note
# What the installed SDK surface put into the process, and how to take it back.
#
# Frozen: a change builds a new value and swaps the holder (`SLOT`) — see the module docstring.
# `wrap_layers` and the provider tuple are snapshots taken when the installation was built;
# `undo` is the ledger of reversals in application order (run newest-first, once, on the way
# out).
@dataclass(frozen=True)
class Installation:
    wrap_layers: Mapping[str, tuple[WrapLayer, ...]]
    skill_providers: tuple[SkillProvider, ...]
    metered: tuple[tuple[object, str], ...]
    disabled: frozenset[str]
    undo: tuple[Reversal, ...]
    sampling: SamplingPolicyOwner
    disable_batches: tuple[tuple[str, ...], ...] = ((),)
    catalog: ModelFacts | None = None
    model_endpoint: ModelEndpoint | None = None
    provider_keys: ProviderKeys | None = None
    credentials: CredentialSource | None = None
    authority: object | None = None
    clock: Clock | None = None
    external_caller: CallerIdentity | None = None

    # meiva:note
    # An installation that holds no wrap or skill root: only the root values it is given.
    @classmethod
    def bare(
        cls,
        *,
        sampling: SamplingPolicyOwner,
        catalog: ModelFacts | None = None,
        provider_keys: ProviderKeys | None = None,
        credentials: CredentialSource | None = None,
        authority: object | None = None,
    ) -> Installation:
        return cls(
            wrap_layers=MappingProxyType({}),
            skill_providers=(),
            metered=(),
            disabled=frozenset(),
            undo=(),
            sampling=sampling,
            catalog=catalog,
            provider_keys=provider_keys,
            credentials=credentials,
            authority=authority,
        )

    # meiva:note
    # The installation of a process that mounts a skill root before the SDK surface installs. It
    # meters nothing, so the sampling owner it carries is never read; a later `install` replaces
    # the whole value with its own root's owner.
    @classmethod
    def bare_provider_mount(cls, provider: SkillProvider) -> Installation:
        return replace(cls.bare(sampling=InertSamplingPolicy()), skill_providers=(provider,))

    def require_catalog(self) -> ModelFacts:
        """Return this installation's explicit model facts or refuse a non-model installation."""
        if self.catalog is not None:
            return self.catalog
        if self.model_endpoint is None:
            raise RuntimeError("the SDK installation carries no ModelCatalog")
        return self.model_endpoint.catalog

    # meiva:note
    # Return the provider keys this installation's root read or refuse a keyless one.
    def require_provider_keys(self) -> ProviderKeys:
        if self.provider_keys is not None:
            return self.provider_keys
        if self.credentials is not None:
            return ProviderKeys(self.credentials.load().delivered())
        raise RuntimeError("the SDK installation carries no ProviderKeys")


# The installation is recorded on the `meiva` module object itself — the one process-wide thing it
# describes — rather than in a module global of its own. A loading value
# retains the original error of a failed load.
SLOT = "__sdk_installation__"


@dataclass(frozen=True)
class Loading:
    """An in-flight load, or its failure; neither is a successful installation."""

    installation: Installation | None = None
    failure: BaseException | None = None


LOADING = Loading()


def slot() -> Installation | Loading | None:
    """The raw holder value: an `Installation`, a `Loading` marker, or None."""
    value = getattr(meiva_module(), SLOT, None)
    return value if isinstance(value, (Installation, Loading)) else None


def installed() -> Installation | None:
    """The current installation, or None before `install` / after `uninstall`."""
    value = slot()
    if isinstance(value, Loading):
        return value.installation
    return value if isinstance(value, Installation) else None


def provider_keys() -> ProviderKeys:
    installation = installed()
    if installation is None:
        raise RuntimeError("the SDK installation carries no ProviderKeys")
    return installation.require_provider_keys()


def model_catalog() -> ModelFacts:
    installation = installed()
    if installation is None:
        raise RuntimeError("the SDK installation carries no ModelCatalog")
    return installation.require_catalog()


def require_model_endpoint() -> ModelEndpoint:
    installation = installed()
    if installation is None or installation.model_endpoint is None:
        raise RuntimeError("the SDK installation carries no model configuration (ModelCatalog)")
    return installation.model_endpoint
