from __future__ import annotations

import sys
from collections.abc import Iterator

import pytest


def plugin_registrations_present() -> bool:
    installation = sys.modules.get("meiva.sdk_surface.context.installation.state")
    if installation is None:
        return False
    installed: object = getattr(installation, "installed", None)
    return callable(installed) and installed() is not None


def drop_plugin_registrations() -> None:
    install = sys.modules.get("meiva.sdk_surface.lifecycle.install")
    if install is None:
        return
    uninstall: object = getattr(install, "uninstall", None)
    if callable(uninstall):
        _ = uninstall()


@pytest.fixture(autouse=True)
def _restore_plugin_registrations() -> Iterator[None]:
    started_empty = not plugin_registrations_present()
    yield
    if started_empty and plugin_registrations_present():
        drop_plugin_registrations()
