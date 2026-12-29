"""Explicit SDK model installation owned by consumer-local tests."""

from collections.abc import Iterator

import pytest

from base.host.env.tests.configuration import SettingValues
from meiva.sdk_surface.context.installation.state import Installation
from meiva.sdk_surface.context.installation.tests.installation_holder import held_installation
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.tests.packages.model_catalog import inert_keys

__all__ = ["model_installation", "sdk_model_owner"]


@pytest.fixture
def model_installation(model_catalog: ModelCatalog, setting_values: SettingValues) -> Installation:
    """Return an explicit SDK owner; the caller chooses when to install it."""
    return Installation.bare(
        catalog=model_catalog,
        provider_keys=inert_keys(model_catalog),
        authority=setting_values,
    )


@pytest.fixture
def sdk_model_owner(model_installation: Installation) -> Iterator[Installation]:
    """Hold the model installation as the process SDK root for direct SDK consumers.

    Installation/rollback tests pass model facts to their real installer instead.
    This fixture is opt-in; it never supplies a catalog to an unbound production root.
    """
    with held_installation(model_installation) as held:
        yield held
