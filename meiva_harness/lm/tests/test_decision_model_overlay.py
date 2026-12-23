from base.host.env.tests.configuration import setting_str
from meiva_harness.lm.catalog import ModelCatalog


def test_the_default_skill_recall_model_is_a_registered_decision_model(
    model_catalog: ModelCatalog,
) -> None:
    assert setting_str("skill_recall_model") in model_catalog.decisions.models
