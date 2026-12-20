from __future__ import annotations

import json
from pathlib import Path

import pytest

from meiva_meta_harness.host.host_bootstrap import DEFAULT_HOST_PORT, default_local_token_file
from meiva_meta_harness.host_deploy.config import HostUnitConfig, LocalDeployConfig
from meiva_meta_harness.host_deploy.node_deploy import (
    LEGACY_LOCAL_TOKEN_FILE_NAME,
    finalize_local_token_file,
    migrate_local_token_file,
    read_configured_token_file,
    running_host_local_endpoint,
)
from meiva_meta_harness.host_deploy.wire import (
    DeployActionRequest,
    DeployPrepareRequest,
    DeployWireError,
    ReleaseAnnouncement,
    verify_deploy_action,
)

_COMMIT = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
_DIGEST = "b" * 64


def test_local_deploy_config_optional_defaults_and_strict() -> None:
    parsed = LocalDeployConfig.model_validate_json(
        json.dumps(
            {
                "python_bin": "/opt/homebrew/bin/python3.12",
                "uv_bin": "/opt/homebrew/bin/uv",
                "node_bin": "/opt/homebrew/bin/node",
                "pnpm_bin": "/opt/homebrew/bin/pnpm",
                "host_label": "io.meiva.host.mini",
                "web_label": "io.meiva.web.mini",
                "host": {"browser_session_db": "/Users/mini/.meiva/host/state/sessions.sqlite3"},
                "uv_cache_dir": "/Users/mini/.cache/uv",
                "pnpm_store_path": "/Users/mini/.local/share/pnpm/store",
            }
        )
    )
    assert parsed.keep_releases == 2
    assert parsed.min_free_mb == 2048

    with pytest.raises(ValueError, match="extra_forbidden"):
        _ = LocalDeployConfig.model_validate_json(
            json.dumps(
                {
                    "python_bin": "/opt/homebrew/bin/python3.12",
                    "uv_bin": "/opt/homebrew/bin/uv",
                    "host_label": "io.meiva.host.mini",
                    "host": {
                        "browser_session_db": "/Users/mini/.meiva/host/state/sessions.sqlite3"
                    },
                    "controller_nodes": ["air"],
                }
            )
        )

    with pytest.raises(ValueError, match="absolute"):
        _ = LocalDeployConfig(
            python_bin=Path("relative/python"),
            uv_bin=Path("/opt/homebrew/bin/uv"),
            host_label="io.meiva.host.mini",
            host=HostUnitConfig(
                browser_session_db=Path("/Users/mini/.meiva/host/state/sessions.sqlite3")
            ),
        )

    with pytest.raises(ValueError, match="node_bin and pnpm_bin"):
        _ = LocalDeployConfig(
            python_bin=Path("/opt/homebrew/bin/python3.12"),
            uv_bin=Path("/opt/homebrew/bin/uv"),
            host_label="io.meiva.host.mini",
            web_label="io.meiva.web.mini",
            host=HostUnitConfig(
                browser_session_db=Path("/Users/mini/.meiva/host/state/sessions.sqlite3")
            ),
        )


def test_release_announcement_and_prepare_are_unsigned_and_strict() -> None:
    ann = ReleaseAnnouncement(
        release_id=f"rel-{_COMMIT[:10]}",
        commit_sha=_COMMIT,
        bundle_sha256=_DIGEST,
        bundle_bytes=1024,
        source_node="air",
    )
    prepare = DeployPrepareRequest(announcement=ann)
    assert prepare.announcement == ann
    with pytest.raises(ValueError, match="extra_forbidden"):
        _ = DeployPrepareRequest.model_validate_json(
            json.dumps(
                {
                    "signed_announcement": {
                        "announcement": ann.model_dump(mode="json"),
                        "signer_kind": "node",
                        "signature_hex": "0" * 128,
                    }
                }
            )
        )
    with pytest.raises(ValueError, match="extra_forbidden"):
        _ = ReleaseAnnouncement.model_validate_json(
            json.dumps({**ann.model_dump(mode="json"), "cluster": "preview-a"})
        )


def test_deploy_action_verification_checks_target_and_action() -> None:
    req = DeployActionRequest(
        target_node="mini",
        action="activate",
        release_id=f"rel-{_COMMIT[:10]}",
    )
    assert verify_deploy_action(req, expected_action="activate", local_node="mini") == req
    with pytest.raises(DeployWireError, match="another node"):
        _ = verify_deploy_action(req, expected_action="activate", local_node="air")
    with pytest.raises(DeployWireError, match="action mismatch"):
        _ = verify_deploy_action(req, expected_action="status", local_node="mini")
    with pytest.raises(ValueError, match="extra_forbidden"):
        _ = DeployActionRequest.model_validate_json(
            json.dumps(
                {
                    "target_node": "mini",
                    "action": "status",
                    "release_id": "rel-1",
                    "cluster": "preview-a",
                    "source_node": "air",
                    "nonce": "nonce-0001",
                }
            )
        )


def _delta_ann(
    *, bundle_bytes: int = 10, delta_bytes: int = 0, delta: bool = False, base: str | None = None
) -> ReleaseAnnouncement:
    return ReleaseAnnouncement(
        release_id="rel-d",
        commit_sha=_COMMIT,
        bundle_sha256=_DIGEST,
        bundle_bytes=bundle_bytes,
        delta_bundle_sha256=_DIGEST if delta else None,
        delta_bundle_bytes=delta_bytes,
        base_release_id=base,
        source_node="air",
    )


def test_release_announcement_delta_requires_bytes_and_base() -> None:
    assert _delta_ann(delta=True, delta_bytes=3, base="rel-b").base_release_id == "rel-b"
    with pytest.raises(ValueError, match="delta bundle requires"):
        _ = _delta_ann(delta=True, base="rel-b")
    with pytest.raises(ValueError, match="delta bundle requires"):
        _ = _delta_ann(delta=True, delta_bytes=3)
    with pytest.raises(ValueError, match="greater than 0"):
        _ = _delta_ann(bundle_bytes=0)


def test_configured_token_file_defaults_to_the_home_convention(tmp_path: Path) -> None:
    config = tmp_path / "host.json"
    _ = config.write_text('{"node": "mini"}', encoding="utf-8")
    assert read_configured_token_file(config) == str(default_local_token_file(tmp_path))
    _ = config.write_text('{"local_token_file": "/srv/token"}', encoding="utf-8")
    assert read_configured_token_file(config) == "/srv/token"
    assert read_configured_token_file(tmp_path / "missing.json") is None


def test_running_host_endpoint_reads_the_bootstrap(tmp_path: Path) -> None:
    config = tmp_path / "host.json"
    _ = config.write_text('{"node": "mini", "peer": {"port": 18442}}', encoding="utf-8")
    assert running_host_local_endpoint(config) == (
        DEFAULT_HOST_PORT,
        default_local_token_file(tmp_path),
    )
    # A home the token-file rename has not reached yet still serves the pre-rename token.
    legacy = tmp_path / LEGACY_LOCAL_TOKEN_FILE_NAME
    _ = legacy.write_bytes(b"t" * 40)
    assert running_host_local_endpoint(config) == (DEFAULT_HOST_PORT, legacy)
    _ = config.write_text(
        json.dumps({"port": 18290, "local_token_file": "/srv/token"}), encoding="utf-8"
    )
    assert running_host_local_endpoint(config) == (18290, Path("/srv/token"))
    for bad in ('"18290"', "true", "0"):
        _ = config.write_text(f'{{"port": {bad}}}', encoding="utf-8")
        with pytest.raises(ValueError, match="invalid local listener port"):
            _ = running_host_local_endpoint(config)


_TOKEN_BYTES = b"t" * 40 + b"\n"


def _legacy_home(tmp_path: Path) -> tuple[Path, Path, Path]:
    legacy = tmp_path / LEGACY_LOCAL_TOKEN_FILE_NAME
    _ = legacy.write_bytes(_TOKEN_BYTES)
    legacy.chmod(0o600)
    config = tmp_path / "host.json"
    _ = config.write_text(
        json.dumps({"node": "mini", "local_token_file": str(legacy)}, indent=2), encoding="utf-8"
    )
    config.chmod(0o600)
    return legacy, config, default_local_token_file(tmp_path)


def test_token_file_migrate_copies_privately_and_repoints_the_config(tmp_path: Path) -> None:
    legacy, config, target = _legacy_home(tmp_path)
    step = migrate_local_token_file(tmp_path, config)
    assert (step.copied, step.config_updated, step.token_file) == (True, True, str(target))
    assert target.read_bytes() == _TOKEN_BYTES
    assert target.stat().st_mode & 0o777 == 0o600
    assert config.stat().st_mode & 0o777 == 0o600
    # The old file stays until `finalize` removes it after the health check.
    assert legacy.read_bytes() == _TOKEN_BYTES
    assert json.loads(config.read_text(encoding="utf-8")) == {
        "node": "mini",
        "local_token_file": str(target),
    }
    assert read_configured_token_file(config) == str(target)
    again = migrate_local_token_file(tmp_path, config)
    assert (again.copied, again.config_updated) == (False, False)


def test_token_file_migrate_refuses_diverged_or_missing_tokens(tmp_path: Path) -> None:
    _legacy, config, target = _legacy_home(tmp_path)
    _ = target.write_bytes(b"u" * 40)
    with pytest.raises(ValueError, match="differs"):
        _ = migrate_local_token_file(tmp_path, config)
    empty = tmp_path / "empty"
    empty.mkdir()
    _ = (empty / "host.json").write_text("{}", encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        _ = migrate_local_token_file(empty, empty / "host.json")


def test_token_file_finalize_removes_the_old_file_only_after_migrate(tmp_path: Path) -> None:
    legacy, config, target = _legacy_home(tmp_path)
    with pytest.raises(ValueError, match="still names"):
        _ = finalize_local_token_file(tmp_path, config)
    _ = migrate_local_token_file(tmp_path, config)
    step = finalize_local_token_file(tmp_path, config)
    assert step.legacy_removed is True
    assert not legacy.exists()
    assert target.read_bytes() == _TOKEN_BYTES
    assert finalize_local_token_file(tmp_path, config).legacy_removed is False


def test_deploy_config_proxy_is_typed_closed_and_host_origins_validate() -> None:
    from base.host.env.processes import NETWORK_PROXY_KEYS

    proxy = dict.fromkeys(sorted(NETWORK_PROXY_KEYS), "http://proxy.invalid:8080")
    parsed = LocalDeployConfig.model_validate_json(
        json.dumps(
            {
                "python_bin": "/opt/python",
                "uv_bin": "/opt/uv",
                "host_label": "io.meiva.host.mini",
                "host": {
                    "browser_origins": ["https://mini.example"],
                    "browser_session_db": "/opt/host/state/sessions.sqlite3",
                },
                "env": proxy,
            }
        )
    )
    assert parsed.env == proxy
    for bad_env, match in (
        ({"OPENAI_API_KEY": "x"}, "credential name"),
        ({"SOME_KNOB": "x"}, "network proxy keys"),
    ):
        with pytest.raises(ValueError, match=match):
            _ = LocalDeployConfig.model_validate_json(
                json.dumps(
                    {
                        "python_bin": "/opt/python",
                        "uv_bin": "/opt/uv",
                        "host_label": "io.meiva.host.mini",
                        "host": {"browser_session_db": "/opt/host/state/sessions.sqlite3"},
                        "env": bad_env,
                    }
                )
            )
    with pytest.raises(ValueError, match="must not repeat"):
        _ = LocalDeployConfig.model_validate_json(
            json.dumps(
                {
                    "python_bin": "/opt/python",
                    "uv_bin": "/opt/uv",
                    "host_label": "io.meiva.host.mini",
                    "host": {
                        "browser_origins": ["https://mini.example", "https://mini.example"],
                        "browser_session_db": "/opt/host/state/sessions.sqlite3",
                    },
                }
            )
        )
