import argparse
import hashlib
import os
import re
import stat
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

import httpx
import uvicorn
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Response
from pydantic import UUID7, BaseModel, ConfigDict, Field

from base.api_contracts.runtime_event import MAX_SEQ, ConfirmedSeq
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAlias
from base.host.net.auth import bearer_header, verify_bearer_digest
from gateway.http.frozen_chat import FrozenChatStore, frozen_chat_router


class InboxSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    operation_key: Annotated[str, Field(min_length=1)]
    content: Annotated[str, Field(min_length=1)]


class CancelSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    generation: Annotated[int, Field(ge=0, le=MAX_SEQ)]


def _read_token(home: Path, file: Path) -> str:
    path = home / file
    if not path.resolve(strict=True).is_relative_to(home):
        raise ValueError("Node gateway token files must be under the configured home")
    mode = path.lstat().st_mode
    if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
        raise ValueError("Node gateway token files must be regular files with mode 0600")
    with path.open(encoding="ascii") as stream:
        token = stream.read(257).strip()
        if stream.read(1) or re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token) is None:
            raise ValueError("Node gateway tokens must contain 32 to 256 URL-safe characters")
    return token


def _owner_origin(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.port is None
        or parsed.port < 1
        or parsed.netloc != f"127.0.0.1:{parsed.port}"
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Owner endpoint must be a loopback HTTP origin with an explicit port")
    return f"http://{parsed.netloc}/owner-local/"


def create_app(
    owner_url: str,
    *,
    gateway_token: str,
    owner_token: str,
    frozen_chat: FrozenChatStore | None = None,
) -> FastAPI:
    if gateway_token == owner_token or not (gateway_token and owner_token):
        raise ValueError("The Node gateway and owner must use distinct, nonempty tokens")

    digest = hashlib.sha256(gateway_token.encode("ascii")).hexdigest()
    owner = httpx.AsyncClient(
        base_url=_owner_origin(owner_url), headers=bearer_header(owner_token), trust_env=False
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        async with owner:
            yield

    def authenticate(authorization: Annotated[str | None, Header()] = None) -> None:
        if not verify_bearer_digest(authorization, (digest,)):
            raise HTTPException(
                401, "Node gateway authentication required", headers={"WWW-Authenticate": "Bearer"}
            )

    async def call_owner(path: str, payload: dict[str, object]) -> Response:
        try:
            reply = await owner.post(path, json=payload)
        except httpx.RequestError as exc:
            raise HTTPException(503, "Local agent owner is unavailable") from exc
        content_types = reply.headers.get_list("content-type")
        if (
            len(content_types) != 1
            or content_types[0].partition(";")[0] != "application/json"
            or reply.status_code in {401, 403}
            or reply.is_redirect
            or reply.is_server_error
        ):
            raise HTTPException(503, "Local agent owner is unavailable")
        return Response(
            reply.content,
            status_code=reply.status_code,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    router = APIRouter(prefix="/api/node/agents", dependencies=[Depends(authenticate)])

    @router.get("")
    async def roster() -> Response:
        return await call_owner("roster", {})

    @router.get("/aliases/{alias}")
    async def resolve_alias(alias: LegacyAgentAlias) -> Response:
        return await call_owner("resolve-alias", {"alias": alias})

    @router.get("/{agent}/timeline")
    async def timeline(
        agent: UUID7,
        after_id: int | None = None,
        limit: int | None = None,
    ) -> Response:
        payload: dict[str, object] = {"agent": str(agent)}
        if after_id is not None:
            payload["after_id"] = after_id
        if limit is not None:
            payload["limit"] = limit
        return await call_owner("timeline", payload)

    @router.get("/{agent}/history")
    async def history(
        agent: UUID7,
        after_id: str | None = None,
        limit: int | None = None,
    ) -> Response:
        payload: dict[str, object] = {"agent": str(agent)}
        if after_id is not None:
            payload["after_id"] = after_id
        if limit is not None:
            payload["limit"] = limit
        return await call_owner("history", payload)

    @router.post("/{agent}/turns/{inbox_id}/cancel")
    async def cancel(
        agent: UUID7, inbox_id: ConfirmedSeq, submission: CancelSubmission
    ) -> Response:
        return await call_owner(
            "cancel",
            {"agent": str(agent), "inbox_id": inbox_id, "generation": submission.generation},
        )

    @router.post("/{agent}/inbox")
    async def inbox(agent: UUID7, submission: InboxSubmission) -> Response:
        return await call_owner(
            "inbox",
            {
                "agent": str(agent),
                "operation_key": submission.operation_key,
                "content": submission.content,
            },
        )

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(router)
    if frozen_chat is not None:
        app.include_router(frozen_chat_router(frozen_chat, authenticate))
    return app


class _Arguments(argparse.Namespace):
    home: Path
    owner_url: str
    token_file: Path
    owner_token_file: Path
    host: str
    port: int
    tls_cert_file: Path | None
    tls_key_file: Path | None
    frozen_chat_directory: Path | None
    frozen_chat_operator_key: str | None
    frozen_chat_cluster: str | None
    frozen_chat_archive_sha256: str | None
    frozen_chat_manifest_sha256: str | None


def _load_frozen_chat(args: _Arguments, *, euid: int) -> FrozenChatStore | None:
    directory, public_key, cluster, archive, manifest = (
        args.frozen_chat_directory,
        args.frozen_chat_operator_key,
        args.frozen_chat_cluster,
        args.frozen_chat_archive_sha256,
        args.frozen_chat_manifest_sha256,
    )
    if (directory, public_key, cluster, archive, manifest) == (None, None, None, None, None):
        return None
    if (
        directory is None
        or not directory.is_absolute()
        or not cluster
        or public_key is None
        or archive is None
        or manifest is None
        or re.fullmatch(r"[0-9a-f]{64}", public_key) is None
        or re.fullmatch(r"[0-9a-f]{64}", archive) is None
        or re.fullmatch(r"[0-9a-f]{64}", manifest) is None
    ):
        raise ValueError(
            "Frozen Chat requires a private absolute directory, public key, cluster and both digests"
        )
    return FrozenChatStore.load(
        directory,
        operator_key=bytes.fromhex(public_key),
        cluster=cluster,
        archive_sha256=archive,
        manifest_sha256=manifest,
        euid=euid,
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Serve a loopback owner through Node gateway routes"
    )
    _ = parser.add_argument("--home", type=Path, required=True)
    _ = parser.add_argument("--owner-url", required=True)
    _ = parser.add_argument("--token-file", type=Path, required=True)
    _ = parser.add_argument("--owner-token-file", type=Path, required=True)
    _ = parser.add_argument("--host", default="127.0.0.1")
    _ = parser.add_argument("--port", type=int, default=8080)
    _ = parser.add_argument("--tls-cert-file", type=Path)
    _ = parser.add_argument("--tls-key-file", type=Path)
    _ = parser.add_argument("--frozen-chat-directory", type=Path)
    _ = parser.add_argument("--frozen-chat-operator-key")
    _ = parser.add_argument("--frozen-chat-cluster")
    _ = parser.add_argument("--frozen-chat-archive-sha256")
    _ = parser.add_argument("--frozen-chat-manifest-sha256")
    args = parser.parse_args(namespace=_Arguments())

    try:
        tls = args.tls_cert_file is not None and args.tls_key_file is not None
        if (args.tls_cert_file is None) != (args.tls_key_file is None):
            raise ValueError("Both TLS files are required when configuring TLS")  # noqa: TRY301
        if not ip_address(args.host).is_loopback and not tls:
            raise ValueError("A non-loopback gateway bind requires TLS")  # noqa: TRY301
        home = args.home.resolve(strict=True)
        app = create_app(
            args.owner_url,
            gateway_token=_read_token(home, args.token_file),
            owner_token=_read_token(home, args.owner_token_file),
            frozen_chat=_load_frozen_chat(args, euid=os.geteuid()),
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        ssl_certfile=args.tls_cert_file,
        ssl_keyfile=args.tls_key_file,
        proxy_headers=False,
        server_header=False,
    )


if __name__ == "__main__":
    main()
