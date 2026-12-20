import pytest

from meiva_harness.lm.factory import process_provider_keys, validate_model_launch
from meiva_harness.lm.tests.packages.lm.providers.fake_provider import catalog_of, fake_provider


def test_provider_model_validation_reads_keys_from_the_launch_environment() -> None:
    catalog = catalog_of(fake_provider())
    assert "TESTP_API_KEY" in catalog.key_envs
    with pytest.raises(ValueError, match="TESTP_API_KEY"):
        validate_model_launch(
            model="testp-1",
            catalog=catalog,
            llm_override="",
            keys=process_provider_keys(catalog, environ={}),
        )

    assert (
        validate_model_launch(
            model="testp-1",
            catalog=catalog,
            llm_override="",
            keys=process_provider_keys(catalog, environ={"TESTP_API_KEY": "sk-test"}),
        )
        == "testp-1"
    )
