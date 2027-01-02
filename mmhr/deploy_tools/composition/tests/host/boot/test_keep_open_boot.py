"""`harness_keep_open` of `host.json`, from the file to the idle policy of a real Host process."""

import json
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.api_contracts.runtime.agent.agent_contract import Harness
from base.paths import logs_dir
from mmhr.deploy_tools.composition.host_runtime import HOST_LOG_NAME
from mmhr.deploy_tools.composition.tests.host.boot_fixture import TOKEN, booted_host
from mmhr.deploy_tools.composition.tests.host.registry_fixture import seeded_home
from mmhr.fleet.config import read_fleet_bootstrap
from mmhr.host.host_bootstrap import meiva_token_file

_OBJECT = TypeAdapter(dict[str, object])


def _home(tmp_path: Path, **fields: object) -> tuple[Path, Path]:
    request, _ = seeded_home(tmp_path.resolve(), agents=0)
    document = _OBJECT.validate_json(request.config.read_bytes())
    _ = request.config.write_text(json.dumps({**document, **fields}), encoding="utf-8")
    return request.home.resolve(), request.config


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, {}),
        ({"harness_keep_open": {}}, {}),
        (
            {"harness_keep_open": {"antigravity": 5, "codex": 0}},
            {Harness.ANTIGRAVITY: 5, Harness.CODEX: 0},
        ),
    ],
)
def test_the_bootstrap_carries_the_sessions_kept_per_harness(
    tmp_path: Path, fields: dict[str, object], expected: dict[Harness, int]
) -> None:
    home, config = _home(tmp_path, **fields)
    assert read_fleet_bootstrap(config, home=home).local().harness_keep_open == expected


@pytest.mark.parametrize(
    "refused",
    [
        {"antigravity": -1},
        {"antigravity": 1.5},
        {"antigravity": "5"},
        {"antigravity": True},
        {"antigravity": None},
        {"agy": 5},
        5,
        None,
    ],
)
def test_the_bootstrap_refuses_an_unusable_number_of_sessions(
    tmp_path: Path, refused: object
) -> None:
    home, config = _home(tmp_path, harness_keep_open=refused)
    with pytest.raises(ValueError, match="harness_keep_open"):
        _ = read_fleet_bootstrap(config, home=home)


@pytest.mark.parametrize(
    ("fields", "expected"),
    [({}, "none"), ({"harness_keep_open": {"antigravity": 5}}, "antigravity 5")],
)
async def test_a_host_keeps_the_configured_number_of_sessions(
    tmp_path: Path, unused_tcp_port: int, fields: dict[str, object], expected: str
) -> None:
    home, config = _home(tmp_path, port=unused_tcp_port, **fields)
    token = meiva_token_file(home)
    _ = token.write_text(TOKEN)
    token.chmod(0o600)
    async with booted_host(home, config, unused_tcp_port, "host.log"):
        pass
    log = (logs_dir(home=home) / HOST_LOG_NAME).read_text(encoding="utf-8")
    assert f'Idle harness sessions kept open: {expected}"' in log
