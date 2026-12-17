from collections.abc import Generator
from contextlib import contextmanager

from base.agents.context.extensions import ExtensionRegistry
from base.agents.sdk.tests.sampling_owners import fixed_sampling_owner
from meiva.sdk_surface.installation import NO_SURFACE


def fleet_registry() -> ExtensionRegistry:
    from meiva_builtins.features.fleet import agent_runtime

    return ExtensionRegistry(features=(("meiva_fleet", agent_runtime.contribute()),))


@contextmanager
def installed_fleet_surface() -> Generator[None]:
    """The SDK installed over its framework namespaces (the fleet feature adds no wraps)."""
    from meiva.sdk_surface import install

    install.install(NO_SURFACE, sampling=fixed_sampling_owner())
    try:
        yield
    finally:
        install.uninstall()
