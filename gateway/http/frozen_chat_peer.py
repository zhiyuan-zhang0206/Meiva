# meiva:link gateway/docs/entry-points.md

import argparse
import asyncio
import os
import re
import ssl
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from secrets import token_hex
from typing import Annotated, Final, Literal, Self

import httpx
import uvicorn
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import UUID7, AwareDatetime, BaseModel, ConfigDict, Field

from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.ed25519 import verify_ed25519
from base.cluster.authority.peer_contract.trust import (
    ED25519_SIGNATURE_BYTES,
    ClusterTrust,
    body_digest,
    canonical_json,
    verify_membership,
)
from base.cluster.authority.peer_contract.wire import decode_membership_document
from base.host.net.peer_exchange import post_peer_bytes
from gateway.http.frozen_chat import (
    MAX_FROZEN_CHAT_PAGE_BYTES,
    FrozenChatArguments,
    FrozenChatEvidenceError,
    FrozenChatPageKey,
    FrozenChatStore,
    frozen_chat_arguments,
    load_frozen_chat,
    read_frozen_chat_file,
)
from gateway.http.frozen_context import (
    MAX_CONTEXT_BLOB_BYTES,
    ContextKind,
    FrozenContextArguments,
    FrozenContextKey,
    FrozenContextStore,
    frozen_context_arguments,
    load_frozen_context,
)

FROZEN_CHAT_PEER_PATH: Final = "/peer/frozen-chat/page"
FROZEN_CONTEXT_PEER_PATH: Final = "/peer/frozen-chat/context"
FROZEN_STATUS_PEER_PATH: Final = "/peer/frozen-chat/status"
_CONTEXT_REQUEST_TTL: Final = timedelta(seconds=15)
_MAX_REQUEST_BYTES = 4096
_MAX_PROFILE_BYTES = 1 << 20
_TIMEOUT_SECONDS = 6


type _Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type _Signature = Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    def wire(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))


class _Signed(_Wire):
    payload: str
    signature: _Signature


class _NodeScope(_Wire):
    cluster: str
    membership_version: Annotated[int, Field(ge=1, le=MAX_SEQ)]
    membership_sha256: _Digest
    archive_sha256: _Digest
    manifest_sha256: _Digest
    sender: str
    audience: str
    nonce: _Digest


class _PeerScope(_NodeScope):
    agent: UUID7
    alias: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$")]


class _Request(_PeerScope):
    domain: Literal["meiva.frozen-chat-peer-request.v1"] = "meiva.frozen-chat-peer-request.v1"
    page: Annotated[int, Field(ge=0, le=MAX_SEQ)]


class _ContextRequest(_PeerScope):
    domain: Literal["meiva.frozen-chat-context-request.v1"] = "meiva.frozen-chat-context-request.v1"
    context_manifest_sha256: _Digest
    resource_sha256: _Digest
    principal: str
    expires_at: AwareDatetime
    kind: ContextKind


class _StatusRequest(_NodeScope):
    domain: Literal["meiva.frozen-chat-status-request.v1"] = "meiva.frozen-chat-status-request.v1"
    context_manifest_sha256: _Digest
    principal: str
    expires_at: AwareDatetime


class _Profile(_Wire):
    node: str
    genesis_digest: _Digest
    membership_sha256: _Digest
    membership: Annotated[tuple[_Signed, ...], Field(min_length=1)]
    node_key_file: Path
    node_key_home: Path | None = None
    endpoints: dict[str, str]
    peer_tls_ca_file: Path | None = None
    context_endpoints: dict[str, str] | None = None
    context_peer_client_cert_file: Path | None = None
    context_peer_client_key_file: Path | None = None


def _origin(value: str) -> httpx.URL:
    url = httpx.URL(value)
    if not url.host or url.userinfo or url.path != "/" or url.query or url.fragment:
        raise ValueError("Frozen Chat peer endpoint must be an origin")
    address = ip_address(url.host)
    if url.scheme != "https" and (url.scheme != "http" or not address.is_loopback):
        raise ValueError("Frozen Chat peer transport requires HTTPS or a loopback tunnel")
    return url


def _validate_source(origin: httpx.URL, source: str) -> None:
    expected = ip_address(origin.host)
    actual = ip_address(source)
    if (expected.is_loopback and not actual.is_loopback) or (
        not expected.is_loopback and actual != expected
    ):
        raise ValueError("Frozen Chat peer source differs from the configured origin")


def _private_path(home: Path, file: Path) -> Path:
    path = home / file
    resolved = path.resolve(strict=True)
    if resolved != path or not resolved.is_relative_to(home):
        raise ValueError("Frozen Chat peer configuration files must be private local home paths")
    return path


def _signer(profile: _Profile, trust: ClusterTrust, home: Path, euid: int) -> Ed25519PrivateKey:
    key_home = profile.node_key_home or home
    if not key_home.is_absolute() or key_home.resolve(strict=True) != key_home:
        raise ValueError("Frozen Chat node-key home must be canonical and absolute")
    info = key_home.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != euid or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("Frozen Chat node-key home must be an owner-only directory")
    key = read_frozen_chat_file(None, _private_path(key_home, profile.node_key_file), euid, 128)
    encoded = key.decode("ascii").strip()
    if re.fullmatch(r"[0-9a-f]{64}", encoded) is None:
        raise ValueError("Frozen Chat node key file must contain 32 lowercase hexadecimal bytes")
    signer = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(encoded))
    if signer.public_key().public_bytes_raw() != trust.require_active(profile.node):
        raise ValueError("Frozen Chat node key differs from its enrolled public key")
    return signer


def _endpoints(
    store: FrozenChatStore, profile: _Profile, trust: ClusterTrust
) -> dict[str, httpx.URL]:
    if profile.node not in store.owners or frozenset(profile.endpoints) != store.owners - {
        profile.node
    }:
        raise ValueError("Frozen Chat relay origins must cover the other signed owners")
    for node in store.owners:
        _ = trust.require_active(node)
    return {node: _origin(raw) for node, raw in profile.endpoints.items()}


def _tls(profile: _Profile, home: Path, euid: int) -> ssl.SSLContext | bool:
    ca = profile.peer_tls_ca_file
    return True if ca is None else _load_peer_ca(home, ca, euid)


def _load_peer_ca(home: Path, ca: Path, euid: int) -> ssl.SSLContext:
    certificates = read_frozen_chat_file(None, _private_path(home, ca), euid, _MAX_PROFILE_BYTES)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=certificates.decode("ascii"))
    return context


def _protected_tls_path(home: Path, file: Path, euid: int) -> Path:
    path = _private_path(home, file)
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != euid
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) != 0o600
    ):
        raise ValueError("Frozen context TLS files must be regular owner-only files")
    return path


def _context_transport(
    profile: _Profile, home: Path, store: FrozenChatStore
) -> tuple[dict[str, httpx.URL], ssl.SSLContext | None]:
    configured = profile.context_endpoints
    certificate = profile.context_peer_client_cert_file
    key = profile.context_peer_client_key_file
    if configured is None and certificate is None and key is None:
        return {}, None
    if configured is None or certificate is None or key is None:
        raise ValueError("Frozen context relay requires owner origins and client TLS credentials")
    if frozenset(configured) != store.owners - {profile.node}:
        raise ValueError("Frozen context relay origins must cover the other signed owners")
    endpoints = {node: _origin(raw) for node, raw in configured.items()}
    if any(origin.scheme != "https" for origin in endpoints.values()):
        raise ValueError("Frozen context relay requires HTTPS mTLS origins")
    ca = profile.peer_tls_ca_file
    if ca is None:
        raise ValueError("Frozen context relay needs an explicit peer CA")
    tls = _load_peer_ca(home, ca, store.euid)
    tls.load_cert_chain(
        _protected_tls_path(home, certificate, store.euid),
        _protected_tls_path(home, key, store.euid),
    )
    return endpoints, tls


def _read_trust(store: FrozenChatStore, profile: _Profile) -> ClusterTrust:
    trust = None
    for index, signed in enumerate(profile.membership):
        document = decode_membership_document(
            signed.payload.encode("utf-8"), bytes.fromhex(signed.signature)
        )
        trust = verify_membership(
            cluster_id=store.manifest.cluster,
            operator_key=store.operator_key,
            document=document,
            held=None if trust is None else trust.revision,
            verify=verify_ed25519,
        )
        if index == 0 and trust.revision.digest != profile.genesis_digest:
            raise ValueError("Frozen Chat peer membership differs from the pinned genesis")
    if trust is None or trust.revision.digest != profile.membership_sha256:
        raise ValueError("Frozen Chat peer membership differs from the approved revision")
    return trust


def _reply_message(request: _Request, raw: bytes) -> bytes:
    return canonical_json(
        {
            "domain": "meiva.frozen-chat-peer-reply.v1",
            "request": body_digest(request.wire()),
            "page_sha256": body_digest(raw),
            "sender": request.audience,
            "audience": request.sender,
        }
    )


def _context_reply_message(request: _ContextRequest, raw: bytes) -> bytes:
    return canonical_json(
        {
            "domain": "meiva.frozen-chat-context-reply.v1",
            "request": body_digest(request.wire()),
            "resource_sha256": body_digest(raw),
            "sender": request.audience,
            "audience": request.sender,
        }
    )


def _status_reply_message(request: _StatusRequest) -> bytes:
    return canonical_json(
        {
            "domain": "meiva.frozen-chat-status-reply.v1",
            "request": body_digest(request.wire()),
            "sender": request.audience,
            "audience": request.sender,
        }
    )


@dataclass(frozen=True, slots=True)
class FrozenChatPeer:
    node: str
    store: FrozenChatStore
    trust: ClusterTrust
    endpoints: dict[str, httpx.URL]
    sign: Callable[[bytes], bytes]
    nonce: Callable[[], str]
    tls: ssl.SSLContext | bool
    context: FrozenContextStore | None = None
    context_endpoints: dict[str, httpx.URL] = field(default_factory=dict)
    context_tls: ssl.SSLContext | None = None

    @classmethod
    def load(
        cls,
        store: FrozenChatStore,
        home: Path,
        file: Path,
        *,
        nonce: Callable[[], str],
        context: FrozenContextStore | None = None,
    ) -> Self:
        try:
            profile = _Profile.model_validate_json(
                read_frozen_chat_file(
                    None, _private_path(home, file), store.euid, _MAX_PROFILE_BYTES
                )
            )
            trust = _read_trust(store, profile)
            endpoints = _endpoints(store, profile, trust)
            signer = _signer(profile, trust, home, store.euid)
            tls = _tls(profile, home, store.euid)
            context_endpoints, context_tls = (
                _context_transport(profile, home, store) if context is not None else ({}, None)
            )
        except (OSError, ValueError) as exc:
            raise FrozenChatEvidenceError("Frozen Chat relay profile is unavailable") from exc
        return cls(
            profile.node,
            store,
            trust,
            endpoints,
            signer.sign,
            nonce,
            tls,
            context,
            context_endpoints,
            context_tls,
        )

    def _scope(self) -> tuple[str, int, str, str, str]:
        return (
            self.trust.cluster_id,
            self.trust.revision.version,
            self.trust.revision.digest,
            self.store.manifest.archive_sha256,
            self.store.manifest_sha256,
        )

    async def fetch(self, page: FrozenChatPageKey) -> bytes:
        try:
            cluster, version, membership, archive, manifest = self._scope()
            request = _Request(
                cluster=cluster,
                membership_version=version,
                membership_sha256=membership,
                archive_sha256=archive,
                manifest_sha256=manifest,
                sender=self.node,
                audience=page.owner,
                agent=page.agent,
                alias=page.alias,
                page=page.index,
                nonce=self.nonce(),
            )
            encoded = request.wire()
            sealed = _Signed(payload=encoded.decode("ascii"), signature=self.sign(encoded).hex())
            endpoint = self.endpoints[page.owner].copy_with(path=FROZEN_CHAT_PEER_PATH)
            async with (
                asyncio.timeout(_TIMEOUT_SECONDS),
                httpx.AsyncClient(
                    trust_env=False, verify=self.tls, timeout=_TIMEOUT_SECONDS
                ) as client,
            ):
                packed = await post_peer_bytes(
                    client,
                    endpoint,
                    sealed.wire(),
                    limit=MAX_FROZEN_CHAT_PAGE_BYTES + ED25519_SIGNATURE_BYTES,
                )
        except (KeyError, OSError, ValueError) as exc:
            raise FrozenChatEvidenceError("Frozen Chat history owner is unavailable") from exc
        signature, raw = packed[:ED25519_SIGNATURE_BYTES], packed[ED25519_SIGNATURE_BYTES:]
        if not verify_ed25519(
            self.trust.require_active(page.owner), _reply_message(request, raw), signature
        ):
            raise FrozenChatEvidenceError(
                "Frozen Chat peer reply signature differs from the request"
            )
        return raw

    async def fetch_context(self, key: FrozenContextKey) -> bytes:
        context, tls = self.context, self.context_tls
        if context is None or tls is None:
            raise FrozenChatEvidenceError("Frozen Chat context relay is unavailable")
        request = self._context_request(context, key)
        encoded = request.wire()
        envelope = _Signed(payload=encoded.decode("ascii"), signature=self.sign(encoded).hex())
        try:
            endpoint = self.context_endpoints[key.owner].copy_with(path=FROZEN_CONTEXT_PEER_PATH)
            async with (
                asyncio.timeout(_TIMEOUT_SECONDS),
                httpx.AsyncClient(trust_env=False, verify=tls, timeout=_TIMEOUT_SECONDS) as client,
            ):
                packet = await post_peer_bytes(
                    client,
                    endpoint,
                    envelope.wire(),
                    limit=MAX_CONTEXT_BLOB_BYTES + ED25519_SIGNATURE_BYTES,
                )
        except (KeyError, OSError, ValueError) as exc:
            raise FrozenChatEvidenceError("Frozen Chat context owner is unavailable") from exc
        signature, raw = packet[:ED25519_SIGNATURE_BYTES], packet[ED25519_SIGNATURE_BYTES:]
        if not verify_ed25519(
            self.trust.require_active(key.owner), _context_reply_message(request, raw), signature
        ):
            raise FrozenChatEvidenceError(
                "Frozen Chat context reply differs from its signed request"
            )
        _ = context.decode(key, raw)
        return raw

    def _context_request(
        self, context: FrozenContextStore, key: FrozenContextKey
    ) -> _ContextRequest:
        cluster, version, membership, archive, manifest = self._scope()
        if key != context.key(key.alias, key.kind) or key.owner == self.node:
            raise FrozenChatEvidenceError(
                "Frozen Chat context target is outside its announced scope"
            )
        return _ContextRequest(
            cluster=cluster,
            membership_version=version,
            membership_sha256=membership,
            archive_sha256=archive,
            manifest_sha256=manifest,
            sender=self.node,
            audience=key.owner,
            agent=key.agent,
            alias=key.alias,
            nonce=self.nonce(),
            context_manifest_sha256=context.index_sha256,
            resource_sha256=key.sha256,
            principal=f"operator:{cluster}",
            expires_at=context.clock() + _CONTEXT_REQUEST_TTL,
            kind=key.kind,
        )

    def receive_context(self, payload: bytes, source: str) -> bytes:
        context = self.context
        if context is None:
            raise FrozenChatEvidenceError("Frozen Chat context relay is unavailable")
        request = self._verify_request(
            payload, source, decode=_ContextRequest, endpoints=self.context_endpoints
        )
        now = context.clock()
        if (
            request.context_manifest_sha256 != context.index_sha256
            or request.principal != f"operator:{self.trust.cluster_id}"
            or not now < request.expires_at <= now + 2 * _CONTEXT_REQUEST_TTL
        ):
            raise ValueError("Frozen Chat context request is outside its authorization")
        key = context.key(request.alias, request.kind)
        if (key.agent, key.owner, key.sha256) != (
            request.agent,
            self.node,
            request.resource_sha256,
        ):
            raise KeyError("Frozen Chat context resource is outside the local owner scope")
        raw = context.read(key, owner=self.node)
        return self.sign(_context_reply_message(request, raw)) + raw

    def can_probe_status(self, node: str) -> bool:
        return (
            self.context is not None
            and self.context_tls is not None
            and node in self.context_endpoints
        )

    async def probe_status(self, node: str) -> None:
        tls = self.context_tls
        if tls is None:
            raise FrozenChatEvidenceError("Frozen Chat status requires its approved mTLS transport")
        request = self._status_request(node)
        endpoint = self.context_endpoints[node].copy_with(path=FROZEN_STATUS_PEER_PATH)
        encoded = request.wire()
        wire = _Signed(payload=encoded.decode("ascii"), signature=self.sign(encoded).hex()).wire()
        try:
            async with httpx.AsyncClient(
                trust_env=False, verify=tls, timeout=_TIMEOUT_SECONDS
            ) as client:
                signature = await post_peer_bytes(
                    client, endpoint, wire, limit=ED25519_SIGNATURE_BYTES
                )
        except (OSError, ValueError) as exc:
            raise FrozenChatEvidenceError("Frozen Chat status peer is unavailable") from exc
        if not verify_ed25519(
            self.trust.require_active(node), _status_reply_message(request), signature
        ):
            raise FrozenChatEvidenceError(
                "Frozen Chat status reply differs from its signed request"
            )

    def _status_request(self, node: str) -> _StatusRequest:
        context = self.context
        if context is None or not self.can_probe_status(node):
            raise FrozenChatEvidenceError("Frozen Chat status peer is unconfigured")
        context.require_current()
        cluster, version, membership, archive, manifest = self._scope()
        return _StatusRequest(
            cluster=cluster,
            membership_version=version,
            membership_sha256=membership,
            archive_sha256=archive,
            manifest_sha256=manifest,
            sender=self.node,
            audience=node,
            nonce=self.nonce(),
            context_manifest_sha256=context.index_sha256,
            principal=f"operator:{cluster}",
            expires_at=context.clock() + _CONTEXT_REQUEST_TTL,
        )

    def receive_status(self, payload: bytes, source: str) -> bytes:
        context = self.context
        if context is None:
            raise FrozenChatEvidenceError("Frozen Chat status peer is unconfigured")
        context.require_current()
        request = self._verify_request(
            payload, source, decode=_StatusRequest, endpoints=self.context_endpoints
        )
        now = context.clock()
        if (
            request.context_manifest_sha256 != context.index_sha256
            or request.principal != f"operator:{self.trust.cluster_id}"
            or not now < request.expires_at <= now + 2 * _CONTEXT_REQUEST_TTL
        ):
            raise ValueError("Frozen Chat status request is outside its authorization")
        return self.sign(_status_reply_message(request))

    def _verify_request[RequestModel: _NodeScope](
        self,
        payload: bytes,
        source: str,
        *,
        decode: type[RequestModel],
        endpoints: dict[str, httpx.URL],
    ) -> RequestModel:
        signed = _Signed.model_validate_json(payload)
        raw = signed.payload.encode("utf-8")
        request = decode.model_validate_json(raw)
        if (
            request.audience != self.node
            or request.sender not in endpoints
            or raw != request.wire()
            or (
                request.cluster,
                request.membership_version,
                request.membership_sha256,
                request.archive_sha256,
                request.manifest_sha256,
            )
            != self._scope()
            or not verify_ed25519(
                self.trust.require_active(request.sender), raw, bytes.fromhex(signed.signature)
            )
        ):
            raise ValueError("Frozen Chat peer request is outside its authorized scope")
        _validate_source(endpoints[request.sender], source)
        return request

    def receive(self, payload: bytes, source: str) -> bytes:
        request = self._verify_request(payload, source, decode=_Request, endpoints=self.endpoints)
        page = self.store.page_key(request.alias, request.page)
        if page.agent != request.agent or page.owner != self.node:
            raise KeyError("Frozen Chat page is outside the local owner scope")
        raw = self.store.read_page(page)
        return self.sign(_reply_message(request, raw)) + raw


async def _request_bytes(request: Request) -> bytes:
    raw = bytearray()
    async for fragment in request.stream():
        if len(raw) + len(fragment) > _MAX_REQUEST_BYTES:
            raise HTTPException(413, "Frozen Chat peer request is too large")
        raw.extend(fragment)
    return bytes(raw)


def create_frozen_chat_peer_app(peer: FrozenChatPeer, *, context_mtls: bool = False) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    if not context_mtls:

        @app.post(FROZEN_CHAT_PEER_PATH)
        async def page(request: Request) -> Response:
            return await _respond(
                request, peer.receive, unavailable="Frozen Chat peer page is unavailable"
            )

    if context_mtls and peer.context is not None:

        @app.post(FROZEN_CONTEXT_PEER_PATH)
        async def resource(request: Request) -> Response:
            return await _respond(
                request, peer.receive_context, unavailable="Frozen Chat peer context is unavailable"
            )

        @app.post(FROZEN_STATUS_PEER_PATH)
        async def status(request: Request) -> Response:
            return await _respond(
                request, peer.receive_status, unavailable="Frozen Chat peer status is unavailable"
            )

    return app


async def _respond(
    request: Request, receive: Callable[[bytes, str], bytes], *, unavailable: str
) -> Response:
    client = request.client
    if client is None:
        raise HTTPException(403, "Frozen Chat peer authentication failed")
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            payload = await _request_bytes(request)
            result = await asyncio.to_thread(receive, payload, client.host)
    except KeyError as exc:
        raise HTTPException(404, unavailable) from exc
    except (FrozenChatEvidenceError, TimeoutError) as exc:
        raise HTTPException(503, unavailable) from exc
    except ValueError as exc:
        raise HTTPException(403, "Frozen Chat peer authentication failed") from exc
    return Response(
        result, media_type="application/octet-stream", headers={"Cache-Control": "no-store"}
    )


class _Arguments(FrozenChatArguments, FrozenContextArguments):
    home: Path
    frozen_chat_relay_profile: Path
    host: str
    port: int
    tls_cert_file: Path | None
    tls_key_file: Path | None
    frozen_chat_context_client_ca_file: Path | None


def _context_server_ca(
    args: _Arguments, context: FrozenContextStore | None, home: Path, euid: int
) -> Path | None:
    ca = args.frozen_chat_context_client_ca_file
    if context is None and ca is None:
        return None
    if context is None or ca is None or args.tls_cert_file is None or args.tls_key_file is None:
        raise ValueError("Frozen context peer requires its approved index and mTLS listener")
    return _protected_tls_path(home, ca, euid)


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve signed frozen Chat evidence requests")
    frozen_chat_arguments(parser)
    frozen_context_arguments(parser)
    _ = parser.add_argument("--frozen-chat-context-client-ca-file", type=Path)
    _ = parser.add_argument("--frozen-chat-relay-profile", type=Path, required=True)
    _ = parser.add_argument("--home", type=Path, required=True)
    _ = parser.add_argument("--host", required=True)
    _ = parser.add_argument("--port", type=int, required=True)
    _ = parser.add_argument("--tls-cert-file", type=Path)
    _ = parser.add_argument("--tls-key-file", type=Path)
    args = parser.parse_args(namespace=_Arguments())
    try:
        tls = args.tls_cert_file is not None and args.tls_key_file is not None
        if (args.tls_cert_file is None) != (args.tls_key_file is None):
            raise ValueError("Both TLS files are required when configuring TLS")  # noqa: TRY301
        if not ip_address(args.host).is_loopback and not tls:
            raise ValueError("Non-loopback frozen Chat peers require TLS")  # noqa: TRY301
        store = load_frozen_chat(args, euid=os.geteuid())
        if store is None:
            raise ValueError("Frozen Chat peer requires approved frozen Chat evidence")  # noqa: TRY301
        home = args.home.resolve(strict=True)
        context = load_frozen_context(args, store, clock=lambda: datetime.now(UTC))
        context_ca = _context_server_ca(args, context, home, store.euid)
        peer = FrozenChatPeer.load(
            store,
            home,
            args.frozen_chat_relay_profile,
            nonce=lambda: token_hex(32),
            context=context,
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    uvicorn.run(
        create_frozen_chat_peer_app(peer, context_mtls=context_ca is not None),
        host=args.host,
        port=args.port,
        ssl_certfile=args.tls_cert_file,
        ssl_keyfile=args.tls_key_file,
        ssl_ca_certs=context_ca,
        ssl_cert_reqs=ssl.CERT_REQUIRED if context_ca is not None else ssl.CERT_NONE,
        proxy_headers=False,
        server_header=False,
        access_log=False,
    )


if __name__ == "__main__":
    main()
