import pytest

from base.config.environment_read import environment_field_reader
from base.packages.plugins.flags import (
    UndeclaredFlag,
    UnknownFlag,
    read_declared_flag,
    validate_flag_key,
)

FLAG = "daemon.health_probe_agent_min"


@pytest.mark.parametrize(
    "key",
    [
        "nodot",
        "a.b.c",
        "",
        "bogus.x",
        "agent.bogus_field",
        "agent.health_probe_agent_min",
        "data_plane.db_url",
    ],
)
def test_invalid_or_sensitive_core_dependency_is_rejected(key: str) -> None:
    with pytest.raises(UnknownFlag) as caught:
        validate_flag_key(key)
    assert repr(key) in str(caught.value)


@pytest.mark.parametrize("key", ["bogus.x", "data_plane.db_url"])
def test_read_validates_the_whole_supplied_declaration(key: str) -> None:
    with pytest.raises(UnknownFlag):
        read_declared_flag(FLAG, (FLAG, key), environment_field_reader({}))


def test_read_requires_the_explicit_core_dependency() -> None:
    with pytest.raises(UndeclaredFlag):
        read_declared_flag(FLAG, (), environment_field_reader({}))


def test_declared_dependency_reads_the_callers_environment() -> None:
    assert validate_flag_key(FLAG) == FLAG
    read_field = environment_field_reader({"MEIVA_HEALTH_PROBE_AGENT_MIN": "7"})
    assert read_declared_flag(FLAG, (FLAG,), read_field) == 7


def test_read_passes_domain_and_field_to_the_callers_reader() -> None:
    seen: list[tuple[str, str]] = []

    def read_field(domain: str, field: str) -> object:
        seen.append((domain, field))
        return "value"

    assert read_declared_flag(FLAG, (FLAG,), read_field) == "value"
    assert seen == [("daemon", "health_probe_agent_min")]


def test_reader_failure_propagates_without_a_default() -> None:
    def read_field(domain: str, field: str) -> object:
        raise KeyError(f"{domain}.{field}")

    with pytest.raises(KeyError):
        read_declared_flag(FLAG, (FLAG,), read_field)
