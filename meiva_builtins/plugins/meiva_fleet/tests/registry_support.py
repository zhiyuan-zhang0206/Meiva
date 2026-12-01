from collections.abc import Generator
from contextlib import contextmanager

from base.agents.sdk.tests.sampling_owners import fixed_sampling_owner
from base.packages.plugin_config_images import DiskPluginConfigImages
from base.packages.plugins.extensions import ExtensionRegistry
from base.paths.home import resolve_meiva_home


def fleet_registry() -> ExtensionRegistry:
    from meiva_builtins.plugins.meiva_fleet import agent_runtime

    return ExtensionRegistry((("meiva_fleet", agent_runtime.contribute()),))


@contextmanager
def installed_fleet_surface() -> Generator[ExtensionRegistry]:
    from meiva.sdk_surface import install

    admitted = install.install(
        fleet_registry(),
        config_images=DiskPluginConfigImages(resolve_meiva_home()),
        sampling=fixed_sampling_owner(),
    )
    try:
        yield admitted
    finally:
        install.uninstall()
