"""Install and remove the SDK's call counting, settings, context reader and skill roots."""

from __future__ import annotations

from typing import Unpack, assert_never

from . import meiva_module
from .installation import (
    LOADING,
    SLOT,
    CallCountingAdded,
    Installation,
    InstallOptions,
    Loading,
    Reversal,
    SDKDisabled,
    SdkSurface,
    installed,
    slot,
)
from .pure.plans.installation.attempt_plan import attempt_marked
from .pure.plans.installation.lifecycle_plan import rollback_outcome


def load_attempted() -> bool:
    return isinstance(slot(), Loading)


def mark_load_attempt() -> None:
    write = attempt_marked(slot())
    if write is not None:
        setattr(meiva_module(), SLOT, write.value)


# meiva:note
# Record a failed load in the slot, where `sdk_disable.raise_load_failure` finds it.
def mark_load_failed(exc: BaseException) -> None:
    setattr(meiva_module(), SLOT, Loading(installed(), exc))


# meiva:note
# Attempt every reversal, newest first; preserve a primary failure or raise the first cleanup
# failure.
def _run(undo: list[Reversal], primary: BaseException | None = None) -> None:
    failures: list[BaseException] = []
    while undo:
        record = undo.pop()
        try:
            match record:
                case SDKDisabled():
                    record.restore()
                case CallCountingAdded():
                    from . import call_counting

                    call_counting.uninstall(record.targets)
                case _:
                    assert_never(record)
        except BaseException as exc:
            failures.append(exc)
    settled = rollback_outcome(primary, failures)
    if settled is not None:
        raise settled


# meiva:note
# Install `surface` into `meiva` over the framework namespaces. `resolve_properties` is False for
# a process that must not evaluate a dynamic namespace's property surface while counting
# (an external harness process, the shared host). Raises `RuntimeError` when a
# previous installation is still in place (`uninstall()` first), or `BaseException` on an
# application/cleanup failure after undoing the applied pieces.
def install(
    surface: SdkSurface,
    *,
    resolve_properties: bool = True,
    **options: Unpack[InstallOptions],
) -> None:
    if installed() is not None:
        raise RuntimeError(
            "the SDK surface is already installed; uninstall() it before installing another surface"
        )
    from . import call_counting, sdk_disable

    prior = slot()
    setattr(meiva_module(), SLOT, LOADING)
    undo: list[Reversal] = []
    disabled = list(options.get("disabled_entries", ()))
    try:
        if disabled:
            sdk_disable.apply_entries(disabled, undo=undo)
        counted = call_counting.install(
            surface=call_counting.read_surface(
                meiva_module(), resolve_properties=resolve_properties
            ),
        )
        undo.append(CallCountingAdded(counted))
    except BaseException as exc:
        _run(undo, exc)
        setattr(meiva_module(), SLOT, prior)
        raise
    installation = Installation(
        read_project_context=surface.read_project_context,
        skill_providers=surface.skill_sources,
        counted=counted,
        disabled=frozenset(disabled),
        disable_batches=(tuple(disabled),),
        undo=tuple(undo),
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
# Remove the surface and return the installation it was.
def uninstall() -> Installation | None:
    installation = installed()
    if installation is None:
        # A `LOADING` marker is not an installation: leave it in place (a load may be
        # in flight; a failed attempt stays un-retried), a fresh install overwrites it.
        return None
    setattr(meiva_module(), SLOT, None)
    _run(list(installation.undo))
    return installation
