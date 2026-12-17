from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    signed_origin,
    verify_document,
)
from scripts.host_ops.host_deploy import cli
from services.agent_runner.agent_host.invocation.host_runtime.config import read_config

_OBJECT = TypeAdapter(dict[str, object])


def _legacy_host_json(home: Path) -> Path:
    workspace = home / "workspace"
    workspace.mkdir()
    membership = signed_membership()
    placement = signed_origin()
    config = home / "host.json"
    _ = config.write_text(
        json.dumps(
            {
                "node": "mini",
                "cluster": CLUSTER,
                "operator_key": public_key(KEYS["operator"]).hex(),
                "genesis_digest": verify_document(membership).revision.digest,
                "membership": [
                    {
                        "payload": membership.signing_bytes().decode(),
                        "signature": membership.signature.hex(),
                    }
                ],
                "agents": [
                    {
                        "agent": str(AGENT),
                        "placement": [
                            {
                                "payload": placement.signing_bytes().decode(),
                                "signature": placement.signature.hex(),
                            }
                        ],
                        "workspace": str(workspace),
                        "activate": False,
                    }
                ],
                "local_token_file": str(home / "local-token"),
                "port": 45678,
            }
        ),
        encoding="utf-8",
    )
    config.chmod(0o600)
    return config


def test_host_registry_shrinks_and_exports_through_the_deploy_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path.resolve() / "host"
    home.mkdir()
    config = _legacy_host_json(home)
    legacy = read_config(config, home=home)

    assert cli.main(["host", "registry", "shrink", "--home", str(home)]) == 0
    report = _OBJECT.validate_json(capsys.readouterr().out)
    backup = report["backup_dir"]
    assert isinstance(backup, str)
    assert (Path(backup) / "host.json").is_file()
    assert len(config.read_bytes()) < 2048
    assert "agents" not in _OBJECT.validate_json(config.read_bytes())
    assert read_config(config, home=home) == legacy

    assert cli.main(["host", "registry", "export", "--home", str(home)]) == 0
    _ = capsys.readouterr()
    assert _OBJECT.validate_json(config.read_bytes())["agents"]
    assert read_config(config, home=home) == legacy

    assert cli.main(["host", "registry", "import", "--home", str(home)]) == 0
    assert _OBJECT.validate_json(capsys.readouterr().out)["imported"] is False
