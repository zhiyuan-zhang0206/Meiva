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
from base.lm.catalog.provider_keys import ProviderKeys
from meiva.sdk_surface import install, process_context
from meiva.sdk_surface.installation import NO_SURFACE, installed
from meiva.web import wiring


@pytest.fixture
def non_model_installation() -> Iterator[None]:
    """Install the real SDK with no model catalog but explicit provider keys, restored after the
    test."""
    sampling = fixed_sampling_owner()
    previous = getattr(meiva, "context", None)
    clients = ClientSet()
    process_context.bind_context(replace(previous or MeivaContext(), clients=clients))
    install.install(
        NO_SURFACE,
        sampling=sampling,
        provider_keys=ProviderKeys({"BRAVE_API_KEY": "owner-key"}),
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
# the single credentials-backed ProviderKeys value.
@pytest.mark.usefixtures("non_model_installation")
def test_search_reads_no_model_configuration() -> None:
    deps = wiring.search_deps(rng=seeded_rng())

    assert deps.brave.api_key is not None
    assert deps.brave.api_key.get_secret_value() == "owner-key"


def test_wiring_import_reads_no_configuration() -> None:
    assert installed() is None
    importlib.reload(wiring)
