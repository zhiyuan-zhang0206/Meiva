from meiva_harness.lm.factory import process_provider_keys
from meiva_harness.lm.tests.packages.lm.providers.fake_provider import catalog_of, fake_provider


def test_provider_keys_are_read_from_the_launch_environment() -> None:
    catalog = catalog_of(fake_provider())
    assert "TESTP_API_KEY" in catalog.key_envs
    assert not process_provider_keys(catalog, environ={}).present("TESTP_API_KEY")
    keys = process_provider_keys(catalog, environ={"TESTP_API_KEY": "sk-test"})
    assert keys.present("TESTP_API_KEY")
