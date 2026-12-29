from collections.abc import Generator
from contextlib import contextmanager

from meiva.sdk_surface.context.installation.state import NO_SURFACE


@contextmanager
def installed_fleet_surface() -> Generator[None]:
    """The SDK installed over its framework namespaces (the fleet feature adds no wraps)."""
    from meiva.sdk_surface.lifecycle import install

    install.install(NO_SURFACE)
    try:
        yield
    finally:
        install.uninstall()
