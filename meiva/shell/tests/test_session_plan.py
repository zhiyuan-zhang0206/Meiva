# meiva:note
# What a session may be called and live for, and the environment a session starts with.
from __future__ import annotations

from pathlib import Path

import pytest

from base.tests.agent_ids import agent_uuid
from meiva.shell.session_env import SessionHost, session_environment
from meiva.shell.session_plan import (
    MAX_SYSTEM_TTL_SECONDS,
    MAX_TTL_SECONDS,
    validate_name,
    validate_ttl,
)

PREFIX = "meiva-agent-7-shell-"


def test_validate_ttl_accepts_exactly_max() -> None:
    assert validate_ttl(float(MAX_TTL_SECONDS)) == 86400.0
    with pytest.raises(ValueError, match="ttl"):
        validate_ttl(86400.001)


@pytest.mark.parametrize("ttl", [0.0, float("nan")])
def test_validate_ttl_refuses_a_deadline_that_is_not_in_the_future(ttl: float) -> None:
    with pytest.raises(ValueError, match="finite and greater than zero"):
        validate_ttl(ttl)
    with pytest.raises(ValueError, match="finite and greater than zero"):
        validate_ttl(ttl, system=True)


def test_a_system_session_uses_the_absolute_72_hour_cap() -> None:
    assert validate_ttl(float(MAX_SYSTEM_TTL_SECONDS), system=True) == float(MAX_SYSTEM_TTL_SECONDS)
    with pytest.raises(ValueError, match="at most 259200 seconds"):
        validate_ttl(float(MAX_SYSTEM_TTL_SECONDS) + 0.001, system=True)
    with pytest.raises(ValueError, match="at most 86400 seconds"):
        validate_ttl(float(MAX_SYSTEM_TTL_SECONDS))


def test_a_name_must_be_a_lowercase_slug() -> None:
    with pytest.raises(ValueError, match="lowercase slug"):
        validate_name("Dev Server")


def _host() -> SessionHost:
    return SessionHost(
        checkout=Path("/checkout"),
        launch_facts={
            "MEIVA_PYTHON_EXECUTABLE": "/checkout/.venv/bin/python",
            "VIRTUAL_ENV": "/checkout/.venv",
        },
    )


def test_a_session_outside_the_checkout_keeps_its_interpreter_but_not_activation() -> None:
    host = _host()
    env = session_environment(host, activate_venv=False, agent_id=agent_uuid(41))
    assert "VIRTUAL_ENV" not in env
    assert env["MEIVA_PYTHON_EXECUTABLE"] == "/checkout/.venv/bin/python"
    assert host.launch_facts["VIRTUAL_ENV"] == "/checkout/.venv"


def test_a_session_exports_its_owner_uuid_and_workspace() -> None:
    workspace = Path("/meiva/workspaces") / str(agent_uuid(41))
    host = SessionHost(
        checkout=Path("/checkout"),
        launch_facts={"MEIVA_WORKSPACE": "/stale"},
        workspace=workspace,
    )
    env = session_environment(host, activate_venv=True, agent_id=agent_uuid(41))
    assert env["MEIVA_AGENT_ID"] == str(agent_uuid(41))
    assert env["MEIVA_WORKSPACE"] == str(workspace)


def test_a_uuid_only_session_drops_an_inherited_owner() -> None:
    host = SessionHost(
        checkout=Path("/checkout"),
        launch_facts={"MEIVA_AGENT_ID": "41", "MEIVA_WORKSPACE": "/stale"},
    )
    env = session_environment(host, activate_venv=True, agent_id=None)
    assert "MEIVA_AGENT_ID" not in env
    assert "MEIVA_WORKSPACE" not in env
