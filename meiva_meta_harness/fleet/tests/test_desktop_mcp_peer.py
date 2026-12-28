from __future__ import annotations

import asyncio
import base64
import json
import secrets
import stat
import tempfile
import threading
from collections.abc import AsyncGenerator, Callable, Coroutine
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from base.api_contracts.host.desktop_mcp import (
    DESKTOP_MCP_MAX_TRANSFER_BYTES,
    DESKTOP_MCP_PEER_BODY_LIMIT,
    DESKTOP_MCP_PEER_PATH,
    DESKTOP_MCP_STAGE_DIR_NAME,
    DesktopCallerLookupReply,
    DesktopCallerLookupRequest,
    DesktopFilePayload,
    DesktopForwardRequest,
    DesktopPeerReply,
    DesktopPeerRequest,
    decode_file_payload,
    encode_file_payload,
    validate_capture_target_path,
    validate_host_arg,
    validate_transfer_filename,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.native_process.loaded_commit import LoadedCommit
from meiva_meta_harness.agent_host.invocation.host_runtime.config import digest_local_token
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.config import PeerConfig
from meiva_meta_harness.fleet.desktop_mcp import DesktopMcpPeer, serve_desktop_peer
from meiva_meta_harness.fleet.listener import serve_peer_listener
from meiva_meta_harness.host.net.peer_exchange import post_peer_bytes

_BEARER = secrets.token_hex(16)
_AGENT = UUID("0198c1a0-0000-7000-8000-000000000099")
_IMAGE = LoadedCommit(source_root=Path(), sha="a" * 40)


def test_wire_validation_rejects_bad_host_names_and_filenames() -> None:
    assert validate_host_arg("host-b") == "host-b"
    for bad in ("", " ", "host b", "host\nb", "host\x00", 123, None, "a" * 129):
        with pytest.raises((TypeError, ValueError)):
            _ = validate_host_arg(bad)

    assert validate_transfer_filename("upload.txt") == "upload.txt"
    for bad_name in ("", ".", "..", "a/b", r"a\b", "bad\x00.txt"):
        with pytest.raises(ValueError):
            _ = validate_transfer_filename(bad_name)

    with pytest.raises(ValueError, match="transfer limit"):
        _ = encode_file_payload("big.bin", b"x" * (DESKTOP_MCP_MAX_TRANSFER_BYTES + 1))

    with pytest.raises(ValueError, match="nested 'host'"):
        _ = DesktopForwardRequest(
            target_host="host-b",
            service="chrome",
            tool="list_pages",
            args={"host": "host-a"},
        )

    with pytest.raises(ValueError, match="upload_file"):
        _ = DesktopForwardRequest(
            target_host="host-b",
            service="computer",
            tool="click",
            args={},
            upload_file=encode_file_payload("a.txt", b"hi"),
        )


def test_capture_target_path_validation() -> None:
    assert validate_capture_target_path("~/shots/page.png") == "~/shots/page.png"
    assert validate_capture_target_path("/var/data/shared-shot.png") == "/var/data/shared-shot.png"
    for bad_path in ("", "relative/a.png", "~/../escape.png", "/var/data/../etc/passwd", "a\x00b"):
        with pytest.raises(ValueError):
            _ = validate_capture_target_path(bad_path)


def test_desktop_peer_rejects_bad_base64_and_nested_host_on_peer_request() -> None:
    with pytest.raises(ValueError, match="base64"):
        _ = DesktopFilePayload(name="a.txt", content_b64="not!base64!")
    with pytest.raises(ValueError, match="nested 'host'"):
        _ = DesktopPeerRequest(
            source_host="host-a",
            target_host="host-b",
            service="computer",
            tool="click",
            args={"host": "host-c"},
        )


def test_peer_reply_validates_artifact_stamp_and_requires_artifact_file() -> None:
    payload = encode_file_payload("shot.png", b"png")
    valid_stamp = "20261226T043000123456"
    ok = DesktopPeerReply(
        ok=True,
        result={},
        artifact_file=payload,
        artifact_remote_path="/var/data/shot.png",
        artifact_stamp=valid_stamp,
    )
    assert ok.artifact_stamp == valid_stamp

    for bad_stamp in ("../../etc/x", f"{valid_stamp}\n", "20261226T043000", "bad"):
        with pytest.raises(ValueError, match="artifact_stamp"):
            _ = DesktopPeerReply(
                ok=True,
                result={},
                artifact_file=payload,
                artifact_stamp=bad_stamp,
            )

    with pytest.raises(ValueError, match="require artifact_file"):
        _ = DesktopPeerReply(ok=True, result={}, artifact_stamp=valid_stamp)
    with pytest.raises(ValueError, match="require artifact_file"):
        _ = DesktopPeerReply(ok=True, result={}, artifact_remote_path="/var/data/shot.png")


async def test_post_peer_bytes_sets_write_timeout() -> None:
    seen_timeout: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        timeout = request.extensions.get("timeout")
        assert is_object_dict(timeout)
        seen_timeout.update(timeout)
        return httpx.Response(200, content=b"{}")

    url = httpx.URL("http://127.0.0.1:18282/peer/desktop-mcp")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    data = await post_peer_bytes(client, url, b"{}", limit=1024, timeout_s=50.0)
    assert data == b"{}"
    assert seen_timeout["write"] == 50.0
    assert seen_timeout["read"] == 50.0
    assert seen_timeout["connect"] == 5.0


@asynccontextmanager
async def _fake_sidecar(
    sock_path: Path,
    handler: Callable[[dict[str, object]], dict[str, object]],
) -> AsyncGenerator[list[dict[str, object]]]:
    seen: list[dict[str, object]] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await reader.readline()
            if not line:
                return
            req = object_of(json.loads, line)
            assert is_object_dict(req)
            seen.append(req)
            resp = handler(req)
            writer.write((json.dumps(resp) + "\n").encode("utf-8"))
            await writer.drain()
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    server = await asyncio.start_unix_server(handle, path=str(sock_path), limit=64 * 1024 * 1024)
    try:
        yield seen
    finally:
        server.close()
        await server.wait_closed()
        sock_path.unlink(missing_ok=True)


async def _assert_peer_http_guards(port_b: int) -> None:
    async with httpx.AsyncClient() as client:
        unauth = await client.post(
            f"http://127.0.0.1:{port_b}{DESKTOP_MCP_PEER_PATH}",
            content=b"{}",
        )
        assert unauth.status_code == 401

        bad_sender = await client.post(
            f"http://127.0.0.1:{port_b}{DESKTOP_MCP_PEER_PATH}",
            headers={"Authorization": f"Bearer {_BEARER}"},
            content=DesktopPeerRequest(
                source_host="intruder",
                target_host="host-b",
                service="computer",
                tool="cursor_position",
                args={},
            ).model_dump_json(),
        )
        assert bad_sender.status_code == 403

        nested_loop = await client.post(
            f"http://127.0.0.1:{port_b}{DESKTOP_MCP_PEER_PATH}",
            headers={"Authorization": f"Bearer {_BEARER}"},
            content=json.dumps(
                {
                    "source_host": "host-a",
                    "target_host": "host-b",
                    "service": "computer",
                    "tool": "cursor_position",
                    "args": {"host": "host-a"},
                }
            ),
        )
        assert nested_loop.status_code == 400


async def _assert_forward_outcomes(peer_a: DesktopMcpPeer, seen_b: list[dict[str, object]]) -> None:
    unknown_reply = await peer_a.forward_local(
        DesktopForwardRequest(
            target_host="ghost",
            service="computer",
            tool="cursor_position",
            args={},
            agent_id=_AGENT,
        )
        .model_dump_json()
        .encode("utf-8")
    )
    assert unknown_reply.ok is False and unknown_reply.error is not None
    assert "unknown host ghost" in unknown_reply.error and "host-b" in unknown_reply.error

    offline_reply = await peer_a.forward_local(
        DesktopForwardRequest(
            target_host="host-offline",
            service="computer",
            tool="cursor_position",
            args={},
            agent_id=_AGENT,
        )
        .model_dump_json()
        .encode("utf-8")
    )
    assert offline_reply.ok is False and offline_reply.error is not None
    assert "host host-offline is unreachable" in offline_reply.error

    ok_reply = await peer_a.forward_local(
        DesktopForwardRequest(
            target_host="host-b",
            service="computer",
            tool="cursor_position",
            args={},
            agent_id=_AGENT,
        )
        .model_dump_json()
        .encode("utf-8"),
        caller_lookup=lambda _agent: ("Track C Worker", 42),
    )
    assert ok_reply.ok is True
    assert seen_b[0]["source_host"] == "host-a"
    assert seen_b[0]["agent_id"] == str(_AGENT)
    assert seen_b[0]["caller_alias"] == 42
    assert seen_b[0]["caller_label"] == "Track C Worker"


async def test_peer_admission_auth_unknown_and_unreachable_hosts(
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    port_b = unused_tcp_port_factory()
    port_dead = unused_tcp_port_factory()
    with tempfile.TemporaryDirectory(prefix="dmcp-", dir="/tmp") as tmp:
        root = Path(tmp)
        home_a, home_b = root / "a", root / "b"
        home_a.mkdir()
        home_b.mkdir()
        comp_b, sock_a = root / "b-comp.sock", root / "a-peer.sock"

        def answer_b(req: dict[str, object]) -> dict[str, object]:
            return {
                "id": req["id"],
                "ok": True,
                "result": {
                    "content": [{"type": "text", "text": f"from {req.get('source_host')}"}],
                    "isError": False,
                },
            }

        async with _fake_sidecar(comp_b, answer_b) as seen_b:
            peer_b = DesktopMcpPeer(
                local_host="host-b",
                known_hosts=frozenset({"host-a"}),
                peer_hosts=frozenset({"host-a"}),
                exchange=AgentMessagePeerExchange(
                    lambda _n: httpx.URL(f"http://127.0.0.1:{port_b}"), bearer_token=_BEARER
                ),
                home=home_b,
                computer_socket=comp_b,
            )
            endpoints_a = {
                "host-b": httpx.URL(f"http://127.0.0.1:{port_b}"),
                "host-offline": httpx.URL(f"http://127.0.0.1:{port_dead}"),
            }
            peer_a = DesktopMcpPeer(
                local_host="host-a",
                known_hosts=frozenset({"host-b", "host-offline"}),
                peer_hosts=frozenset(endpoints_a),
                exchange=AgentMessagePeerExchange(endpoints_a.__getitem__, bearer_token=_BEARER),
                home=home_a,
                timeout_s=2.0,
            )
            stop = asyncio.Event()
            ready_http, ready_sock = asyncio.Event(), asyncio.Event()
            http_task = asyncio.create_task(
                serve_peer_listener(
                    PeerConfig(port=port_b, endpoints={"host-a": f"http://127.0.0.1:{port_dead}"}),
                    home_b,
                    _IMAGE,
                    stop,
                    ready_http.set,
                    (peer_b.route(),),
                    cluster_token_digest=digest_local_token(_BEARER),
                )
            )
            sock_task = asyncio.create_task(
                serve_desktop_peer(
                    sock_a, peer_a, stop, ready_sock.set, euid=sock_a.parent.stat().st_uid
                )
            )
            await asyncio.wait_for(ready_http.wait(), timeout=5.0)
            await asyncio.wait_for(ready_sock.wait(), timeout=5.0)
            try:
                assert stat.S_IMODE(sock_a.lstat().st_mode) == 0o600
                await _assert_forward_outcomes(peer_a, seen_b)
                await _assert_peer_http_guards(port_b)
            finally:
                stop.set()
                _ = await asyncio.gather(http_task, sock_task)
                assert not sock_a.exists()


async def test_snapshot_path_escape_and_oversized_file_are_rejected_while_valid_persists(
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    port_b = unused_tcp_port_factory()
    with tempfile.TemporaryDirectory(prefix="dmcp-esc-", dir="/tmp") as tmp:
        root = Path(tmp)
        home_b = root / "b"
        snap_dir = home_b / "logs" / "computer" / "snapshots"
        snap_dir.mkdir(parents=True)
        outside = root / "secret.png"
        _ = outside.write_bytes(b"secret")
        huge = snap_dir / "huge.png"
        _ = huge.write_bytes(b"x" * (DESKTOP_MCP_MAX_TRANSFER_BYTES + 1))
        stamp = "20261226T043000123456"
        valid = snap_dir / f"agent-{_AGENT}-{stamp}.png"
        _ = valid.write_bytes(b"valid-png")

        comp_b = root / "b-comp.sock"
        responses = iter([str(outside), str(huge), str(valid)])

        def answer_b(req: dict[str, object]) -> dict[str, object]:
            return {
                "id": req["id"],
                "ok": True,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"path": next(responses)})}],
                    "isError": False,
                },
            }

        async with _fake_sidecar(comp_b, answer_b):
            peer_b = DesktopMcpPeer(
                local_host="host-b",
                known_hosts=frozenset({"host-a"}),
                peer_hosts=frozenset({"host-a"}),
                exchange=AgentMessagePeerExchange(
                    lambda _n: httpx.URL(f"http://127.0.0.1:{port_b}")
                ),
                home=home_b,
                computer_socket=comp_b,
            )
            handler = peer_b.route().handler
            req_bytes = (
                DesktopPeerRequest(
                    source_host="host-a",
                    target_host="host-b",
                    service="computer",
                    tool="snapshot",
                    args={},
                    agent_id=_AGENT,
                )
                .model_dump_json()
                .encode("utf-8")
            )
            _, body1, _ = await handler(req_bytes)
            reply1 = DesktopPeerReply.model_validate_json(body1)
            assert reply1.ok is False and reply1.error is not None and "escaped" in reply1.error
            assert outside.exists()

            _, body2, _ = await handler(req_bytes)
            reply2 = DesktopPeerReply.model_validate_json(body2)
            assert (
                reply2.ok is False and reply2.error is not None and "transfer limit" in reply2.error
            )
            assert huge.exists()

            _, body3, _ = await handler(req_bytes)
            reply3 = DesktopPeerReply.model_validate_json(body3)
            assert reply3.ok is True
            assert reply3.artifact_stamp == stamp
            assert reply3.artifact_remote_path == str(valid.resolve())
            assert valid.exists()


async def test_screenshot_home_verification_blocks_suffix_spoof_and_symlink_escape(
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    port_b = unused_tcp_port_factory()
    with tempfile.TemporaryDirectory(prefix="dmcp-sym-", dir="/tmp") as tmp:
        root = Path(tmp)
        home_b = root / "b"
        user_home_b = root / "users" / "bob"
        shots_dir = user_home_b / "shots"
        spoof_dir = root / "other" / "shots"
        for d in (home_b, shots_dir, spoof_dir):
            d.mkdir(parents=True)
        outside = root / "secret.png"
        _ = outside.write_bytes(b"secret")
        spoof = spoof_dir / "page.png"
        _ = spoof.write_bytes(b"spoof")
        escape_link = shots_dir / "link.png"
        escape_link.symlink_to(outside)
        valid = shots_dir / "page.png"
        _ = valid.write_bytes(b"valid-shot")

        chrome_b = root / "b-chrome.sock"
        responses = iter([str(spoof), str(escape_link), str(valid), str(valid)])

        def answer_b(req: dict[str, object]) -> dict[str, object]:
            return {
                "id": req["id"],
                "ok": True,
                "result": {
                    "content": [
                        {"type": "text", "text": f"Saved screenshot to {next(responses)}."}
                    ],
                    "isError": False,
                },
            }

        async with _fake_sidecar(chrome_b, answer_b):
            peer_b = DesktopMcpPeer(
                local_host="host-b",
                known_hosts=frozenset({"host-a"}),
                peer_hosts=frozenset({"host-a"}),
                exchange=AgentMessagePeerExchange(
                    lambda _n: httpx.URL(f"http://127.0.0.1:{port_b}")
                ),
                home=home_b,
                user_home_dir=user_home_b,
                chrome_socket=chrome_b,
            )
            peer_no_home = DesktopMcpPeer(
                local_host="host-b",
                known_hosts=frozenset({"host-a"}),
                peer_hosts=frozenset({"host-a"}),
                exchange=AgentMessagePeerExchange(
                    lambda _n: httpx.URL(f"http://127.0.0.1:{port_b}")
                ),
                home=home_b,
                chrome_socket=chrome_b,
            )

            def make_req(target_path: str) -> bytes:
                return (
                    DesktopPeerRequest(
                        source_host="host-a",
                        target_host="host-b",
                        service="chrome",
                        tool="take_screenshot",
                        args={},
                        capture_target_path=target_path,
                    )
                    .model_dump_json()
                    .encode("utf-8")
                )

            _, spoof_body, _ = await peer_b.route().handler(make_req("~/shots/page.png"))
            spoof_reply = DesktopPeerReply.model_validate_json(spoof_body)
            assert (
                spoof_reply.ok is False
                and spoof_reply.error is not None
                and "escaped" in spoof_reply.error
            )

            _, sym_body, _ = await peer_b.route().handler(make_req("~/shots/link.png"))
            sym_reply = DesktopPeerReply.model_validate_json(sym_body)
            assert (
                sym_reply.ok is False
                and sym_reply.error is not None
                and "escaped" in sym_reply.error
            )

            _, no_home_body, _ = await peer_no_home.route().handler(make_req("~/shots/page.png"))
            no_home_reply = DesktopPeerReply.model_validate_json(no_home_body)
            assert (
                no_home_reply.ok is False
                and no_home_reply.error is not None
                and "escaped" in no_home_reply.error
            )

            _, ok_body, _ = await peer_b.route().handler(make_req("~/shots/page.png"))
            ok_reply = DesktopPeerReply.model_validate_json(ok_body)
            assert ok_reply.ok is True
            assert ok_reply.artifact_remote_path == str(valid.resolve())
            assert valid.exists()


async def _sock_raw_line(sock_path: Path, payload: bytes) -> bytes:
    reader, writer = await asyncio.open_unix_connection(path=str(sock_path))
    try:
        writer.write(payload + b"\n")
        await writer.drain()
        return await reader.readline()
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


def _unexpected_endpoint(host: str) -> httpx.URL:
    raise AssertionError(f"local metadata lookup attempted to contact {host}")


async def test_local_caller_lookup_over_socket_and_remote_route_rejection() -> None:
    with tempfile.TemporaryDirectory(prefix="dmcp-lookup-", dir="/tmp") as tmp:
        root = Path(tmp)
        home_a = root / "a"
        home_a.mkdir()
        sock_a = root / "a-peer.sock"
        peer_a = DesktopMcpPeer(
            local_host="host-a",
            known_hosts=frozenset({"host-b"}),
            peer_hosts=frozenset({"host-b"}),
            exchange=AgentMessagePeerExchange(_unexpected_endpoint),
            home=home_a,
        )
        stop = asyncio.Event()
        ready = asyncio.Event()
        sock_task = asyncio.create_task(
            serve_desktop_peer(
                sock_a,
                peer_a,
                stop,
                ready.set,
                euid=sock_a.parent.stat().st_uid,
                caller_lookup=lambda _agent: ("Lookup Worker", 7),
            )
        )
        await asyncio.wait_for(ready.wait(), timeout=5.0)
        try:
            raw_ok = await _sock_raw_line(
                sock_a,
                DesktopCallerLookupRequest(op="lookup_caller", agent_id=_AGENT)
                .model_dump_json()
                .encode("utf-8"),
            )
            ok_reply = DesktopCallerLookupReply.model_validate_json(raw_ok)
            assert ok_reply.caller_alias == 7
            assert ok_reply.caller_label == "Lookup Worker"

            raw_bad_lookup = await _sock_raw_line(
                sock_a, json.dumps({"op": "lookup_caller", "agent_id": "not-a-uuid"}).encode()
            )
            bad_lookup = DesktopCallerLookupReply.model_validate_json(raw_bad_lookup)
            assert bad_lookup.caller_alias is None and bad_lookup.caller_label is None

            raw_bad_json = await _sock_raw_line(sock_a, b"{bad json")
            bad_json = DesktopPeerReply.model_validate_json(raw_bad_json)
            assert (
                bad_json.ok is False
                and bad_json.error is not None
                and "invalid desktop forward request" in bad_json.error
            )

            raw_fwd = await _sock_raw_line(
                sock_a,
                DesktopForwardRequest(
                    target_host="ghost",
                    service="computer",
                    tool="cursor_position",
                    args={},
                    agent_id=_AGENT,
                )
                .model_dump_json()
                .encode("utf-8"),
            )
            fwd_reply = DesktopPeerReply.model_validate_json(raw_fwd)
            assert (
                fwd_reply.ok is False
                and fwd_reply.error is not None
                and "unknown host ghost" in fwd_reply.error
            )

            status, _, _ = await peer_a.route().handler(
                DesktopCallerLookupRequest(op="lookup_caller", agent_id=_AGENT)
                .model_dump_json()
                .encode("utf-8")
            )
            assert status == 400
        finally:
            stop.set()
            await sock_task


async def test_lookup_caller_soft_degrades_on_missing_error_and_timeout() -> None:
    with tempfile.TemporaryDirectory(prefix="dmcp-lkp-deg-", dir="/tmp") as tmp:
        home_a = Path(tmp) / "a"
        home_a.mkdir()
        peer_a = DesktopMcpPeer(
            local_host="host-a",
            known_hosts=frozenset({"host-b"}),
            peer_hosts=frozenset({"host-b"}),
            exchange=AgentMessagePeerExchange(_unexpected_endpoint),
            home=home_a,
        )
        missing = await peer_a.lookup_caller(_AGENT)
        assert missing == DesktopCallerLookupReply(caller_alias=None, caller_label=None)

        def boom(_agent: UUID) -> tuple[str | None, int | None]:
            raise RuntimeError("boom")

        errored = await peer_a.lookup_caller(_AGENT, caller_lookup=boom)
        assert errored == DesktopCallerLookupReply(caller_alias=None, caller_label=None)

        def odd(_agent: UUID) -> tuple[str | None, int | None]:
            return ("x" * 300, -5)

        normalized = await peer_a.lookup_caller(_AGENT, caller_lookup=odd)
        assert normalized.caller_alias is None
        assert normalized.caller_label == "x" * 256

        release = threading.Event()
        try:

            def slow(_agent: UUID) -> tuple[str | None, int | None]:
                _ = release.wait(timeout=5.0)
                return ("Late", 9)

            timed_out = await peer_a.lookup_caller(_AGENT, caller_lookup=slow)
            assert timed_out == DesktopCallerLookupReply(caller_alias=None, caller_label=None)
        finally:
            release.set()


async def _batch_through_a_peer(
    root: Path, capture: Path, png: bytes, *, fails: bool
) -> tuple[list[dict[str, object]], DesktopPeerReply]:
    """The blocks a batch on host-b answers with, and the reply host-a gets for them."""
    capture.parent.mkdir(parents=True)
    _ = capture.write_bytes(png)
    report = {"ok": not fails, "completed_steps": 1, "results": [{"typed": 1}]}
    snapshot = {"path": str(capture), "source": "screen"}
    blocks: list[dict[str, object]] = [
        *({"type": "text", "text": json.dumps(body)} for body in (report, snapshot)),
        {"type": "image", "data": "aGk=", "mimeType": "image/jpeg"},
    ]

    def answer_b(req: dict[str, object]) -> dict[str, object]:
        return {"id": req["id"], "ok": True, "result": {"content": blocks, "isError": fails}}

    comp_b = root / "b-comp.sock"
    async with _fake_sidecar(comp_b, answer_b):
        peer_b = DesktopMcpPeer(
            local_host="host-b",
            known_hosts=frozenset({"host-a"}),
            peer_hosts=frozenset({"host-a"}),
            exchange=AgentMessagePeerExchange(_unexpected_endpoint),
            home=root / "b",
            computer_socket=comp_b,
        )
        request = DesktopPeerRequest(
            source_host="host-a",
            target_host="host-b",
            service="computer",
            tool="batch",
            args={"steps": [{"tool": "type_text", "args": {"text": "a"}}], "snapshot": {}},
            agent_id=_AGENT,
        )
        _, body, _ = await peer_b.route().handler(request.model_dump_json().encode())
    return blocks, DesktopPeerReply.model_validate_json(body)


def _capture_under(root: Path) -> Path:
    name = f"agent-{_AGENT}-20261228T043000123456.png"
    return root / "b" / "logs" / "computer" / "snapshots" / name


@pytest.mark.parametrize("fails", [False, True])
async def test_the_capture_of_a_batch_crosses_hosts_also_when_a_step_failed(fails: bool) -> None:
    with tempfile.TemporaryDirectory(prefix="dmcp-batch-", dir="/tmp") as tmp:
        root, png = Path(tmp), secrets.token_bytes(2048)
        capture = _capture_under(root)
        blocks, reply = await _batch_through_a_peer(root, capture, png, fails=fails)
        assert reply.ok is True and reply.result == {"content": blocks, "isError": fails}
        assert reply.artifact_file is not None and decode_file_payload(reply.artifact_file) == png
        assert reply.artifact_remote_path == str(capture.resolve())


@pytest.mark.parametrize("fails", [False, True])
async def test_a_batch_whose_capture_is_too_large_still_reports_its_steps(fails: bool) -> None:
    """Its steps already ran, so a caller that lost the report would run them again."""
    with tempfile.TemporaryDirectory(prefix="dmcp-batch-", dir="/tmp") as tmp:
        root, png = Path(tmp), b"x" * (DESKTOP_MCP_MAX_TRANSFER_BYTES + 1)
        capture = _capture_under(root)
        blocks, reply = await _batch_through_a_peer(root, capture, png, fails=fails)
        assert reply.ok is True and reply.artifact_file is None and reply.result is not None
        assert reply.result["isError"] is fails
        content = reply.result["content"]
        assert is_object_list(content) and [content[0], content[2]] == [blocks[0], blocks[2]]
        assert is_object_dict(content[1])
        left_there = object_of(json.loads, str(content[1]["text"]))
        assert is_object_dict(left_there)
        assert "transfer limit" in str(left_there.pop("snapshot_error"))
        assert left_there == {"remote_path": str(capture), "source": "screen"}


async def test_an_inline_snapshot_image_crosses_hosts_unchanged_within_the_body_limit() -> None:
    """The largest reply a snapshot can produce: a PNG at the transfer cap beside a 3 MiB JPEG."""
    with tempfile.TemporaryDirectory(prefix="dmcp-inline-", dir="/tmp") as tmp:
        root = Path(tmp)
        home_b = root / "b"
        snapshots = home_b / "logs" / "computer" / "snapshots"
        snapshots.mkdir(parents=True)
        remote_png = snapshots / f"agent-{_AGENT}-20261228T043000123456.png"
        png = secrets.token_bytes(DESKTOP_MCP_MAX_TRANSFER_BYTES)
        _ = remote_png.write_bytes(png)
        image = {
            "type": "image",
            "data": base64.b64encode(secrets.token_bytes(3 * 1024 * 1024)).decode("ascii"),
            "mimeType": "image/jpeg",
        }
        text = json.dumps({"path": str(remote_png), "source": "screen"})
        result = {"content": [{"type": "text", "text": text}, image], "isError": False}

        def answer_b(req: dict[str, object]) -> dict[str, object]:
            return {"id": req["id"], "ok": True, "result": result}

        comp_b = root / "b-comp.sock"
        async with _fake_sidecar(comp_b, answer_b) as seen_b:
            peer_b = DesktopMcpPeer(
                local_host="host-b",
                known_hosts=frozenset({"host-a"}),
                peer_hosts=frozenset({"host-a"}),
                exchange=AgentMessagePeerExchange(_unexpected_endpoint),
                home=home_b,
                computer_socket=comp_b,
            )
            request = DesktopPeerRequest(
                source_host="host-a",
                target_host="host-b",
                service="computer",
                tool="snapshot",
                args={"inline_image": True},
                agent_id=_AGENT,
            )
            status, body, _ = await peer_b.route().handler(request.model_dump_json().encode())
        assert seen_b[0]["args"] == {"inline_image": True}
        assert status == 200 and len(body) < 0.8 * DESKTOP_MCP_PEER_BODY_LIMIT

        reply = DesktopPeerReply.model_validate_json(body)
        assert reply.result == result
        assert reply.artifact_file is not None and decode_file_payload(reply.artifact_file) == png
        assert reply.artifact_remote_path == str(remote_png.resolve())


def _chrome_call(tool: str, upload: DesktopFilePayload | None = None) -> bytes:
    request = DesktopForwardRequest(
        target_host="host-b",
        service="chrome",
        tool=tool,
        args={},
        agent_id=_AGENT,
        upload_file=upload,
    )
    return request.model_dump_json().encode()


def _asking_host(
    home: Path,
    answer: Callable[[httpx.Request], Coroutine[None, None, httpx.Response]],
    timeout_s: float = 30.0,
) -> DesktopMcpPeer:
    """host-a, whose peer host-b gives `answer`."""
    return DesktopMcpPeer(
        local_host="host-a",
        known_hosts=frozenset({"host-b"}),
        peer_hosts=frozenset({"host-b"}),
        exchange=AgentMessagePeerExchange(
            lambda host: httpx.URL(f"http://{host}"), transport=httpx.MockTransport(answer)
        ),
        home=home,
        timeout_s=timeout_s,
    )


async def _call_through_a_peer(
    root: Path, request: bytes, result: dict[str, object]
) -> tuple[DesktopPeerReply, int]:
    """What host-a tells its caller, and how often the sidecar of host-b ran the tool."""
    chrome_b = root / "b-chrome.sock"
    async with _fake_sidecar(
        chrome_b, lambda req: {"id": req["id"], "ok": True, "result": result}
    ) as seen_b:
        peer_b = DesktopMcpPeer(
            local_host="host-b",
            known_hosts=frozenset({"host-a"}),
            peer_hosts=frozenset({"host-a"}),
            exchange=AgentMessagePeerExchange(_unexpected_endpoint),
            home=root / "b",
            chrome_socket=chrome_b,
        )

        async def answer(sent: httpx.Request) -> httpx.Response:
            status, body, _ = await peer_b.route().handler(sent.content)
            return httpx.Response(status, content=body)

        reply = await _asking_host(root / "a", answer).forward_local(request)
        return reply, len(seen_b)


@pytest.mark.parametrize("late", ["total", "read"])
async def test_a_call_that_is_not_answered_in_time_is_said_to_have_timed_out(
    tmp_path: Path, late: str
) -> None:
    async def answer(request: httpx.Request) -> httpx.Response:
        if late == "read":
            raise httpx.ReadTimeout("", request=request)
        _ = await asyncio.Event().wait()
        raise AssertionError

    reply = await _asking_host(tmp_path, answer, 0.05).forward_local(_chrome_call("click"))
    assert reply.error == "host host-b timed out after 0.05s; the call may have run there"


async def test_a_call_whose_connection_breaks_may_have_run(tmp_path: Path) -> None:
    async def answer(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("cut off", request=request)

    reply = await _asking_host(tmp_path, answer).forward_local(_chrome_call("click"))
    assert reply.error == "host host-b gave no answer (cut off); the call may have run there"


async def test_a_reply_too_large_to_send_is_not_called_a_refusal() -> None:
    """The tool already ran, so a caller that hears "refused" would run it again."""
    with tempfile.TemporaryDirectory(prefix="dmcp-large-", dir="/tmp") as tmp:
        large: dict[str, object] = {
            "content": [{"type": "text", "text": "x" * DESKTOP_MCP_PEER_BODY_LIMIT}]
        }
        reply, runs = await _call_through_a_peer(Path(tmp), _chrome_call("click"), large)
        assert runs == 1
        assert reply.ok is False and reply.error is not None
        assert "refused" not in reply.error and reply.error.startswith("the call ran on host-b")


async def test_an_upload_that_cannot_be_staged_says_why_and_leaves_nothing() -> None:
    """The name fits the wire but no file system, which fails as a full disk does."""
    with tempfile.TemporaryDirectory(prefix="dmcp-stage-", dir="/tmp") as tmp:
        root = Path(tmp)
        upload = encode_file_payload("\N{GRINNING FACE}" * 200, b"hi")
        call = _chrome_call("upload_file", upload)
        reply, runs = await _call_through_a_peer(root, call, {"content": []})
        assert runs == 0
        assert reply.ok is False and reply.error is not None
        assert "File name too long" in reply.error
        assert list((root / "b" / "run" / DESKTOP_MCP_STAGE_DIR_NAME).iterdir()) == []
