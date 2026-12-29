"""A webhook goes to the address that was checked, under the name the caller gave.

The names end in `.test`, which no DNS server answers for: a request that arrives was sent to the
address the injected resolver returned.
"""

from __future__ import annotations

import asyncio
import json
import ssl
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pydantic import TypeAdapter

from base.api_contracts.host.capabilities.agent.self_capability import INBOX_MESSAGE_EVENT_TYPE
from mmhr.browser_http.external_mcp import (
    CallbackEndpointError,
    EventHub,
    SubscriptionTarget,
    validate_webhook_url,
)

from ._fakes import OBJ, fixture_agent_uuid

_NAME = "hooks.example.test"
_SECRET = "whsec_" + "QUFB" * 10
_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


def _certificate(state: Path, name: str) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(datetime(2020, 1, 1, tzinfo=UTC))
        .not_valid_after(datetime(2120, 1, 1, tzinfo=UTC))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = state / "cert.pem", state / "key.pem"
    _ = cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    _ = key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_file, key_file


@asynccontextmanager
async def _receiver(
    state: Path, certified: str
) -> AsyncGenerator[tuple[int, ssl.SSLContext, list[tuple[str, str]]]]:
    """A TLS receiver on 127.0.0.1 only; it records the TLS name and `Host` of every request."""
    cert_file, key_file = _certificate(state, certified)
    seen: list[tuple[str, str]] = []
    names: list[str] = []

    def named(_socket: object, name: str | None, _context: object) -> None:
        names.append(name or "")

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").splitlines()
        fields = {k.lower(): v for k, v in (line.split(": ", 1) for line in head[1:] if line)}
        seen.append((names[-1], fields["host"]))
        body = OBJ.validate_json(await reader.readexactly(int(fields["content-length"])))
        reply = json.dumps({"challenge": body.get("challenge")}).encode()
        writer.write(
            b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s"
            % (len(reply), reply)
        )
        await writer.drain()
        writer.close()

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_file, key_file)
    context.set_servername_callback(named)
    async with await asyncio.start_server(answer, "127.0.0.1", 0, ssl=context) as server:
        _, port = TypeAdapter(tuple[str, int]).validate_python(server.sockets[0].getsockname())
        yield port, ssl.create_default_context(cafile=str(cert_file)), seen


def _hub(client: httpx.AsyncClient, *addresses: str) -> EventHub:
    return EventHub(
        clock=lambda: _NOW,
        http_client=client,
        allow_loopback_webhooks=True,
        resolve_host=lambda _name: addresses,
        retry_base_s=0,
        mint_secret=lambda: "fixture-minted",
    )


async def _verify(hub: EventHub, url: str) -> None:
    await hub.verify_webhook_endpoint(
        principal="fixture-client", url=url, secret=_SECRET, subscription_id="sub"
    )


# The receiver does not listen on `::1`, so the second case needs the next address.
@pytest.mark.parametrize("addresses", (("127.0.0.1",), ("::1", "127.0.0.1")))
async def test_verification_and_delivery_use_the_checked_address(
    addresses: tuple[str, ...], tmp_path: Path
) -> None:
    async with (
        _receiver(tmp_path, _NAME) as (port, trusted, seen),
        httpx.AsyncClient(verify=trusted, trust_env=False) as client,
    ):
        hub, url = _hub(client, *addresses), f"https://{_NAME}:{port}/hook"
        await _verify(hub, url)
        agent = fixture_agent_uuid(1)
        target = SubscriptionTarget("sub", agent, (), "webhook", url, _SECRET)
        payload = {
            "inbox_id": 1,
            "agent_uuid": agent,
            "agent_alias": 1,
            "from_principal": "user",
            "from_alias": None,
            "content": "hello",
            "created_at": "2026-12-15T12:00:00Z",
            "delivery": "steer",
        }
        _ = await hub.publish(INBOX_MESSAGE_EVENT_TYPE, agent, payload, (target,))
    assert seen == [(_NAME, f"{_NAME}:{port}")] * 2


async def test_the_receiver_must_hold_a_certificate_for_the_name(tmp_path: Path) -> None:
    async with (
        _receiver(tmp_path, "other.example.test") as (port, trusted, seen),
        httpx.AsyncClient(verify=trusted, trust_env=False) as client,
    ):
        with pytest.raises(CallbackEndpointError, match="ConnectError"):
            await _verify(_hub(client, "127.0.0.1"), f"https://{_NAME}:{port}/hook")
    assert seen == []


@pytest.mark.parametrize("address", ["fec0::1", "::ffff:10.0.0.1", "2002:a00:1::1"])
def test_a_private_ipv6_form_is_not_a_public_address(address: str) -> None:
    with pytest.raises(ValueError, match="forbidden"):
        _ = validate_webhook_url(f"https://{_NAME}/hook", resolve_host=lambda _name: (address,))
