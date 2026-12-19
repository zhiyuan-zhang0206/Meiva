from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from base.cluster.authority.peer_contract.tests.signing import (
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import NodeKey
from base.host.host_bootstrap import DEFAULT_HOST_PORT, default_local_token_file
from services.agent_runner.host_deploy.config import LocalDeployConfig
from services.agent_runner.host_deploy.node_deploy import (
    LEGACY_LOCAL_TOKEN_FILE_NAME,
    finalize_local_token_file,
    migrate_local_token_file,
    read_configured_token_file,
    running_host_local_endpoint,
)
from services.agent_runner.host_deploy.wire import (
    DeployActionRequest,
    DeployWireError,
    ReleaseAnnouncement,
    ReplayCache,
    sign_deploy_action,
    sign_release_announcement,
    verify_deploy_action,
    verify_release_announcement,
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
                "controller_nodes": ["air"],
                "uv_cache_dir": "/Users/mini/.cache/uv",
                "pnpm_store_path": "/Users/mini/.local/share/pnpm/store",
            }
        )
    )
    assert parsed.keep_releases == 2
    assert parsed.min_free_mb == 2048
    assert parsed.controller_nodes == ("air",)

    with pytest.raises(ValueError, match="backup_host_db"):
        _ = LocalDeployConfig.model_validate_json(
            json.dumps(
                {
                    "python_bin": "/opt/homebrew/bin/python3.12",
                    "uv_bin": "/opt/homebrew/bin/uv",
                    "host_label": "io.meiva.host.mini",
                    "backup_host_db": True,
                }
            )
        )

    with pytest.raises(ValueError, match="absolute"):
        _ = LocalDeployConfig(
            python_bin=Path("relative/python"),
            uv_bin=Path("/opt/homebrew/bin/uv"),
            host_label="io.meiva.host.mini",
        )

    with pytest.raises(ValueError, match="node_bin and pnpm_bin"):
        _ = LocalDeployConfig(
            python_bin=Path("/opt/homebrew/bin/python3.12"),
            uv_bin=Path("/opt/homebrew/bin/uv"),
            host_label="io.meiva.host.mini",
            web_label="io.meiva.web.mini",
        )

    with pytest.raises(ValueError, match="repeat node IDs"):
        _ = LocalDeployConfig(
            python_bin=Path("/opt/homebrew/bin/python3.12"),
            uv_bin=Path("/opt/homebrew/bin/uv"),
            host_label="io.meiva.host.mini",
            controller_nodes=("air", "air"),
        )


def test_release_announcement_verification_skew_and_replay(tmp_path: Path) -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)
    membership = signed_membership(
        nodes=(
            NodeKey("air", public_key(KEYS["air"])),
            NodeKey("mini", public_key(KEYS["mini"])),
        )
    )
    trust = verify_document(membership)

    ann = ReleaseAnnouncement(
        cluster=CLUSTER,
        release_id=f"rel-{_COMMIT[:10]}",
        commit_sha=_COMMIT,
        bundle_sha256=_DIGEST,
        bundle_bytes=1024,
        source_node="air",
        issued_at_ms=now_ms,
        expires_at_ms=now_ms + 60_000,
        nonce="nonce-00000001",
    )

    cache_path = tmp_path / "nonces.json"
    cache = ReplayCache(persist_path=cache_path)

    # Controller node key allowed
    signed_node = sign_release_announcement(
        ann, KEYS["air"].sign, signer_kind="node", signer_node="air"
    )
    verified = verify_release_announcement(
        signed_node,
        trust=trust,
        controller_nodes=("air",),
        clock=lambda: now,
        replay_cache=cache,
    )
    assert verified == ann

    # Replaying the same (nonce, release_id) fails even with a fresh ReplayCache loaded from disk
    reloaded = ReplayCache(persist_path=cache_path)
    with pytest.raises(DeployWireError, match="replayed"):
        _ = verify_release_announcement(
            signed_node,
            trust=trust,
            controller_nodes=("air",),
            clock=lambda: now,
            replay_cache=reloaded,
        )

    # Operator key is accepted even when controller_nodes is empty
    ann2 = ann.model_copy(update={"nonce": "nonce-00000002"})
    signed_op = sign_release_announcement(ann2, KEYS["operator"].sign, signer_kind="operator")
    _ = verify_release_announcement(
        signed_op,
        trust=trust,
        controller_nodes=(),
        clock=lambda: now,
        replay_cache=reloaded,
    )

    # Enrolled node NOT in controller_nodes is rejected
    ann3 = ann.model_copy(update={"nonce": "nonce-00000003"})
    signed_non_ctrl = sign_release_announcement(
        ann3, KEYS["air"].sign, signer_kind="node", signer_node="air"
    )
    with pytest.raises(DeployWireError, match="controller_nodes"):
        _ = verify_release_announcement(
            signed_non_ctrl,
            trust=trust,
            controller_nodes=("mini",),
            clock=lambda: now,
            replay_cache=reloaded,
        )

    # Clock skew > 300s is rejected
    with pytest.raises(DeployWireError, match="clock skew"):
        _ = verify_release_announcement(
            signed_op,
            trust=trust,
            controller_nodes=(),
            clock=lambda: now + timedelta(seconds=301),
            replay_cache=ReplayCache(),
        )

    # Expired announcement is rejected
    ann_exp = ann.model_copy(
        update={
            "nonce": "nonce-00000004",
            "issued_at_ms": now_ms - 10_000,
            "expires_at_ms": now_ms - 1_000,
        }
    )
    signed_exp = sign_release_announcement(ann_exp, KEYS["operator"].sign, signer_kind="operator")
    with pytest.raises(DeployWireError, match="expired"):
        _ = verify_release_announcement(
            signed_exp,
            trust=trust,
            controller_nodes=(),
            clock=lambda: now,
            replay_cache=ReplayCache(),
        )


def test_deploy_action_verification() -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)
    membership = signed_membership(
        nodes=(
            NodeKey("air", public_key(KEYS["air"])),
            NodeKey("mini", public_key(KEYS["mini"])),
        )
    )
    trust = verify_document(membership)
    req = DeployActionRequest(
        cluster=CLUSTER,
        target_node="mini",
        action="activate",
        release_id=f"rel-{_COMMIT[:10]}",
        source_node="air",
        issued_at_ms=now_ms,
        nonce="act-nonce-0001",
    )
    signed = sign_deploy_action(req, KEYS["air"].sign, signer_kind="node", signer_node="air")
    cache = ReplayCache()
    verified = verify_deploy_action(
        signed,
        expected_action="activate",
        local_node="mini",
        trust=trust,
        allowed_nodes=("air",),
        clock=lambda: now,
        replay_cache=cache,
    )
    assert verified == req

    with pytest.raises(DeployWireError, match="another cluster or node"):
        _ = verify_deploy_action(
            signed,
            expected_action="activate",
            local_node="air",
            trust=trust,
            allowed_nodes=("air",),
            clock=lambda: now,
            replay_cache=ReplayCache(),
        )


def _delta_ann(
    *, bundle_bytes: int = 10, delta_bytes: int = 0, delta: bool = False, base: str | None = None
) -> ReleaseAnnouncement:
    return ReleaseAnnouncement(
        cluster=CLUSTER,
        release_id="rel-d",
        commit_sha=_COMMIT,
        bundle_sha256=_DIGEST,
        bundle_bytes=bundle_bytes,
        delta_bundle_sha256=_DIGEST if delta else None,
        delta_bundle_bytes=delta_bytes,
        base_release_id=base,
        source_node="air",
        issued_at_ms=1,
        expires_at_ms=2,
        nonce="nonce-00000002",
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


def test_running_host_endpoint_reads_both_host_json_shapes(tmp_path: Path) -> None:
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


def test_deploy_action_wire_has_no_commit_window_or_restore_actions() -> None:
    base: dict[str, object] = {
        "cluster": CLUSTER,
        "target_node": "mini",
        "action": "activate",
        "release_id": "rel-1",
        "source_node": "air",
        "issued_at_ms": 1,
        "nonce": "nonce-1234",
    }
    assert DeployActionRequest.model_validate(base).action == "activate"
    for action in ("commit", "rollback", "rollback_committed", "prune"):
        with pytest.raises(ValueError, match="action"):
            _ = DeployActionRequest.model_validate({**base, "action": action})
    with pytest.raises(ValueError, match="commit_timeout_s"):
        _ = DeployActionRequest.model_validate({**base, "commit_timeout_s": 60.0})
