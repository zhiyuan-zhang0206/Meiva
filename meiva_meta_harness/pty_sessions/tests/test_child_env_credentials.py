from pathlib import Path

import pytest

from base.host.env.credential_contract import CREDENTIAL_NAMES
from base.host.env.processes import ProcessHomes
from meiva.support.sessions.pty import protocol
from meiva_meta_harness.pty_sessions.service import RequestError, child_env

_HOMES = ProcessHomes(Path("/account"), Path("/host"), Path("/meiva"))


def test_shell_environment_uses_the_service_base_and_validated_launch_facts() -> None:
    base = dict.fromkeys(CREDENTIAL_NAMES, "secret")
    base.update(
        HOME="/wrong",
        PATH="/unit/bin:/usr/bin",
        HTTPS_PROXY="http://proxy.example",
        VIRTUAL_ENV="/foreign",
        MEIVA_PROCESS_PROFILE="runner",
        UNRELATED="unrelated",
    )
    env = child_env(
        {
            "LANG": "C",
            "MEIVA_AGENT_ID": "01900000-0000-7000-8000-000000000031",
            "MEIVA_PYTHON_EXECUTABLE": "/venv/bin/python",
        },
        base_environ=base,
        homes=_HOMES,
    )
    assert CREDENTIAL_NAMES.isdisjoint(env)
    assert {"VIRTUAL_ENV", "MEIVA_PROCESS_PROFILE", "UNRELATED"}.isdisjoint(env)
    assert env["PATH"].startswith("/venv/bin:/unit/bin:/usr/bin:")
    assert env["HTTPS_PROXY"] == "http://proxy.example"
    assert env["HOME"] == "/account"
    assert env["MEIVA_NODE_HOME"] == "/host"
    assert env["MEIVA_HOME"] == "/meiva"
    assert env["TERM"] == "xterm-256color"
    assert env["LANG"] == "C"
    assert env["MEIVA_AGENT_ID"] == "01900000-0000-7000-8000-000000000031"


@pytest.mark.parametrize(
    "name", sorted(CREDENTIAL_NAMES | {"MEIVA_API_TOKEN", "MEIVA_DB_URL", "HOME", "HTTPS_PROXY"})
)
def test_shell_request_rejects_undeclared_overlays(name: str) -> None:
    with pytest.raises(RequestError, match=name) as caught:
        child_env({name: "asked-for"}, base_environ={}, homes=_HOMES)
    assert caught.value.code == protocol.BAD_REQUEST
