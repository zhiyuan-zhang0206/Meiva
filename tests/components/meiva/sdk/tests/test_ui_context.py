# meiva:note
# UI writes go to the host that launched the process, with the runtime retry identity.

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

import pytest
from pydantic import TypeAdapter, ValidationError

from base.api_contracts.host.capabilities.host_capability_wire.messages import (
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
)
from base.api_contracts.host.capabilities.host_capability_wire.operations.questions import (
    AskUser,
    CloseUserQuestion,
    QuestionClosed,
    QuestionsAsked,
)
from base.api_contracts.runtime.agent.identity import AgentIdentity
from base.api_contracts.runtime.execution.operation_ids import ExecutionIdentity, OperationIds
from base.daemon.tests.host_sdk_stub import host_sdk_stub
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from base.tests.agent_ids import agent_uuid
from meiva import ui
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.context.process.model.context import MeivaContext


@pytest.fixture
def restore_context() -> Iterator[None]:
    previous = process_context.unbind_context()
    try:
        yield
    finally:
        process_context.unbind_context()
        if previous is not None:
            process_context.bind_context(previous)


def _answer(request: HostSDKRequest) -> HostSDKResult | HostSDKRefusal:
    if isinstance(request, AskUser):
        return QuestionsAsked(ids=[11, 12])
    if isinstance(request, CloseUserQuestion):
        return QuestionClosed()
    raise AssertionError(f"unexpected host request: {request!r}")


@pytest.mark.usefixtures("restore_context")
def test_ui_ask_retry_reuses_the_runtime_operation_key_and_close_reaches_the_host() -> None:
    with host_sdk_stub(_answer) as stub:
        context = MeivaContext(
            identity=AgentIdentity(agent_id=agent_uuid(41), owns_loop=True), environ=stub.environ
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
        first, second = stub.requests
        assert isinstance(first, AskUser) and isinstance(second, AskUser)
        assert first.operation_key == second.operation_key
        ui.close_question(11)
        assert stub.requests[-1] == CloseUserQuestion(id=11)
        count = len(stub.requests)
        with pytest.raises(ValueError):
            ui.ask([{"title": "x", "unknown": True}])
        assert len(stub.requests) == count


@pytest.mark.usefixtures("restore_context")
async def test_ui_set_steps_validates_requires_host_socket_and_routes_via_host_sdk() -> None:
    with pytest.raises(
        ValidationError, match="'pending', 'in_progress', 'paused', 'done' or 'skipped'"
    ):
        _ = ui.set_steps([{"title": "Wait CI", "status": "blocked"}], goal="Wait for CI")
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        _ = ui.set_steps(
            [{"title": "Run tests", "status": "done", "blocked_reason": "no"}],
            goal="Run tests",
        )
    with pytest.raises(ValueError, match="at most 30"):
        _ = ui.set_steps(
            [{"title": f"Step {i}", "status": "pending"} for i in range(31)],
            goal="Run all steps",
        )
    with pytest.raises(TypeError, match="list of dicts"):
        _ = ui.set_steps(cast(list[dict[str, object]], cast(object, "not-a-list")), goal="Goal")

    with pytest.raises(RuntimeError, match="node host SDK socket"):
        _ = ui.set_steps([{"title": "Phase 1", "status": "in_progress"}], goal="Ship phase 1")

    received: list[dict[str, object]] = []
    obj_adapter = TypeAdapter(dict[str, object])
    with TemporaryDirectory(prefix="meiva-ui-steps-", dir="/tmp") as tmp:
        sock_path = Path(tmp) / "host.sock"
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
                        "goal": "Ship phase 1",
                        "steps": [
                            {
                                "title": "Phase 1",
                                "status": "in_progress",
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
            "goal": "Ship phase 1",
            "operation_key": None,
            "steps": [{"title": "Phase 1", "status": "in_progress"}],
        }
    ]
    assert snapshot["max_visible_items"] == 6
    assert len(TypeAdapter(list[dict[str, object]]).validate_python(snapshot["steps"])) == 1


if __name__ == "__main__":
    _ = sys.stdout.write(
        json.dumps(
            ui.set_steps([{"title": "Phase 1", "status": "in_progress"}], goal="Ship phase 1")
        )
    )
