from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from base.api_contracts.host.root import (
    DEFAULT_ROOT_PORT,
    ROOT_ACTIVATE_PATH,
    ROOT_STAGE_PATH,
    ROOT_START_PATH,
    ROOT_STATUS_PATH,
    ROOT_STOP_PATH,
    RootActivateReply,
    RootActivateRequest,
    RootLifecycleReply,
    RootLifecycleRequest,
    RootServiceState,
    RootStageReply,
    RootStatusReply,
)
from meiva_meta_harness.host_deploy.config import HostUnitConfig, LocalDeployConfig
from meiva_meta_harness.host_root.config import load_root_config, read_bearer_token


def _write_host_json(host_home: Path, payload: dict[str, object]) -> None:
    host_home.mkdir(parents=True, exist_ok=True)
    _ = (host_home / "host.json").write_text(json.dumps(payload), encoding="utf-8")


def _base_payload(tmp_path: Path, **deploy_overrides: object) -> dict[str, object]:
    deploy: dict[str, object] = {
        "python_bin": "/opt/toolchain/bin/python3.12",
        "uv_bin": "/opt/toolchain/bin/uv",
        "node_bin": "/opt/toolchain/bin/node",
        "pnpm_bin": "/opt/toolchain/bin/pnpm",
        "host_label": "meiva.host.mini",
        "web_label": "meiva.web.mini",
        "host": {"browser_session_db": str(tmp_path / "host" / "state" / "sessions.sqlite3")},
        **deploy_overrides,
    }
    return {
        "node": "mini",
        "cluster": "home",
        "port": 18281,
        "deploy": deploy,
    }


def test_root_wire_contracts_are_strict_and_roundtrip() -> None:
    assert DEFAULT_ROOT_PORT == 18283
    assert (
        ROOT_STATUS_PATH,
        ROOT_STOP_PATH,
        ROOT_START_PATH,
        ROOT_STAGE_PATH,
        ROOT_ACTIVATE_PATH,
    ) == (
        "/root/v1/status",
        "/root/v1/stop",
        "/root/v1/start",
        "/root/v1/stage",
        "/root/v1/activate",
    )

    status = RootStatusReply(
        node="mini",
        root_pid=42,
        root_sha="a" * 40,
        current_release="rel-1",
        previous_release="rel-0",
        host_healthy=True,
        web_healthy=True,
        services=(RootServiceState(name="host", label="meiva.host.mini", running=True, pid=10),),
        bridges=(),
    )
    assert RootStatusReply.model_validate_json(status.model_dump_json()) == status

    lifecycle_req = RootLifecycleRequest()
    assert lifecycle_req.include_bridges is True
    assert lifecycle_req.drain_timeout_s == 120.0
    assert lifecycle_req.health_timeout_s == 180.0
    assert lifecycle_req.web_health_timeout_s == 30.0
    assert RootLifecycleReply.model_validate_json(
        RootLifecycleReply(
            node="mini", ok=True, action="stop", stopped_or_started=("meiva.host.mini",)
        ).model_dump_json()
    ).ok

    stage_reply = RootStageReply(
        node="mini",
        ok=True,
        release_id="rel-abc",
        sha="b" * 40,
        staged_bridges=("meiva.bridge.antigravity.18",),
    )
    assert RootStageReply.model_validate_json(stage_reply.model_dump_json()) == stage_reply

    activate_req = RootActivateRequest(release_id="rel-abc")
    assert RootActivateRequest.model_validate_json(activate_req.model_dump_json()) == activate_req
    activate_reply = RootActivateReply(
        node="mini",
        ok=True,
        release_id="rel-abc",
        current_release="rel-abc",
        previous_release="rel-0",
        restarted_services=("host",),
        restarted_bridges=(),
    )
    assert RootActivateReply.model_validate_json(activate_reply.model_dump_json()) == activate_reply

    with pytest.raises(ValidationError):
        _ = RootActivateRequest(release_id="rel..escape")
    with pytest.raises(ValidationError):
        _ = RootLifecycleRequest.model_validate_json('{"unexpected": true}')
    with pytest.raises(ValidationError):
        _ = RootServiceState.model_validate_json(
            '{"name":"host","label":"l","running":true,"pid":"10"}'
        )


def test_local_deploy_config_validates_root_port(tmp_path: Path) -> None:
    cfg = LocalDeployConfig(
        python_bin=Path("/opt/python"),
        uv_bin=Path("/opt/uv"),
        host_label="meiva.host.mini",
        host=HostUnitConfig(browser_session_db=tmp_path / "sessions.sqlite3"),
    )
    assert cfg.root_port == DEFAULT_ROOT_PORT

    for bad_port in (8280, 8290):
        with pytest.raises(ValueError, match="root_port"):
            _ = LocalDeployConfig(
                python_bin=Path("/opt/python"),
                uv_bin=Path("/opt/uv"),
                host_label="meiva.host.mini",
                root_port=bad_port,
                host=HostUnitConfig(browser_session_db=tmp_path / "sessions.sqlite3"),
            )


def test_load_root_config_bind_and_port_checks(tmp_path: Path) -> None:
    host_home = tmp_path / "host"
    user_home = tmp_path / "user"
    _write_host_json(host_home, _base_payload(tmp_path))
    cfg = load_root_config(host_home, user_home=user_home)
    assert cfg.bind_host == "127.0.0.1"
    assert cfg.root_port == DEFAULT_ROOT_PORT
    assert cfg.local_port == 18281

    tailnet_payload = _base_payload(tmp_path, root_port=19283)
    tailnet_payload["peer"] = {
        "host": "10.10.20.30",
        "port": 18442,
        "protected_peer_network": "10.0.0.0/8",
        "endpoints": {},
    }
    _write_host_json(host_home, tailnet_payload)
    cfg = load_root_config(host_home, user_home=user_home)
    assert cfg.bind_host == "10.10.20.30"
    assert cfg.root_port == 19283

    public_payload = _base_payload(tmp_path)
    public_payload["peer"] = {"host": "8.8.8.8", "port": 18442, "endpoints": {}}
    _write_host_json(host_home, public_payload)
    with pytest.raises(ValueError, match="must bind to loopback or its protected peer network"):
        _ = load_root_config(host_home, user_home=user_home)

    collide_peer = _base_payload(tmp_path, root_port=18442)
    collide_peer["peer"] = {"host": "127.0.0.1", "port": 18442, "endpoints": {}}
    _write_host_json(host_home, collide_peer)
    with pytest.raises(ValueError, match=r"peer\.port"):
        _ = load_root_config(host_home, user_home=user_home)


def test_read_bearer_token_fails_closed(tmp_path: Path) -> None:
    host_home = tmp_path / "host"
    host_home.mkdir()
    assert read_bearer_token(host_home) is None

    token_file = host_home / "meiva.token"
    _ = token_file.write_text("secret-token-value\n", encoding="utf-8")
    token_file.chmod(0o644)
    assert read_bearer_token(host_home) is None

    token_file.chmod(0o600)
    assert read_bearer_token(host_home) == "secret-token-value"

    _ = token_file.write_text("has whitespace\n", encoding="utf-8")
    token_file.chmod(0o600)
    assert read_bearer_token(host_home) is None

    _ = token_file.write_text("   \n", encoding="utf-8")
    token_file.chmod(0o600)
    assert read_bearer_token(host_home) is None

    real = host_home / "other-token"
    _ = real.write_text("valid-token\n", encoding="utf-8")
    real.chmod(0o600)
    token_file.unlink()
    token_file.symlink_to(real)
    assert read_bearer_token(host_home) is None
