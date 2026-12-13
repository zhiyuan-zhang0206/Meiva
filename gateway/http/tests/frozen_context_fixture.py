from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from base.cluster.authority.peer_contract.trust import body_digest, canonical_json
from gateway.http.frozen_chat import FrozenChatStore
from gateway.http.frozen_context import ContextKind
from gateway.http.tests.frozen_chat_peer_fixture import save_fixture


def write_context_shard(
    root: Path,
    chat: FrozenChatStore,
    operator: Ed25519PrivateKey,
    *,
    owner: str,
    expires_at: datetime,
    documents: dict[tuple[str, ContextKind], dict[str, object]],
) -> str:
    root.mkdir(mode=0o700)
    resources: list[dict[str, object]] = []
    for (alias, kind), document in documents.items():
        identity = chat.agent_for_alias(alias)
        data = canonical_json(document)
        resources.append(
            {
                "agent": str(identity.agent),
                "alias": alias,
                "owner": identity.owner,
                "kind": kind,
                "sha256": body_digest(data),
            }
        )
        if owner == identity.owner:
            scoped = root / str(identity.agent)
            scoped.mkdir(mode=0o700, exist_ok=True)
            save_fixture(scoped / f"{kind}.json", data)
    payload = canonical_json(
        {
            "domain": "meiva.frozen-chat-context.v1",
            "cluster": chat.manifest.cluster,
            "archive_sha256": chat.manifest.archive_sha256,
            "chat_manifest_sha256": chat.manifest_sha256,
            "authorized_at": "2020-01-01T00:00:00Z",
            "expires_at": expires_at.isoformat(),
            "resources": resources,
        }
    )
    save_fixture(
        root / "manifest.json",
        canonical_json({"payload": payload.decode(), "signature": operator.sign(payload).hex()}),
    )
    return body_digest(payload)


def _subject(name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])


def _builder(subject: x509.Name, issuer: x509.Name) -> x509.CertificateBuilder:
    now = datetime.now(UTC)
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
    )


def context_test_ca() -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey]:
    authority = _subject("Synthetic Context CA")
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        _builder(authority, authority)
        .public_key(key.public_key())
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    return cert, key


def context_test_leaf(
    home: Path,
    basename: str,
    authority: tuple[x509.Certificate, ec.EllipticCurvePrivateKey],
) -> tuple[Path, Path]:
    ca, ca_key = authority
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        _builder(_subject(basename), ca.subject)
        .public_key(key.public_key())
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(IPv4Address("127.0.0.1"))]), False
        )
        .add_extension(
            x509.ExtendedKeyUsage(
                [ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH]
            ),
            False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    cert_path, key_path = home / f"{basename}.pem", home / f"{basename}.key"
    save_fixture(cert_path, cert.public_bytes(serialization.Encoding.PEM))
    save_fixture(
        key_path,
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    return cert_path, key_path
