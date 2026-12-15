import argparse
import hashlib
import os
import random
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import JSONResponse

from base.clock import SYSTEM_TIMERS, utc_now
from base.host.net.auth import bearer_header, new_session_id
from services.agent_runner.browser_http.app import (
    CallOwner,
    CancelSubmission,
    InboxSubmission,
    QuestionSubmission,
    create_browser_app,
    read_gateway_token,
)
from services.agent_runner.browser_http.live_labels import LiveChatLabels

__all__ = [
    "CallOwner",
    "CancelSubmission",
    "InboxSubmission",
    "NodeArguments",
    "QuestionSubmission",
    "build_parser",
    "create_app",
    "main",
]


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
        raise ValueError("Agent Host endpoint must be a loopback HTTP origin with an explicit port")
    return f"http://{parsed.netloc}/owner-local/"


def create_app(
    owner_url: str,
    *,
    gateway_token: str,
    owner_token: str,
    live_chat_labels: LiveChatLabels | None = None,
    browser_origins: tuple[str, ...] = (),
    session_db_path: Path | None = None,
) -> FastAPI:
    if gateway_token == owner_token or not (gateway_token and owner_token):
        raise ValueError("The Node gateway and agent host must use distinct, nonempty tokens")

    digest = hashlib.sha256(gateway_token.encode("ascii")).hexdigest()
    owner = httpx.AsyncClient(
        base_url=_owner_origin(owner_url), headers=bearer_header(owner_token), trust_env=False
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        async with owner:
            yield

    async def call_owner(path: str, payload: dict[str, object]) -> Response:
        try:
            if path == "operator-live-agents":
                reply = await owner.post(path, json=payload, timeout=httpx.Timeout(5.0, read=10.0))
            else:
                reply = await owner.post(path, json=payload)
        except httpx.RequestError as exc:
            raise HTTPException(503, "Local agent host is unavailable") from exc
        if reply.status_code == 403 and reply.content == b'{"error":"operator peer proof refused"}':
            return JSONResponse({"code": "request_verification_failed"}, status_code=403)
        content_types = reply.headers.get_list("content-type")
        if (
            len(content_types) != 1
            or content_types[0].partition(";")[0] != "application/json"
            or reply.status_code in {401, 403}
            or reply.is_redirect
            or reply.is_server_error
        ):
            raise HTTPException(503, "Local agent host is unavailable")
        return Response(
            reply.content,
            status_code=reply.status_code,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    return create_browser_app(
        call_owner,
        gateway_token_digest=digest,
        monotonic=SYSTEM_TIMERS.monotonic,
        wall_clock=lambda: utc_now().timestamp(),
        mint_session=lambda: new_session_id(random.SystemRandom()),
        live_chat_labels=live_chat_labels,
        browser_origins=browser_origins,
        session_db_path=session_db_path,
        lifespan=lifespan,
    )


class NodeArguments(argparse.Namespace):
    home: Path
    owner_url: str
    token_file: Path
    owner_token_file: Path
    host: str
    port: int
    tls_cert_file: Path | None
    tls_key_file: Path | None
    live_chat_labels_file: Path | None
    browser_origin: list[str]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Serve a loopback Agent Host through Node gateway routes"
    )
    _ = parser.add_argument("--home", type=Path, required=True)
    _ = parser.add_argument("--host-url", "--owner-url", dest="owner_url", required=True)
    _ = parser.add_argument("--token-file", type=Path, required=True)
    _ = parser.add_argument(
        "--host-token-file",
        "--owner-token-file",
        dest="owner_token_file",
        type=Path,
        required=True,
    )
    _ = parser.add_argument("--host", default="127.0.0.1")
    _ = parser.add_argument("--port", type=int, default=8080)
    _ = parser.add_argument("--tls-cert-file", type=Path)
    _ = parser.add_argument("--tls-key-file", type=Path)
    _ = parser.add_argument("--live-chat-labels-file", type=Path)
    _ = parser.add_argument("--browser-origin", action="append", default=[])
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args(namespace=NodeArguments())

    try:
        tls = args.tls_cert_file is not None and args.tls_key_file is not None
        if (args.tls_cert_file is None) != (args.tls_key_file is None):
            raise ValueError("Both TLS files are required when configuring TLS")  # noqa: TRY301
        if not ip_address(args.host).is_loopback and not tls:
            raise ValueError("A non-loopback gateway bind requires TLS")  # noqa: TRY301
        home = args.home.resolve(strict=True)
        labels = (
            None
            if args.live_chat_labels_file is None
            else LiveChatLabels.load(home, args.live_chat_labels_file, euid=os.geteuid())
        )
        app = create_app(
            args.owner_url,
            gateway_token=read_gateway_token(home, args.token_file),
            owner_token=read_gateway_token(home, args.owner_token_file),
            live_chat_labels=labels,
            browser_origins=tuple(args.browser_origin),
            session_db_path=home / "state" / "node-browser-sessions.sqlite3",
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
