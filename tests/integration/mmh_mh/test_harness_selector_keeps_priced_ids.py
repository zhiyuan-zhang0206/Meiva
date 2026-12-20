from meiva_harness.lm.catalog import ModelCatalog
from meiva_meta_harness.domain.model.harness_models import resolve_harness_catalog_model


def test_a_harness_selector_never_rewrites_a_priced_model_id(model_catalog: ModelCatalog) -> None:
    prices = model_catalog.prices
    for model in [*prices.archive, *prices.plugin]:
        assert resolve_harness_catalog_model(model, prices) == model
