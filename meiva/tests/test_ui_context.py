# meiva:note
# UI writes use the resolved caller and runtime retry identity with controlled HTTP only.

import asyncio
import json
import os
import socket
import sys
import threading
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from uuid import NAMESPACE_URL, uuid5

import httpx
import pytest
from pydantic import TypeAdapter, ValidationError

from base.agents.context import MeivaContext
from base.agents.context.clients import ClientSet
from base.agents.context.gateway_client.transport import GatewayTransportInputs
from base.agents.context.identity import AgentIdentity, ExternalLease
from base.agents.sdk.operation_ids import ExecutionIdentity, OperationIds
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV, LEGACY_OWNER_SDK_SOCKET_ENV
from meiva import ui
from meiva.sdk_surface import process_context


@pytest.fixture
def restore_context() -> Iterator[None]:
    previous = process_context.unbind_context()
    try:
        yield
    finally:
        process_context.unbind_context()
        if previous is not None:
            process_context.bind_context(previous)


@pytest.mark.usefixtures("restore_context")
@pytest.mark.parametrize("external", [False, True])
def test_ui_batch_and_retry_use_the_resolved_native_or_external_identity(external: bool) -> None:
    requests: list[httpx.Request] = []
    admissions: list[int] = []
    revoked = False

    def validate() -> int:
        if revoked:
            raise RuntimeError("attachment expired")
        admissions.append(41)
        return 41

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={"ids": [11, 12]}
            if request.url.path.endswith("/asks")
            else {
                "id": 19,
                "content": "Milestone",
                "suggestions": [],
                "agent_id": 41,
                "mode": "sdk",
                "source_key": "controlled",
                "created_at": "2026-11-12T00:00:00Z",
                "seen": False,
            },
        )

    with httpx.Client(
        base_url="http://controlled", transport=httpx.MockTransport(answer)
    ) as client:
        context = MeivaContext(
            identity=AgentIdentity(
                agent_id=None if external else 41,
                owns_loop=not external,
                lease=ExternalLease(agent_id=41, validate=validate, config=lambda: None)
                if external
                else None,
            ),
            clients=ClientSet(
                gateway_url="http://controlled",
                gateway=lambda _: client,
                factories={
                    GatewayTransportInputs: lambda: GatewayTransportInputs(
                        max_retries_reader=lambda: 1,
                        retry_delay_reader=lambda: 0,
                        memory_deadline_reader=lambda: 4,
                    )
                },
            ),
        )

        def replay() -> None:
            process_context.bind_context(
                replace(
                    context,
                    operation_ids=OperationIds(
                        ExecutionIdentity(uuid5(NAMESPACE_URL, "ui-test"), None)
                    ),
                )
            )

        questions: list[dict[str, object]] = [
            {"title": "First"},
            {"title": "Second", "note_suggestion": "Soon"},
        ]
        replay()
        assert ui.ask(questions) == [11, 12]
        replay()
        assert ui.ask(questions) == [11, 12]
        assert requests[0].headers["Idempotency-Key"] == requests[1].headers["Idempotency-Key"]
        assert all(r.url.path == "/api/agents/41/asks" for r in requests)
        assert b'"type":"text"' in requests[0].content
        assert ui.publish("Milestone") == 19
        ui.close_question(11)
        count = len(requests)
        with pytest.raises(ValueError):
            ui.ask([{"title": "x", "unknown": True}])
        assert len(requests) == count
        if external:
            assert admissions
            revoked = True
            with pytest.raises(RuntimeError, match="attachment expired"):
                ui.ask(questions)
            assert len(requests) == count


@pytest.mark.usefixtures("restore_context")
async def test_ui_set_steps_validates_requires_owner_socket_and_routes_via_owner_sdk() -> None:
    with pytest.raises(ValidationError, match="blocked_reason"):
        _ = ui.set_steps([{"title": "Wait CI", "status": "blocked"}])
    with pytest.raises(ValidationError, match="only allowed"):
        _ = ui.set_steps([{"title": "Run tests", "status": "done", "blocked_reason": "no"}])
    with pytest.raises(ValueError, match="at most 30"):
        _ = ui.set_steps([{"title": f"Step {i}", "status": "pending"} for i in range(31)])
    with pytest.raises(TypeError, match="list of dicts"):
        _ = ui.set_steps(cast(list[dict[str, object]], cast(object, "not-a-list")))

    if HOST_SDK_SOCKET_ENV not in os.environ and LEGACY_OWNER_SDK_SOCKET_ENV not in os.environ:
        with pytest.raises(RuntimeError, match="node owner SDK socket"):
            _ = ui.set_steps([{"title": "Phase 1", "status": "in_progress"}])
    else:
        missing_env = {
            k: v
            for k, v in os.environ.items()
            if k not in (HOST_SDK_SOCKET_ENV, LEGACY_OWNER_SDK_SOCKET_ENV)
        }
        proc_missing = await asyncio.create_subprocess_exec(
            sys.executable,
            __file__,
            "missing",
            env=missing_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr_bytes = await asyncio.wait_for(proc_missing.communicate(), 5)
        assert proc_missing.returncode != 0
        assert "node owner SDK socket" in stderr_bytes.decode()

    received: list[dict[str, object]] = []
    obj_adapter = TypeAdapter(dict[str, object])
    with TemporaryDirectory(prefix="meiva-ui-steps-", dir="/tmp") as tmp:
        sock_path = Path(tmp) / "owner.sock"
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(sock_path))
        server.listen(1)

        def serve_once() -> None:
            with server.accept()[0] as conn, conn.makefile("rb") as reader:
                line = reader.readline()
                received.append(obj_adapter.validate_json(line))
                reply = {
                    "result": "steps_updated",
                    "snapshot": {
                        "steps": [
                            {
                                "title": "Phase 1",
                                "status": "in_progress",
                                "blocked_reason": None,
                                "status_changed_at": "2026-12-15T10:00:00Z",
                            }
                        ],
                        "updated_at": "2026-12-15T10:00:00Z",
                        "max_visible_items": 6,
                    },
                }
                conn.sendall(json.dumps(reply).encode() + b"\n")

        thread = threading.Thread(target=serve_once, daemon=True)
        thread.start()
        try:
            child_env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "HOME": os.environ.get("HOME", tmp),
                HOST_SDK_SOCKET_ENV: str(sock_path),
            }
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                __file__,
                "send",
                env=child_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), 5)
            assert proc.returncode == 0, stderr_bytes.decode()
            snapshot = obj_adapter.validate_json(stdout_bytes)
        finally:
            thread.join(timeout=3)
            server.close()

    assert received == [
        {
            "action": "set_steps",
            "operation_key": None,
            "steps": [{"title": "Phase 1", "status": "in_progress", "blocked_reason": None}],
        }
    ]
    assert snapshot["max_visible_items"] == 6
    assert len(TypeAdapter(list[dict[str, object]]).validate_python(snapshot["steps"])) == 1


if __name__ == "__main__":
    _ = sys.stdout.write(json.dumps(ui.set_steps([{"title": "Phase 1", "status": "in_progress"}])))
