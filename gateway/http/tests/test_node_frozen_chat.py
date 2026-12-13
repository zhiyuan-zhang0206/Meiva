import os
from collections.abc import Generator
from pathlib import Path
from typing import TypedDict

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from pydantic import TypeAdapter

from base.cluster.authority.peer_contract.trust import body_digest, canonical_json
from gateway.http.frozen_chat import FrozenChatEvidenceError, FrozenChatStore
from gateway.http.node import create_app

_ARCHIVE = "a" * 64
_AGENT = "018f4a49-52fd-7afd-8291-c1e0ec45a121"
_OTHER = "018f4a49-52fd-7afd-8291-c1e0ec45a122"
_ALIAS = "9007199254740993"
_TIMESTAMP = "2026-12-13T08:25:14.058208Z"
_GATEWAY = "node-token"
_OWNER = "owner-token"
_AUTH = {"Authorization": f"Bearer {_GATEWAY}"}
_URL = "/api/node/chat/agents"


class _Roster(TypedDict):
    agents: list[dict[str, object]]
    snapshot_at: str


_ROSTER = TypeAdapter(_Roster)


def _save(path: Path, content: bytes) -> bytes:
    _ = path.write_bytes(content)
    path.chmod(0o600)
    return content


def _entry(kind: str, *, content: str | None, attachment: bool = False) -> dict[str, object]:
    return {
        "kind": kind,
        "legacy_id": _ALIAS,
        "created_at": _TIMESTAMP,
        "content": content,
        "reply_unavailable": content is None,
        "attachment_unavailable": attachment,
        "seen": None if kind == "input" else True,
    }


def _page(agent: str, entries: list[dict[str, object]]) -> bytes:
    return canonical_json(
        {
            "domain": "meiva.frozen-chat-page.v1",
            "archive_sha256": _ARCHIVE,
            "agent": agent,
            "entries": entries,
        }
    )


def _fixture(root: Path, *, second_page_agent: str = _AGENT) -> tuple[bytes, str]:
    root.mkdir(mode=0o700)
    actor = root / _AGENT
    actor.mkdir(mode=0o700)
    first = _save(
        actor / "page-00000.json",
        _page(
            _AGENT,
            [
                _entry("input", content="Request with a missing attachment", attachment=True),
                _entry("reply", content="Visible original reply"),
            ],
        ),
    )
    second = _save(
        actor / "page-00001.json", _page(second_page_agent, [_entry("reply", content=None)])
    )
    other = root / _OTHER
    other.mkdir(mode=0o700)
    other_page = _save(other / "page-00000.json", _page(_OTHER, [_entry("reply", content=None)]))
    payload = canonical_json(
        {
            "domain": "meiva.frozen-chat-read-model.v1",
            "cluster": "test-cutover",
            "archive_sha256": _ARCHIVE,
            "snapshot_at": _TIMESTAMP,
            "agents": [
                {
                    "agent": _AGENT,
                    "alias": _ALIAS,
                    "owner": "macmini",
                    "label": "Archived Agent",
                    "harness": "claude_code",
                    "original_machine": "macmini",
                    "parent_alias": None,
                    "pages": [
                        {"sha256": body_digest(first), "count": 2},
                        {"sha256": body_digest(second), "count": 1},
                    ],
                },
                {
                    "agent": _OTHER,
                    "alias": "123",
                    "owner": "company-air",
                    "label": None,
                    "harness": "codex",
                    "original_machine": "company-air",
                    "parent_alias": _ALIAS,
                    "pages": [{"sha256": body_digest(other_page), "count": 1}],
                },
            ],
        }
    )
    signer = Ed25519PrivateKey.generate()
    _ = _save(
        root / "manifest.json",
        canonical_json(
            {"payload": payload.decode("ascii"), "signature": signer.sign(payload).hex()}
        ),
    )
    return signer.public_key().public_bytes_raw(), body_digest(payload)


def _store(
    root: Path, evidence: tuple[bytes, str], archive: str = _ARCHIVE, *, legacy_v2: bool = False
) -> FrozenChatStore:
    key, manifest_digest = evidence
    return FrozenChatStore.load(
        root,
        operator_key=key,
        cluster="test-cutover",
        archive_sha256=archive,
        manifest_sha256=manifest_digest,
        euid=os.geteuid(),
        legacy_v2_manifest_sha256=manifest_digest if legacy_v2 else None,
    )


@pytest.fixture
def frozen_client(tmp_path: Path) -> Generator[TestClient]:
    root = tmp_path / "signed"
    store = _store(root, _fixture(root), legacy_v2=True)
    app = create_app(
        "http://127.0.0.1:1",
        gateway_token=_GATEWAY,
        owner_token=_OWNER,
        frozen_chat=store,
    )
    with TestClient(app) as client:
        yield client


def test_frozen_roster_uses_no_live_owner(frozen_client: TestClient) -> None:
    assert frozen_client.get(_URL).status_code == 401
    roster = frozen_client.get(_URL, headers=_AUTH)
    assert roster.status_code == 200
    assert roster.headers["cache-control"] == "no-store"
    assert roster.json()["snapshot_at"] == _TIMESTAMP
    assert "manifest_sha256" not in roster.json()
    rows = _ROSTER.validate_json(roster.content)["agents"]
    assert [row["alias"] for row in rows] == [_ALIAS, "123"]
    assert "pages" not in rows[0]


def test_frozen_timeline_has_original_ids_and_paginates_forward(frozen_client: TestClient) -> None:
    route = f"{_URL}/{_ALIAS}/timeline"
    first = frozen_client.get(route, headers=_AUTH)
    assert first.status_code == 200
    assert first.headers["cache-control"] == "no-store"
    assert first.json()["next_after_id"] == "2"
    assert first.json()["entries"][0] == _entry(
        "input", content="Request with a missing attachment", attachment=True
    ) | {"id": "1"}
    assert first.json()["entries"][1] == _entry("reply", content="Visible original reply") | {
        "id": "2"
    }
    assert (
        frozen_client.get(route, params={"after_id": "1"}, headers=_AUTH).json()["entries"]
        == first.json()["entries"][1:]
    )
    assert frozen_client.get(route, params={"after_id": "2"}, headers=_AUTH).json() == {
        "entries": [_entry("reply", content=None) | {"id": "3"}],
        "next_after_id": None,
    }
    assert frozen_client.get(route, params={"after_id": "3"}, headers=_AUTH).json() == {
        "entries": [],
        "next_after_id": None,
    }


def test_frozen_timeline_can_start_from_the_newest_page(frozen_client: TestClient) -> None:
    route = f"{_URL}/{_ALIAS}/timeline"
    assert frozen_client.get(route, params={"order": "desc"}, headers=_AUTH).json() == {
        "entries": [_entry("reply", content=None) | {"id": "3"}],
        "next_after_id": "3",
    }
    assert frozen_client.get(
        route, params={"order": "desc", "after_id": "3"}, headers=_AUTH
    ).json() == {
        "entries": [
            _entry("reply", content="Visible original reply") | {"id": "2"},
            _entry("input", content="Request with a missing attachment", attachment=True)
            | {"id": "1"},
        ],
        "next_after_id": None,
    }
    assert frozen_client.get(
        route, params={"order": "desc", "after_id": "1"}, headers=_AUTH
    ).json() == {
        "entries": [],
        "next_after_id": None,
    }


def test_frozen_identity_cannot_authorize_writes(frozen_client: TestClient) -> None:
    route = f"{_URL}/{_ALIAS}/timeline"
    assert frozen_client.get(f"{_URL}/456/timeline", headers=_AUTH).status_code == 404
    assert (
        frozen_client.get(
            route, params={"after_id": "9223372036854775808"}, headers=_AUTH
        ).status_code
        == 422
    )
    assert frozen_client.post(route, headers=_AUTH).status_code == 405
    assert (
        frozen_client.post(
            f"/api/node/agents/{_AGENT}/inbox",
            headers=_AUTH,
            json={"operation_key": "owner-test", "content": "Do not queue"},
        ).status_code
        == 503
    )


def test_frozen_chat_is_opt_in() -> None:
    app = create_app("http://127.0.0.1:1", gateway_token=_GATEWAY, owner_token=_OWNER)
    with TestClient(app) as client:
        assert client.get(_URL, headers=_AUTH).status_code == 404


def test_only_the_reviewed_key_cut_and_manifest_are_accepted(tmp_path: Path) -> None:
    root = tmp_path / "signed"
    key, digest = _fixture(root)
    with pytest.raises(FrozenChatEvidenceError, match="manifest is unavailable"):
        _ = _store(root, (Ed25519PrivateKey.generate().public_key().public_bytes_raw(), digest))
    with pytest.raises(FrozenChatEvidenceError, match="manifest is unavailable"):
        _ = _store(root, (key, digest), "f" * 64)
    with pytest.raises(FrozenChatEvidenceError, match="manifest is unavailable"):
        _ = _store(root, (key, "f" * 64))


def test_corrupt_and_cross_owner_pages_are_withheld(tmp_path: Path) -> None:
    root = tmp_path / "signed"
    store = _store(root, _fixture(root, second_page_agent=_OTHER))
    first = root / _AGENT / "page-00000.json"
    _ = _save(first, first.read_bytes() + b"\n")
    app = create_app(
        "http://127.0.0.1:1",
        gateway_token=_GATEWAY,
        owner_token=_OWNER,
        frozen_chat=store,
    )
    with TestClient(app) as client:
        route = f"{_URL}/{_ALIAS}/timeline"
        scope = {"manifest_sha256": store.manifest_sha256}
        assert client.get(route, params=scope, headers=_AUTH).status_code == 503
        assert client.get(route, params=scope | {"after_id": "2"}, headers=_AUTH).status_code == 503
        assert client.get(_URL, headers=_AUTH).status_code == 200


@pytest.fixture
def versioned_client(tmp_path: Path) -> Generator[tuple[TestClient, str]]:
    root = tmp_path / "versioned"
    store = _store(root, _fixture(root))
    app = create_app(
        "http://127.0.0.1:1",
        gateway_token=_GATEWAY,
        owner_token=_OWNER,
        frozen_chat=store,
    )
    with TestClient(app) as client:
        yield client, store.manifest_sha256


@pytest.mark.parametrize(("order", "cursor"), [("asc", "2"), ("desc", "3"), ("desc", "0")])
def test_versioned_pages_only_accept_the_roster_pin(
    versioned_client: tuple[TestClient, str], order: str, cursor: str
) -> None:
    client, manifest_sha256 = versioned_client
    route = f"{_URL}/{_ALIAS}/timeline"
    assert client.get(route).status_code == 401
    assert client.get(_URL, headers=_AUTH).json()["manifest_sha256"] == manifest_sha256
    params = {"order": order, "after_id": cursor}
    for rejected in (params, params | {"manifest_sha256": "f" * 64}):
        response = client.get(route, params=rejected, headers=_AUTH)
        assert response.status_code == 409
        assert "Reload" in response.json()["detail"]
        assert response.headers["cache-control"] == "no-store"
    assert (
        client.get(
            route, params=params | {"manifest_sha256": manifest_sha256}, headers=_AUTH
        ).status_code
        == 200
    )


def test_legacy_v2_compatibility_refuses_a_stale_explicit_pin(frozen_client: TestClient) -> None:
    route = f"{_URL}/{_ALIAS}/timeline"
    assert (
        frozen_client.get(route, headers=_AUTH, params={"manifest_sha256": "f" * 64}).status_code
        == 409
    )


def test_legacy_v2_compatibility_requires_its_reviewed_pin(tmp_path: Path) -> None:
    root = tmp_path / "signed"
    key, manifest_sha256 = _fixture(root)
    with pytest.raises(FrozenChatEvidenceError, match="Legacy v2 compatibility"):
        _ = FrozenChatStore.load(
            root,
            operator_key=key,
            cluster="test-cutover",
            archive_sha256=_ARCHIVE,
            manifest_sha256=manifest_sha256,
            euid=os.geteuid(),
            legacy_v2_manifest_sha256="f" * 64,
        )
