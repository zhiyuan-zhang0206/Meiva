"""The socket transport of the capability service: the SDK's client and `meiva.schedules` in a
child process dial a real Unix socket whose handler is `sdk_routes.dispatch` over a real service."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from base.agents.incarnation.host_capability_wire import (
    BornAncestor,
    CreateSchedule,
    ManageSchedule,
    ReadBornChain,
    SearchMemory,
)
from base.agents.incarnation.host_sdk import (
    HOST_SDK_REQUEST,
    HostSDKClient,
    HostSDKError,
    HostSDKRefusal,
    HostSDKRequest,
    ReadScheduleDetails,
    ReadScheduleDirectory,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from services.agent_runner.agent_host.invocation.host_runtime.capabilities import sdk_routes
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.bindings import (
    OPERATIONS,
    AgentCaller,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.service import (
    MemoryAccess,
)

from .service_fixture import GRANDCHILD, capability_host

_CHILD = Path(__file__).with_name("child_schedules.py")


@asynccontextmanager
async def _serving(tmp_path: Path, *, disabled: tuple[str, ...] = ()) -> AsyncGenerator[Path]:
    memory_root = tmp_path / "memory"
    memory_root.mkdir()
    _ = (memory_root / "ci.md").write_text("# CI\nhow the CI gate runs\n", encoding="utf-8")
    host = capability_host(tmp_path, memory=MemoryAccess(memory_root))

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = HOST_SDK_REQUEST.validate_json(await reader.readline())
        assert sdk_routes.is_capability_request(request)
        answer = await sdk_routes.dispatch(
            host.service,
            AgentCaller(GRANDCHILD, lambda name: name not in disabled, lambda: None),
            request,
        )
        writer.write(answer.model_dump_json().encode() + b"\n")
        await writer.drain()
        writer.close()

    with TemporaryDirectory(prefix="meiva-cap-", dir="/tmp") as directory:
        path = Path(directory) / "host.sock"
        server = await asyncio.start_unix_server(handle, path)
        async with server:
            yield path


async def test_meiva_schedules_create_and_run_now_reach_the_host_service(tmp_path: Path) -> None:
    async with _serving(tmp_path) as path:
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            str(_CHILD),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={
                "PATH": os.defpath,
                "MEIVA_HOME": str(tmp_path),
                HOST_SDK_SOCKET_ENV: str(path),
            },
        )
        out, err = await asyncio.wait_for(child.communicate(), 30)
    assert child.returncode == 0, err.decode()
    answer = object_of(json.loads, out)
    assert is_object_dict(answer)
    assert answer["owner"] == 407 and answer["target"] == 407
    assert answer["status"] == "scheduled"
    assert answer["missing"] == "schedule 4242 does not exist"


async def test_the_client_searches_memory_and_reads_its_birth_chain(tmp_path: Path) -> None:
    async with _serving(tmp_path) as path:
        client = HostSDKClient(path)
        request = SearchMemory(query="CI gate", k=3, purpose="search")
        hits = await asyncio.to_thread(client.search_memory, request)
        chain = await asyncio.to_thread(client.born_chain)
    assert [hit.path for hit in hits] == ["ci.md"]
    assert "how the CI gate runs" in hits[0].chunk
    assert chain[0] == BornAncestor(agent_id=406, label="lead", machine="mini", depth=1)


async def test_the_socket_lists_and_reads_the_callers_schedules(tmp_path: Path) -> None:
    async with _serving(tmp_path) as path:
        client = HostSDKClient(path)
        created = await asyncio.to_thread(
            client.create_schedule,
            CreateSchedule(
                name="nightly",
                trigger_kind="cron",
                message="Check CI",
                cron_expr="0 3 * * *",
            ),
        )
        schedule_id = created["id"]
        assert isinstance(schedule_id, int)
        listed = await asyncio.to_thread(client.read_schedules)
        detail = await asyncio.to_thread(client.read_schedule, schedule_id)
        with pytest.raises(LookupError, match="schedule 4242 does not exist"):
            _ = await asyncio.to_thread(client.read_schedule, 4242)
    assert [row["id"] for row in listed] == [schedule_id]
    assert detail["name"] == "nightly" and detail["id"] == schedule_id


async def test_creating_a_schedule_for_an_unknown_alias_is_refused(tmp_path: Path) -> None:
    async with _serving(tmp_path) as path:
        client = HostSDKClient(path)
        with pytest.raises(LookupError, match="agent 999 is not known to this host"):
            _ = await asyncio.to_thread(
                client.create_schedule,
                CreateSchedule(
                    name="missing",
                    trigger_kind="every",
                    message="m",
                    target=999,
                    interval_seconds=60,
                ),
            )


async def test_a_disabled_sdk_member_is_refused_and_the_born_chain_needs_no_grant(
    tmp_path: Path,
) -> None:
    disabled = (
        "memory.search",
        "schedules.every",
        "schedules.cancel",
        "schedules.list",
        "schedules.get",
    )
    async with _serving(tmp_path, disabled=disabled) as path:
        client = HostSDKClient(path)
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(
                client.search_memory, SearchMemory(query="CI", purpose="search")
            )
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(
                client.create_schedule,
                CreateSchedule(name="n", trigger_kind="every", message="m", interval_seconds=60),
            )
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(client.read_schedules)
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(client.read_schedule, 1)
        assert await asyncio.to_thread(client.born_chain)


def test_each_request_names_the_sdk_member_that_grants_it() -> None:
    def grant(request: HostSDKRequest) -> str | None:
        for operation in OPERATIONS:
            binding = operation.sdk
            if binding is not None and binding.request is type(request):
                return binding.grant(request)
        raise AssertionError(f"no SDK binding for {type(request).__name__}")

    assert (
        grant(CreateSchedule(name="n", trigger_kind="cron", message="m", cron_expr="0 3 * * *"))
        == "schedules.cron"
    )
    assert grant(ManageSchedule(schedule_id=1, operation="run_now")) == "schedules.run_now"
    assert grant(ReadScheduleDirectory()) == "schedules.list"
    assert grant(ReadScheduleDetails(schedule_id=1)) == "schedules.get"
    assert grant(ReadBornChain()) is None
    assert isinstance(HostSDKRefusal(reason="schedule_not_found"), HostSDKRefusal)


async def test_an_agent_caller_cannot_reserve_or_send_schedule_messages(tmp_path: Path) -> None:
    async with _serving(tmp_path) as path:
        client = HostSDKClient(path)
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(client.reserve_schedule_call, 407)
        with pytest.raises(HostSDKError, match="unauthorized"):
            await asyncio.to_thread(client.send_from_schedule, 407, "tick", ordinal=1)
