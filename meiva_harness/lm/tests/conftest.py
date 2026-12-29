import pytest

from base.lm.decision.catalog import DecisionCatalog
from base.lm.pricing.archive import load_price_book
from base.log.tests.log_records import loguru_records as loguru_records
from meiva_harness.lm.catalog import CatalogBuilder, ModelCatalog


@pytest.fixture
def model_catalog() -> ModelCatalog:
    """The core price archive alone: real prices, no plugin bindings.

    The factory's ``MEIVA_LLM_OVERRIDE`` seam returns before model/binding
    resolution, so these tests price their rows from the archive and `base.lm`
    loads its opt-in fixtures separately from the skill index.
    """
    prices = load_price_book()
    return CatalogBuilder(prices, DecisionCatalog.of((), prices)).build()
