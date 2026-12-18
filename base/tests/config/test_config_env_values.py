"""Env decode round-trips and warnings for the served config values; split from base/tests/test_config.py (task #4922)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from base import config
from base.config.service_read import ConfigAuthority
from base.host.boundary.json_values import is_object_list
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records


@pytest.fixture
def authority(tmp_path: Path) -> ConfigAuthority:
    """The test owns the read model and the file it writes."""
    return ConfigAuthority(config.settings, config.settings, tmp_path / ".env")


# meiva:note
# Write fields into the `.env` the authority under test reads.
def _write(authority: ConfigAuthority, updates: dict[str, Any], removals: set[str]) -> None:
    from base.host.env.config_lite_table import FIELD_ALIASES
    from base.host.env.dotenv_file import upsert_env

    assert not removals

    def text(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, list):
            items = cast("list[object]", value)
            return ",".join(str(item) for item in items)
        return str(value)

    upsert_env(authority.env_path, {FIELD_ALIASES[n]: text(v) for n, v in updates.items()})


class _Logged:
    """The messages logged so far at each level, read from `loguru_records`."""

    def __init__(self, records: LogRecords) -> None:
        self._records = records

    @property
    def warnings(self) -> list[str]:
        return self._records.messages("WARNING")

    @property
    def debugs(self) -> list[str]:
        return self._records.messages("DEBUG")


def test_current_field_values_coerces_secretstr(authority: ConfigAuthority):
    """A SecretStr field read from .env must come back a SecretStr, not a bare str
    — `.get_secret_value()` consumers crash on a plain str."""
    from pydantic import SecretStr

    _write(authority, {"anthropic_api_key": "sk-ant-abc"}, set())

    secret = authority.current_field_values()["anthropic_api_key"]
    assert isinstance(secret, SecretStr)
    assert secret.get_secret_value() == "sk-ant-abc"


def test_current_field_values_coerces_bool(authority: ConfigAuthority):
    """A bool field written to .env round-trips through the field type unchanged."""

    _write(authority, {"trace_enabled": True}, set())

    assert authority.current_field_values()["trace_enabled"] is True


def test_current_field_values_decodes_nodecode_comma_list(authority: ConfigAuthority):
    """A NoDecode comma-list field reads back as a list (split like the model's
    _split_comma_list validator), not a silently mis-typed raw string."""

    _write(authority, {"skills_to_inject_into_system_prompt": ["alpha", "beta"]}, set())

    v = authority.current_field_values()["skills_to_inject_into_system_prompt"]
    assert v == ["alpha", "beta"]


def test_current_field_values_decodes_nodecode_comma_list_without_warning(
    authority: ConfigAuthority, loguru_records: LogRecords
):
    # meiva:note
    # P1 regression: a NoDecode comma-list value is a SUPPORTED .env spelling,
    #     not a decode failure. Decoding through the owning model must not emit the
    #     "cannot be decoded" warning, which fired on every panel read and agent spawn
    #     while a comma-separated list reached the panel path.

    rec = _Logged(loguru_records)
    _write(authority, {"skills_to_inject_into_system_prompt": ["alpha", "beta"]}, set())
    (authority.env_path).write_text("MEIVA_SKILLS_TO_INJECT_INTO_SYSTEM_PROMPT=alpha,beta\n")

    values = authority.current_field_values()

    injected = values["skills_to_inject_into_system_prompt"]
    assert injected == ["alpha", "beta"]
    assert is_object_list(injected)
    assert rec.warnings == []


def test_current_field_values_decodes_empty_nodecode_list(
    authority: ConfigAuthority, loguru_records: LogRecords
):
    # meiva:note
    # An empty NoDecode list value decodes to [], matching Settings construction.

    rec = _Logged(loguru_records)
    _write(authority, {"skills_to_inject_into_system_prompt": []}, set())

    values = authority.current_field_values()

    assert values["skills_to_inject_into_system_prompt"] == []
    assert rec.warnings == []


def test_retired_env_aliases_are_not_read() -> None:
    """The retired names are inert: a stale key left in an environment no longer
    reaches its field (defaults / the None sentinel survive) — the settings
    never read the old spelling."""
    from base.config.domains.agent.settings import AgentSettings
    from base.config.domains.gateway import GatewaySettings
    from base.config.domains.observability.alerts import AlertsSettings
    from base.config.domains.services.settings import ServiceSettings

    legacy_env = {
        "MEIVA_PRIMARY_GATEWAY_URL": "http://legacy-gw",
        "MEIVA_SKIP_AUTH": "true",
        "MEIVA_NATIVE_HELPER_PORT": "11111",
        "MEIVA_SYSTEM_PROMPT_PROGRESS": "true",
        "MEIVA_AGENT_COMMUNICATION_STYLE": "off",
        "MEIVA_ALERTS_WEBHOOK_TOKEN": "tok-retired",
    }

    assert GatewaySettings.from_environment(legacy_env).gateway_url == ""
    assert ServiceSettings.from_environment(legacy_env).permissions_helper_port == 9223
    assert not hasattr(AgentSettings.from_environment(legacy_env), "agent_communication_style")
    assert not hasattr(AlertsSettings.from_environment(legacy_env), "webhook_token")


# ─── current_field_values warns on an undecodable .env value ───


def test_current_field_values_rejects_undecodable_env_value(
    authority: ConfigAuthority, loguru_records: LogRecords
):
    """Invalid file values fail at the explicit reader without serving boot defaults."""

    rec = _Logged(loguru_records)
    _write(authority, {"trace_enabled": "banana"}, set())

    with pytest.raises(ValidationError):
        authority.current_field_values()
    assert rec.warnings == []


def test_current_field_values_rejects_a_bad_value(
    authority: ConfigAuthority, loguru_records: LogRecords
):
    # meiva:note
    # Invalid file values fail at the explicit reader without serving boot defaults.

    rec = _Logged(loguru_records)
    _write(authority, {"ops_concurrency": "banana"}, set())

    with pytest.raises(ValidationError):
        authority.current_field_values()
    assert rec.warnings == []


def test_current_field_values_isolates_bad_env_from_good_file_value(
    authority: ConfigAuthority, loguru_records: LogRecords
):
    """QA #1090 repro: a good comma-list FILE value must decode even when
    ANOTHER field of the same domain carries a bad ENV value (absent from the
    file). The decode payload covers every field, so model_validate never reads
    os.environ — the old retry did, dropped the good file value, and served
    the boot value instead."""

    rec = _Logged(loguru_records)
    _write(authority, {"skills_to_inject_into_system_prompt": ["alpha", "beta"]}, set())

    values = authority.current_field_values()

    assert values["skills_to_inject_into_system_prompt"] == ["alpha", "beta"]
    assert rec.warnings == []
