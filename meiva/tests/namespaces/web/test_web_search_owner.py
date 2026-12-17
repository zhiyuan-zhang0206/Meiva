from __future__ import annotations

import importlib
from collections.abc import Iterator
from dataclasses import replace

import pytest

import meiva
from base.agents.context import MeivaContext
from base.agents.context.clients import ClientSet
from base.agents.sdk.tests.sampling_owners import fixed_sampling_owner
from base.clock.tests.seeded_rng import seeded_rng
from base.packages.plugin_config_images import DiskPluginConfigImages
from base.packages.plugins.extensions import EMPTY
from base.paths.home import resolve_meiva_home
from base.telemetry.tests.capture.event_capture import EmittedEvents
from base.telemetry.tests.capture.event_capture import emitted_events as emitted_events
from meiva.sdk_surface import install, process_context
from meiva.sdk_surface.installation import installed
from meiva.web import wiring


@pytest.fixture
def non_model_installation(emitted_events: EmittedEvents) -> Iterator[None]:
    """Install the real SDK with no model catalog in a context whose launch environment carries a
    search key, restored after the test."""
    sampling = fixed_sampling_owner()
    previous = getattr(meiva, "context", None)
    clients = ClientSet(pipeline_factory=emitted_events.producer)
    process_context.bind_context(
        replace(previous or MeivaContext(), clients=clients, environ={"BRAVE_API_KEY": "owner-key"})
    )
    install.install(
        EMPTY,
        sampling=sampling,
        clients=clients,
        config_images=DiskPluginConfigImages(resolve_meiva_home()),
    )
    try:
        yield
    finally:
        install.uninstall()
        sampling.close()
        if previous is None:
            process_context.unbind_context()
        else:
            process_context.bind_context(previous)


@pytest.mark.usefixtures("non_model_installation")
def test_fetch_reports_a_missing_model_configuration() -> None:
    with pytest.raises(meiva.web.FetchError) as caught:
        meiva.web.fetch([("https://example.com/article", "summarize")])

    assert "model configuration" in str(caught.value)
    assert "ModelCatalog" in str(caught.value)


# meiva:note
# Search needs no model: its deps build with no catalog installed, and take the provider key from
# the bound context's launch environment.
@pytest.mark.usefixtures("non_model_installation")
def test_search_reads_no_model_configuration() -> None:
    deps = wiring.search_deps(rng=seeded_rng())

    assert deps.brave.api_key is not None
    assert deps.brave.api_key.get_secret_value() == "owner-key"


def test_wiring_import_reads_no_configuration() -> None:
    assert installed() is None
    importlib.reload(wiring)
