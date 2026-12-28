from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from base.lm.harness.antigravity.rpc import (
    AntigravityServer,
    HttpAgyConversationPort,
    extract_subagents_from_summaries,
    find_process_rpc_server,
)

PEER = Path(__file__).parent.with_name("fake_ports.py")


async def test_the_cli_answers_before_a_server_its_tool_started() -> None:
    """A tool's web server on a lower port must not be taken for the CLI's own endpoint."""
    cli = await asyncio.create_subprocess_exec(
        sys.executable, str(PEER), stdout=asyncio.subprocess.PIPE, start_new_session=True
    )
    try:
        assert cli.stdout is not None
        port = int(await cli.stdout.readline())
        server = await find_process_rpc_server(cli.pid, "token")
        assert server is not None and server.address == f"127.0.0.1:{port}"
    finally:
        os.killpg(cli.pid, signal.SIGKILL)
        _ = await cli.wait()


def _garbage(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"<html>another app</html>")


def _too_deep(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"[" * 200_000 + b"]" * 200_000)


async def _silence(_request: httpx.Request) -> httpx.Response:
    await asyncio.sleep(30)
    return httpx.Response(200, json={})


def _read_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("", request=request)


@pytest.mark.parametrize(
    ("handler", "reason"),
    [
        (_garbage, "invalid JSON"),
        (_too_deep, "invalid JSON"),
        (_silence, r"no answer in 0\.2 s"),
        (_read_timeout, "ReadTimeout"),
    ],
)
async def test_a_message_the_endpoint_did_not_take_fails_with_the_reason(
    handler: Callable[[httpx.Request], httpx.Response], reason: str
) -> None:
    """The desktop bridge looks for the endpoint again after a `RuntimeError`, and only then."""
    server = AntigravityServer("127.0.0.1:4242", "csrf")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        port = HttpAgyConversationPort(server=server, http_client=http, timeout_s=0.2)
        with pytest.raises(RuntimeError, match=f"SendUserCascadeMessage.*{reason}"):
            _ = await port.send_user_message("c-1", "hello", client_message_id="k1")


def _child(name: str) -> dict[str, object]:
    return {
        "status": "CASCADE_RUN_STATUS_RUNNING",
        "killed": False,
        "summary": f"summary of {name}",
        "trajectoryMetadata": {"parentConversationId": "parent"},
    }


@pytest.mark.parametrize(
    "broken", [b"{", b"\xff", b"[" * 200_000], ids=["cut-off", "not-text", "too-deep"]
)
def test_an_unreadable_descriptor_costs_only_its_own_label(tmp_path: Path, broken: bytes) -> None:
    folder = tmp_path / "brain/parent/.system_generated/subagents"
    folder.mkdir(parents=True)
    _ = (folder / "broken.json").write_bytes(broken)
    good = {"conversationId": "good", "subagentDescriptor": {"role": "reviewer"}}
    _ = (folder / "good.json").write_text(json.dumps(good))
    found = extract_subagents_from_summaries(
        {name: _child(name) for name in ("broken", "good")}, "parent", app_data_dir=tmp_path
    )
    assert {sub.external_id: sub.label for sub in found} == {
        "broken": "summary of broken",
        "good": "reviewer",
    }
