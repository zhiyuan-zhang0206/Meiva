"""`write_pool_max_connections` of `host.json`, from the file to the pool of a real Host process."""

import json
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.paths import logs_dir
from meiva_meta_harness.deploy_tools.composition.host_runtime import HOST_LOG_NAME
from meiva_meta_harness.deploy_tools.composition.tests.host.boot_fixture import TOKEN, booted_host
from meiva_meta_harness.deploy_tools.composition.tests.host.registry_fixture import seeded_home
from meiva_meta_harness.fleet.config import read_fleet_bootstrap
from meiva_meta_harness.host.host_bootstrap import meiva_token_file

_OBJECT = TypeAdapter(dict[str, object])


def _home(tmp_path: Path, **fields: object) -> tuple[Path, Path]:
    request, _ = seeded_home(tmp_path.resolve(), agents=0)
    document = _OBJECT.validate_json(request.config.read_bytes())
    _ = request.config.write_text(json.dumps({**document, **fields}), encoding="utf-8")
    return request.home.resolve(), request.config


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, 256),
        ({"write_pool_max_connections": 1}, 1),
        ({"write_pool_max_connections": 64}, 64),
        ({"write_pool_max_connections": 512}, 512),
        ({"write_pool_max_connections": 2048}, 2048),
    ],
)
def test_the_bootstrap_carries_the_write_pool_limit(
    tmp_path: Path, fields: dict[str, object], expected: int
) -> None:
    home, config = _home(tmp_path, **fields)
    node = read_fleet_bootstrap(config, home=home).local()
    assert node.write_pool_max_connections == expected


@pytest.mark.parametrize("refused", [0, -1, 2049, "64", 1.5, True, None])
def test_the_bootstrap_refuses_an_unusable_write_pool_limit(
    tmp_path: Path, refused: object
) -> None:
    home, config = _home(tmp_path, write_pool_max_connections=refused)
    with pytest.raises(ValueError, match="write_pool_max_connections"):
        _ = read_fleet_bootstrap(config, home=home)


@pytest.mark.parametrize(
    ("fields", "expected"), [({}, 256), ({"write_pool_max_connections": 64}, 64)]
)
async def test_a_host_opens_its_write_pool_with_the_configured_limit(
    tmp_path: Path, unused_tcp_port: int, fields: dict[str, object], expected: int
) -> None:
    home, config = _home(tmp_path, port=unused_tcp_port, **fields)
    token = meiva_token_file(home)
    _ = token.write_text(TOKEN)
    token.chmod(0o600)
    async with booted_host(home, config, unused_tcp_port, "host.log"):
        pass
    log = (logs_dir(home=home) / HOST_LOG_NAME).read_text(encoding="utf-8")
    assert f"agent.db write pool: at most {expected} connections" in log
