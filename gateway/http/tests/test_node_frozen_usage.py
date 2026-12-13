from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from base.cluster.authority.peer_contract.trust import body_digest, canonical_json
from gateway.http.frozen_chat import FrozenChatStore
from gateway.http.node import create_app
from gateway.http.node_usage import FrozenUsageStore
from gateway.schemas.stats import StatsWindowHours

_SNAPSHOT = "2026-12-13T08:25:14.058208Z"
_EXPIRES = "2027-03-13T10:00:00Z"
_OWNER = "test-owner"
_GATEWAY_BEARER = "test-gateway"
_AUTH = {"Authorization": f"Bearer {_GATEWAY_BEARER}"}
_URL = "/api/node/status/usage"
_ARCHIVE = "a" * 64


def _window(hours: StatsWindowHours) -> dict[str, object]:
    return {
        "scope": "frozen_usage",
        "as_of": _SNAPSHOT,
        "window_hours": int(hours),
        "applied_window_hours": int(hours),
        "tokens": {"input": 20, "output": 3, "cache_read": 0, "cache_hit_pct": None},
        "cost_usd": 0.25,
        "subscription_cost_usd": 0.0,
        "usage_unpriced_calls": 1,
        "usage_incomplete_reports": 0,
        "openai_cost_usd": None,
        "anthropic_cost_usd": None,
        "google_cost_usd": None,
        "attention": None,
        "plugin_stats": None,
    }


def _payload() -> dict[str, object]:
    return {
        "domain": "meiva.frozen-status-usage.v1",
        "cluster": "reviewed-node",
        "archive_sha256": _ARCHIVE,
        "snapshot_at": _SNAPSHOT,
        "expires_at": _EXPIRES,
        "legacy_cluster_label": ".meiva",
        "windows": [_window(hours) for hours in StatsWindowHours],
    }


def _pack(directory: Path, payload: dict[str, object], signer: Ed25519PrivateKey) -> str:
    directory.mkdir(mode=0o700)
    raw = canonical_json(payload)
    manifest = directory / "manifest.json"
    _ = manifest.write_bytes(
        canonical_json({"payload": raw.decode(), "signature": signer.sign(raw).hex()})
    )
    manifest.chmod(0o600)
    return body_digest(raw)


def _chat(
    parent: Path, signer: Ed25519PrivateKey, *, cluster: str = "reviewed-node"
) -> FrozenChatStore:
    pin = _pack(
        parent,
        {
            "domain": "meiva.frozen-chat-read-model.v1",
            "cluster": cluster,
            "archive_sha256": _ARCHIVE,
            "snapshot_at": _SNAPSHOT,
            "agents": [
                {
                    "agent": "018f4a49-52fd-7afd-8291-c1e0ec45a121",
                    "alias": "1",
                    "owner": "macmini",
                    "harness": "codex",
                    "label": None,
                    "parent_alias": None,
                    "original_machine": None,
                    "pages": [{"sha256": "b" * 64, "count": 1}],
                }
            ],
        },
        signer,
    )
    return FrozenChatStore.load(
        parent.resolve(),
        operator_key=signer.public_key().public_bytes_raw(),
        cluster=cluster,
        archive_sha256=_ARCHIVE,
        manifest_sha256=pin,
        euid=parent.stat().st_uid,
    )


def _load(
    parent: Path,
    chat: FrozenChatStore,
    pin: str,
    clock: Callable[[], datetime] = lambda: datetime.fromisoformat(_SNAPSHOT),
) -> FrozenUsageStore:
    return FrozenUsageStore.load(parent.resolve(), chat, manifest_sha256=pin, clock=clock)


def test_frozen_usage_reads_every_window_at_original_cut_under_existing_operator(
    tmp_path: Path,
) -> None:
    signer = Ed25519PrivateKey.generate()
    chat = _chat(tmp_path / "chat", signer)
    usage = tmp_path / "usage"
    pin = _pack(usage, _payload(), signer)
    now = [datetime.fromisoformat(_SNAPSHOT)]
    store = _load(usage, chat, pin, clock=lambda: now[0])
    app = create_app(
        "http://127.0.0.1:12345",
        gateway_token=_GATEWAY_BEARER,
        owner_token=_OWNER,
        frozen_chat=chat,
        frozen_usage=store,
    )
    with TestClient(app) as client:
        for headers in ({}, {"Authorization": f"Bearer {_OWNER}"}):
            denied = client.get(_URL, headers=headers)
            assert denied.status_code == 401
            assert "cost_usd" not in denied.text
        assert client.post(_URL, headers=_AUTH, json={}).status_code == 405
        assert client.get(_URL, headers=_AUTH).json()["window_hours"] == 24
        for hours in StatsWindowHours:
            response = client.get(
                _URL, headers=_AUTH, params={"hours": int(hours), "manifest_sha256": pin}
            )
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            assert response.json() == {**_window(hours), "manifest_sha256": pin}
        _assert_invalid_queries(client, pin)
        now[0] = datetime.fromisoformat(_EXPIRES)
        expired = client.get(_URL, headers=_AUTH)
        assert expired.status_code == 503
        assert "tokens" not in expired.text
        assert expired.headers["cache-control"] == "no-store"


def _assert_invalid_queries(client: TestClient, pin: str) -> None:
    for query in ("?hours=5", "?hours=0&hours=24", "?cluster=other"):
        assert client.get(_URL + query, headers=_AUTH).status_code == 422
    for query in ("?manifest_sha256=old", f"?manifest_sha256={pin}&manifest_sha256={pin}"):
        response = client.get(_URL + query, headers=_AUTH)
        assert response.status_code == 409
        assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("cluster", "wrong-cluster"),
        ("archive_sha256", "b" * 64),
        ("legacy_cluster_label", "another-old-cluster"),
        ("snapshot_at", "2026-12-13T08:25:15Z"),
        ("expires_at", "2027-03-13T10:00:00.001Z"),
        ("windows", [_window(StatsWindowHours.H24)] * 7),
        ("windows", [_window(StatsWindowHours.H24)]),
    ],
)
def test_rejects_incompatible_operator_signed_snapshot(
    tmp_path: Path, field: str, replacement: object
) -> None:
    signer = Ed25519PrivateKey.generate()
    chat = _chat(tmp_path / "chat", signer)
    usage = tmp_path / "usage"
    pin = _pack(usage, {**_payload(), field: replacement}, signer)
    with pytest.raises(ValueError):
        _ = _load(usage, chat, pin)


def test_rejects_wrong_pin_operator_or_file_permissions(tmp_path: Path) -> None:
    signer = Ed25519PrivateKey.generate()
    chat = _chat(tmp_path / "chat", signer)
    usage = tmp_path / "usage"
    pin = _pack(usage, _payload(), signer)
    other = _chat(tmp_path / "other-chat", Ed25519PrivateKey.generate())
    for wrong_chat, wrong_pin in ((chat, "c" * 64), (other, pin)):
        with pytest.raises(ValueError, match="signed approved snapshot"):
            _ = _load(usage, wrong_chat, wrong_pin)
    (usage / "manifest.json").chmod(0o644)
    with pytest.raises(ValueError):
        _ = _load(usage, chat, pin)


def test_operator_signed_usage_from_another_chat_cannot_attach_to_this_gateway(
    tmp_path: Path,
) -> None:
    signer = Ed25519PrivateKey.generate()
    chat = _chat(tmp_path / "chat", signer)
    other = _chat(tmp_path / "other", signer, cluster="other-reviewed-node")
    usage = tmp_path / "usage"
    pin = _pack(usage, {**_payload(), "cluster": "other-reviewed-node"}, signer)
    store = _load(usage, other, pin)
    with pytest.raises(ValueError, match="original trusted Chat store"):
        _ = create_app(
            "http://127.0.0.1:12345",
            gateway_token=_GATEWAY_BEARER,
            owner_token=_OWNER,
            frozen_chat=chat,
            frozen_usage=store,
        )


def test_disabled_usage_endpoint_does_not_expose_an_unsigned_snapshot() -> None:
    app = create_app("http://127.0.0.1:12345", gateway_token=_GATEWAY_BEARER, owner_token=_OWNER)
    with TestClient(app) as client:
        assert client.get(_URL, headers=_AUTH).status_code == 404
