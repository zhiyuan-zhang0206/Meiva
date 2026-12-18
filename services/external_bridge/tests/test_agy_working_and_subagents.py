from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx
from pydantic import TypeAdapter

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.app_state import AgySubagentInfo
from base.lm.harness.antigravity.rpc import HttpAgyConversationPort
from services.external_bridge.core import (
    BridgeStateStore,
    ExternalBridgeConfig,
    ExternalBridgeService,
    McpStreamableClient,
    TranscriptProjector,
)
from services.external_bridge.providers.antigravity import (
    AntigravityRuntimeAdapter,
    FakeAgyConversationPort,
)

_TEST_TOKEN = "agy-ws-" + hashlib.sha256(b"agy-working-subagents").hexdigest()
_OBJ = TypeAdapter(dict[str, object])


def _append_jsonl(path: Path, row: dict[str, object]) -> None:
    line = json.dumps(row) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        _ = handle.write(line)


@dataclass(slots=True)
class _RuntimeMcpBackend:
    reported_batches: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    reported_runtime_states: list[dict[str, object]] = field(
        default_factory=list[dict[str, object]]
    )
    displayed_replies: list[dict[str, object]] = field(default_factory=list[dict[str, object]])

    def _tool_result(self, tool: str, args: dict[str, object]) -> dict[str, object]:
        if tool == "get_status":
            return {"alias": 18, "uuid": "agent-uuid-18"}
        if tool == "report_work_steps":
            self.reported_batches.append(args)
            return {"ok": True}
        if tool == "report_runtime_state":
            self.reported_runtime_states.append(args)
            return {"ok": True}
        if tool == "display_to_user":
            self.displayed_replies.append(args)
            return {"ok": True}
        raise AssertionError(f"unexpected MCP tool call {tool}")

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(204)
        body = _OBJ.validate_python(object_of(json.loads, request.content.decode("utf-8")))
        method = str(body.get("method"))
        rpc_id = body["id"]
        if method == "initialize":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": rpc_id, "result": {"protocolVersion": "2025-03-26"}},
                headers={"Mcp-Session-Id": "sess-agy-18"},
            )
        params = body.get("params")
        assert is_object_dict(params)
        raw_args = params.get("arguments")
        args = dict(raw_args) if is_object_dict(raw_args) else {}
        structured = self._tool_result(str(params["name"]), args)
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "content": [{"type": "text", "text": "{}"}],
                    "structuredContent": structured,
                    "isError": False,
                },
            },
        )


def _make_agy_mock_handler(
    session_id: str,
    seen_methods: list[str],
    state_box: dict[str, str],
) -> httpx.MockTransport:
    def handle_agy(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", maxsplit=1)[-1]
        seen_methods.append(method)
        if method == "GetCascadeTrajectory":
            return httpx.Response(
                200,
                json={
                    "status": state_box["trajectory_status"],
                    "numTotalSteps": 1,
                    "trajectory": {
                        "steps": [
                            {
                                "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                                "status": state_box["step_status"],
                            }
                        ]
                    },
                },
            )
        if method == "GetAllCascadeTrajectories":
            return httpx.Response(
                200,
                json={
                    "trajectorySummaries": {
                        session_id: {"status": "CASCADE_RUN_STATUS_WAITING_FOR_DEPENDENTS"},
                        "child-spec": {
                            "status": "CASCADE_RUN_STATUS_RUNNING",
                            "killed": False,
                            "createdTime": "2026-12-16T10:00:01Z",
                            "lastModifiedTime": "2026-12-16T10:00:08Z",
                            "trajectoryMetadata": {
                                "parentConversationId": session_id,
                                "subagentSpec": {
                                    "role": "Codebase Researcher",
                                    "typeName": "research",
                                },
                            },
                        },
                        "child-disk": {
                            "status": "CASCADE_RUN_STATUS_WAITING_FOR_DEPENDENTS",
                            "killed": False,
                            "createdTime": "2026-12-16T10:00:02Z",
                            "lastModifiedTime": "2026-12-16T10:00:09Z",
                            "trajectoryMetadata": {"parentConversationId": session_id},
                        },
                        "grandchild-active": {
                            "status": "CASCADE_RUN_STATUS_RUNNING",
                            "killed": False,
                            "trajectoryMetadata": {"parentConversationId": "child-disk"},
                        },
                        "child-killed": {
                            "status": "CASCADE_RUN_STATUS_RUNNING",
                            "killed": True,
                            "trajectoryMetadata": {"parentConversationId": session_id},
                        },
                    }
                },
            )
        raise AssertionError(f"unexpected Antigravity RPC {method}")

    return httpx.MockTransport(handle_agy)


def _assert_parent_subagents(
    by_id: dict[str, object],
) -> None:
    assert set(by_id) == {"child-spec", "child-disk"}


async def test_http_agy_port_bind_vs_get_state_subagents_and_file_fallback(
    tmp_path: Path,
) -> None:
    session_id = "conv-parent-18"
    sub_dir = tmp_path / "brain" / session_id / ".system_generated" / "subagents"
    sub_dir.mkdir(parents=True)
    _ = (sub_dir / "child-disk.json").write_text(
        json.dumps(
            {
                "conversationId": "child-disk",
                "subagentDescriptor": {"role": "Disk Fallback Role", "typeName": "research"},
            }
        ),
        encoding="utf-8",
    )

    seen_methods: list[str] = []
    state_box = {
        "trajectory_status": "CASCADE_RUN_STATUS_IDLE",
        "step_status": "CORTEX_STEP_STATUS_GENERATING",
    }
    transport = _make_agy_mock_handler(session_id, seen_methods, state_box)

    async with httpx.AsyncClient(transport=transport) as http:
        port = HttpAgyConversationPort.from_endpoint(
            ls_address="127.0.0.1:57308",
            csrf_token=_TEST_TOKEN,
            http_client=http,
            app_data_dir=tmp_path,
        )
        adapter = AntigravityRuntimeAdapter(port=port, make_uuid=lambda: "u-1")

        bound = await adapter.bind(session_id)
        assert bound.run_state == "RUN_STATE_RUNNING"
        assert seen_methods == ["GetCascadeTrajectory"]

        state = await adapter.get_state(session_id)
        assert state.run_state == "RUN_STATE_RUNNING"
        by_id = {sub.external_id: sub for sub in state.subagents}
        _assert_parent_subagents(dict(by_id))
        child_spec = by_id["child-spec"]
        child_disk = by_id["child-disk"]
        assert (child_spec.label, child_spec.status, child_spec.active_workers_count) == (
            "Codebase Researcher",
            "running",
            0,
        )
        assert (child_spec.started_at, child_spec.last_active_at) == (
            "2026-12-16T10:00:01Z",
            "2026-12-16T10:00:08Z",
        )
        assert (child_disk.label, child_disk.status, child_disk.active_workers_count) == (
            "Disk Fallback Role",
            "running",
            1,
        )

        state_box["step_status"] = "CORTEX_STEP_STATUS_DONE"
        idle_state = await adapter.get_state(session_id)
        assert idle_state.run_state == "RUN_STATE_IDLE"


def test_transcript_projector_cross_poll_tool_call_settlement(tmp_path: Path) -> None:
    transcript_path = tmp_path / "transcript_full.jsonl"
    store = BridgeStateStore(tmp_path / "bridge_state.json")
    adapter = AntigravityRuntimeAdapter(
        port=FakeAgyConversationPort(),
        make_uuid=lambda: "u-1",
    )
    projector = TranscriptProjector(
        adapter=adapter,
        transcript_path=transcript_path,
        session_id="conv-cross",
    )

    _append_jsonl(
        transcript_path,
        {
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-16T10:00:00Z",
            "content": "Run test suite",
        },
    )
    _append_jsonl(
        transcript_path,
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 1,
            "created_at": "2026-12-16T10:00:01Z",
            "thinking": "Running pytest now",
            "meiva_reasoning_ms": 200,
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q"}}],
        },
    )

    res1 = projector.poll(store.load(), pending_inbox_prompts={51: "Run test suite"})
    store.save(res1.next_state)
    assert len(res1.batches) == 1
    assert [s.kind for s in res1.batches[0].steps] == ["agent_reasoning", "agent_code"]
    call_step = res1.batches[0].steps[1]
    assert call_step.activity_pending is True
    assert projector.has_open_calls() is True

    _append_jsonl(
        transcript_path,
        {
            "type": "GENERIC",
            "status": "DONE",
            "source": "MODEL",
            "step_index": 2,
            "created_at": "2026-12-16T10:00:05Z",
            "content": "12 passed",
        },
    )
    res2 = projector.poll(store.load())
    store.save(res2.next_state)
    assert projector.has_open_calls() is False
    assert len(res2.batches) == 1
    assert res2.batches[0].turn_key == "inbox:51"
    assert [s.kind for s in res2.batches[0].steps] == ["agent_code", "code_output"]
    settled_call, output_step = res2.batches[0].steps
    assert settled_call.item_id == call_step.item_id
    assert settled_call.activity_pending is False
    assert output_step.activity_pending is False


def test_transcript_projector_settles_open_calls_on_idle(tmp_path: Path) -> None:
    transcript_path = tmp_path / "transcript_full.jsonl"
    store = BridgeStateStore(tmp_path / "bridge_state.json")
    adapter = AntigravityRuntimeAdapter(
        port=FakeAgyConversationPort(),
        make_uuid=lambda: "u-1",
    )
    projector = TranscriptProjector(
        adapter=adapter,
        transcript_path=transcript_path,
        session_id="conv-idle",
    )
    _append_jsonl(
        transcript_path,
        {
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-16T10:00:00Z",
            "content": "Read file",
        },
    )
    _append_jsonl(
        transcript_path,
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 1,
            "created_at": "2026-12-16T10:00:06Z",
            "tool_calls": [{"name": "read_file", "args": {"Path": "a.py"}}],
        },
    )
    res = projector.poll(store.load(), pending_inbox_prompts={51: "Read file"})
    store.save(res.next_state)
    assert projector.has_open_calls() is True
    assert res.batches[0].steps[0].activity_pending is True

    idle_batches = projector.settle_open_calls(ended_at="2026-12-16T10:00:09Z")
    assert projector.has_open_calls() is False
    assert len(idle_batches) == 1
    assert idle_batches[0].turn_key == "inbox:51"
    assert idle_batches[0].steps[0].activity_pending is False
    assert idle_batches[0].steps[0].ended_at == "2026-12-16T10:00:09Z"


async def test_service_sync_runtime_state_working_mid_turn_resync_and_subagents(
    tmp_path: Path,
) -> None:
    transcript_path = tmp_path / "transcript_full.jsonl"
    state_store = BridgeStateStore(tmp_path / "bridge_state.json")
    backend = _RuntimeMcpBackend()
    port = FakeAgyConversationPort(running=True)
    uuid_seq = iter([f"id-{n}" for n in range(1, 50)])

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as http:
        mcp = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_TOKEN,
            http_client=http,
        )
        adapter = AntigravityRuntimeAdapter(port=port, make_uuid=lambda: next(uuid_seq))
        service = ExternalBridgeService(
            config=ExternalBridgeConfig(
                mcp_url="https://meiva.example/mcp",
                agent_alias=18,
                agent_uuid=None,
                label="Agy 18",
                session_id="conv-18",
                transcript_path=transcript_path,
                poll_interval_s=0.05,
            ),
            mcp=mcp,
            adapter=adapter,
            state_store=state_store,
            clock=lambda: datetime(2026, 12, 16, 10, 5, tzinfo=UTC),
            make_uuid=lambda: next(uuid_seq),
        )
        _ = await service.bootstrap()

        # Before any transcript row is written, GetCascadeTrajectory running -> status="running".
        assert await service.sync_runtime_state() is True
        assert backend.reported_runtime_states[-1] == {
            "caller": "agent-uuid-18",
            "status": "running",
            "subagents": [],
        }

        # Deduplicated when state has not changed.
        assert await service.sync_runtime_state() is False

        # Mid-turn reasoning flushes a non-pending work step, then force_resync re-asserts running.
        _append_jsonl(
            transcript_path,
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": 1,
                "created_at": "2026-12-16T10:05:01Z",
                "thinking": "Analyzing logs",
                "meiva_reasoning_ms": 500,
                "tool_calls": [{"name": "read_file", "args": {"Path": "logs.txt"}}],
            },
        )
        steps, _replies = await service.project_once()
        assert steps == 2
        port.subagents = [
            AgySubagentInfo(
                external_id="child-1",
                running=True,
                label="Log Inspector",
                started_at="2026-12-16T10:05:02Z",
                last_active_at="2026-12-16T10:05:04Z",
                active_workers_count=1,
            )
        ]
        assert await service.sync_runtime_state(force_resync=True) is True
        assert backend.reported_runtime_states[-1] == {
            "caller": "agent-uuid-18",
            "status": "running",
            "subagents": [
                {
                    "external_id": "child-1",
                    "status": "running",
                    "label": "Log Inspector",
                    "started_at": "2026-12-16T10:05:02Z",
                    "last_active_at": "2026-12-16T10:05:04Z",
                    "active_workers_count": 1,
                }
            ],
        }

        # Turn completes -> open call settles and status/subagents return to online + [].
        port.running = False
        port.subagents = []
        assert await service.sync_runtime_state() is True
        assert len(backend.reported_batches) == 2
        assert backend.reported_batches[-1]["steps"] == [
            {
                "item_id": "agy:0:call:0",
                "kind": "agent_code",
                "payload": 'read_file({"Path":"logs.txt"})',
                "source": "read_file",
                "ended_at": "2026-12-16T10:05:00Z",
                "activity_pending": False,
            }
        ]
        assert backend.reported_runtime_states[-1] == {
            "caller": "agent-uuid-18",
            "status": "online",
            "subagents": [],
        }
