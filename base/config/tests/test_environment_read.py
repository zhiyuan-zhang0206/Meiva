import pytest

from base.config.environment_read import environment_field_reader


def test_a_field_reads_from_the_supplied_environment_or_its_default() -> None:
    read = environment_field_reader({"MEIVA_BROWSER_CDP_PORT": "9333"})
    assert read("services", "browser_cdp_port") == 9333
    assert read("sandbox", "mcp_connect_timeout_seconds") == pytest.approx(60.0)


def test_one_domains_invalid_value_does_not_fail_another_domain() -> None:
    read = environment_field_reader(
        {"MEIVA_BROWSER_CDP_PORT": "not-a-port", "MEIVA_MACHINE_NAME": "desk"}
    )
    assert read("general", "machine_name") == "desk"
    with pytest.raises(ValueError, match=r"MEIVA_BROWSER_CDP_PORT|browser_cdp_port"):
        read("services", "browser_cdp_port")


def test_an_unknown_domain_or_field_is_refused() -> None:
    read = environment_field_reader({})
    with pytest.raises(KeyError):
        read("nowhere", "x")
    with pytest.raises(KeyError, match="no field"):
        read("general", "not_a_field")
