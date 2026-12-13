from dataclasses import dataclass, replace
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from base.cluster.authority.peer_contract.trust import (
    MembershipDocument,
    NodeKey,
    body_digest,
    canonical_json,
)

CLUSTER = "synthetic-frozen-chat"
ARCHIVE = "c" * 64
TIMESTAMP = "2026-12-13T08:25:14Z"
OWNERS = ("macbook-air", "macmini", "company-air", "company-mini")


@dataclass(frozen=True, slots=True)
class FrozenPeerFixture:
    home: Path
    shard: Path
    profile: Path
    manifest_sha256: str
    operator_key: str
    alias: str
    agent: str
    signer: Ed25519PrivateKey
    membership_sha256: str

    def flags(self) -> tuple[str, ...]:
        return (
            "--home",
            str(self.home),
            "--frozen-chat-directory",
            str(self.shard),
            "--frozen-chat-operator-key",
            self.operator_key,
            "--frozen-chat-cluster",
            CLUSTER,
            "--frozen-chat-archive-sha256",
            ARCHIVE,
            "--frozen-chat-manifest-sha256",
            self.manifest_sha256,
            "--frozen-chat-relay-profile",
            str(self.profile),
        )


def save_fixture(path: Path, raw: bytes) -> None:
    _ = path.write_bytes(raw)
    path.chmod(0o600)


def _agent(owner: str, sequence: int) -> tuple[dict[str, object], bytes]:
    agent = f"018f4a49-52fd-7afd-8291-c1e0ec45a{sequence:03d}"
    alias = str(9007199254740992 + sequence)
    page = canonical_json(
        {
            "domain": "meiva.frozen-chat-page.v1",
            "archive_sha256": ARCHIVE,
            "agent": agent,
            "entries": [
                {
                    "kind": "reply",
                    "legacy_id": alias,
                    "created_at": TIMESTAMP,
                    "content": f"Synthetic page for {owner}",
                    "reply_unavailable": False,
                    "attachment_unavailable": False,
                    "seen": True,
                }
            ],
        }
    )
    return {
        "agent": agent,
        "alias": alias,
        "owner": owner,
        "harness": "claude_code",
        "label": owner,
        "parent_alias": None,
        "original_machine": owner,
        "pages": [{"sha256": body_digest(page), "count": 1}],
    }, page


def build_frozen_chat_peers(
    root: Path,
    endpoints: dict[str, str],
    *,
    ca: bytes | None = None,
    operator: Ed25519PrivateKey | None = None,
) -> dict[str, FrozenPeerFixture]:
    if operator is None:
        operator = Ed25519PrivateKey.generate()
    members = {owner: Ed25519PrivateKey.generate() for owner in OWNERS}
    unsigned = MembershipDocument(
        CLUSTER,
        1,
        None,
        tuple(NodeKey(name, key.public_key().public_bytes_raw()) for name, key in members.items()),
        frozenset(),
        frozenset(),
        b"",
    )
    membership = replace(unsigned, signature=operator.sign(unsigned.signing_bytes()))
    membership_sha256 = body_digest(membership.signing_bytes())
    rows = {owner: _agent(owner, index) for index, owner in enumerate(OWNERS, start=1)}
    payload = canonical_json(
        {
            "domain": "meiva.frozen-chat-read-model.v1",
            "cluster": CLUSTER,
            "archive_sha256": ARCHIVE,
            "snapshot_at": TIMESTAMP,
            "agents": [row[0] for row in rows.values()],
        }
    )
    envelope = canonical_json(
        {"payload": payload.decode("ascii"), "signature": operator.sign(payload).hex()}
    )
    fixture: dict[str, FrozenPeerFixture] = {}
    for owner, identity in members.items():
        home = root / owner
        home.mkdir(mode=0o700)
        key_home = home / "identity"
        key_home.mkdir(mode=0o700)
        save_fixture(key_home / "node.hex", identity.private_bytes_raw().hex().encode("ascii"))
        shard = home / "frozen-chat"
        shard.mkdir(mode=0o700)
        row, page = rows[owner]
        agent, alias = str(row["agent"]), str(row["alias"])
        owned = shard / agent
        owned.mkdir(mode=0o700)
        save_fixture(shard / "manifest.json", envelope)
        save_fixture(owned / "page-00000.json", page)
        profile = home / "frozen-chat-peer.json"
        scope: dict[str, object] = {
            "node": owner,
            "genesis_digest": membership_sha256,
            "membership_sha256": membership_sha256,
            "membership": [
                {
                    "payload": membership.signing_bytes().decode("ascii"),
                    "signature": membership.signature.hex(),
                }
            ],
            "node_key_file": "node.hex",
            "node_key_home": str(key_home),
            "endpoints": {name: url for name, url in endpoints.items() if name != owner},
        }
        if ca is not None:
            save_fixture(home / "ca.pem", ca)
            scope["peer_tls_ca_file"] = "ca.pem"
        save_fixture(profile, canonical_json(scope))
        fixture[owner] = FrozenPeerFixture(
            home,
            shard,
            profile,
            body_digest(payload),
            operator.public_key().public_bytes_raw().hex(),
            alias,
            agent,
            identity,
            membership_sha256,
        )
    return fixture
