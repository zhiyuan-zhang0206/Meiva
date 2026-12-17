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
from base.host.host_bootstrap import default_local_token_file
from services.agent_runner.host_deploy.config import LocalDeployConfig
from services.agent_runner.host_deploy.node_deploy import read_configured_token_file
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
    assert parsed.backup_host_db is True
    assert parsed.min_free_mb == 2048
    assert parsed.controller_nodes == ("air",)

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
