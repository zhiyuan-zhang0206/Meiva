from collections.abc import Generator
from contextlib import contextmanager

from meiva.sdk_surface.installation import NO_SURFACE
from meiva.support.context.extensions import ExtensionRegistry


def fleet_registry() -> ExtensionRegistry:
    from meiva_harness.features.fleet import agent_runtime

    return ExtensionRegistry(features=(("meiva_fleet", agent_runtime.contribute()),))


@contextmanager
def installed_fleet_surface() -> Generator[None]:
    """The SDK installed over its framework namespaces (the fleet feature adds no wraps)."""
    from meiva.sdk_surface import install

    install.install(NO_SURFACE)
    try:
        yield
    finally:
        install.uninstall()
