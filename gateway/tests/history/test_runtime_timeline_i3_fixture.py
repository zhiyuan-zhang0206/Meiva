from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import psycopg
import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.base import ChannelVersions, CheckpointMetadata, empty_checkpoint
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime
from agent.runtime.native.seal import NATIVE_TIMELINE_TURN, NATIVE_TIMELINE_TURN_STARTED_AT
from base.agents.history.delta_read_compat import bind_checkpoint_incarnation
from base.agents.history.timeline import build_timeline_items
from base.agents.messages.kwargs import MeivaMsgType
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.runtime_events.timing import ObservationLedger
from base.api_contracts.runtime_event import format_utc_ms
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.db import Database
from base.events.live.bus import EventBus
from base.events.live.projection import (
    AgentUpdated,
    ChatDelta,
    ChatStart,
    CodeDelta,
    CodeStart,
    ExecOutput,
    ExecStart,
    LLMDone,
    ReasoningDelta,
    ReasoningStart,
    TimelineHead,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.native_process.turn_identity import ClaimedInput, HostedTurnResources, NativeTurn
from gateway.tests.auth.gateway_config import (
    GatewayTestClient,
    gateway_test_client,
    gateway_test_process,
)
from gateway.tests.events.test_questions_endpoint import seed_agent
from services.agent_runner.agent_host.lifecycle.native_checkpoints import build_checkpointer
from services.agent_runner.agent_host.runtime_timeline import (
    TimelineScope,
    native_block_id,
    timeline_id,
)
from services.agent_runner.agent_host.timeline.drafts import NativeDrafts
from services.agent_runner.agent_host.timeline.native import (
    NativeBoundaryWriter,
    NativeTimelineWriter,
)

pytestmark = pytest.mark.usefixtures("gateway_data_plane")

_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "tests/fixtures/runtime_timeline/i3_working_clock_scenario.json"
)
_T0 = datetime(2026, 12, 4, 5, tzinfo=UTC)
_MODE = UserDeliveryMode.PREFIX
_MACHINE = "runtime-timeline-i3"
_PUBLIC_AGENT_ID = 101


class _Clock:
    def __init__(self) -> None:
        self.time = _T0

    def now(self) -> datetime:
        return self.time

    def step(self, offset: int) -> None:
        self.time = _T0 + timedelta(seconds=offset)

    def clock(self) -> Clock:
        return Clock(ClockConfig("UTC", "UTC", False), timers=SYSTEM_TIMERS, now=self.now)


async def _no_stop(_verb: Literal["restart", "terminate"] | None) -> None:
    return None


class _Scenario:
    def __init__(
        self,
        owner: RuntimeIncarnation,
        context: UUID,
        clock: _Clock,
        pool: AsyncConnectionPool,
        bus: EventBus,
        checkpointer: AsyncPostgresSaver,
        observations: ObservationLedger,
    ) -> None:
        lease = owner.write_lease
        assert lease is not None
        self.agent = owner.agent_id
        self.clock = clock
        self.turn = NativeTurn(self.agent, lease.id, 1, _no_stop, started_at=_T0)
        self.turn_id = str(timeline_id(str(lease.id), "1"))
        self.writer = NativeBoundaryWriter(pool, owner, _MODE, None, observations)
        self.drafts = NativeDrafts(
            TimelineScope(0, context, _MODE.value, True),
            lease,
            HostedTurnResources(native_turn=self.turn),
            bus=bus,
            clock=clock.clock(),
            observations=observations,
        )
        self.checkpointer = checkpointer
        self.config = bind_checkpoint_incarnation(
            {
                "configurable": {
                    "thread_id": str(self.agent),
                    "checkpoint_ns": "",
                    NATIVE_TIMELINE_TURN: self.turn.turn,
                    NATIVE_TIMELINE_TURN_STARTED_AT: _T0,
                }
            },
            owner,
        )
        self.messages: list[BaseMessage] = []
        self.frames: list[str] = []
        self.pages: dict[str, object] = {}
        self.save_no = 0
        self.context = str(context)
        self.identities = {self.context: "ctx-i3-scenario", self.turn_id: "turn-i3-scenario"}
        for position, label in {
            "0.0": "blk-input-1",
            "1.0": "blk-reason-1",
            "1.1": "blk-tool-1",
            "2.0": "blk-tool-result-1",
            "3.0": "blk-reply-1",
            "4.0": "blk-reason-2",
            "5.0": "blk-input-2",
            "6.0": "blk-reply-2",
        }.items():
            self.identities[str(native_block_id(self.turn_id, 0, position))] = label

    def emit(self, offset: int, event: str) -> None:
        self.clock.step(offset)
        self.drafts(event, self.frames.append)

    def input_frame(self, offset: int, *messages: BaseMessage) -> None:
        items, _ = build_timeline_items(
            [*self.messages, *messages], start=len(self.messages), inputs=TimestampPolicy.off()
        )
        self.clock.step(offset)
        for item in items:
            if item.kind != "inbound_chat":
                continue
            self.drafts.claim_input(
                ClaimedInput(item.item_id, item.payload, item.source, item.inbound_id),
                self.frames.append,
            )

    async def save(self, offset: int, *messages: BaseMessage) -> None:
        self.clock.step(offset)
        self.messages.extend(messages)
        self.save_no += 1
        checkpoint = empty_checkpoint()
        checkpoint["channel_values"]["messages"] = list(self.messages)
        versions: ChannelVersions = {"messages": str(self.save_no)}
        checkpoint["channel_versions"].update(versions)
        metadata = CheckpointMetadata(source="loop", step=self.save_no)
        result = await self.checkpointer.aput(self.config, checkpoint, metadata, versions)
        self.config = bind_checkpoint_incarnation(
            {
                **self.config,
                "configurable": {
                    **self.config.get("configurable", {}),
                    **result.get("configurable", {}),
                },
            },
            self.writer.incarnation,
        )

    async def page(self, client: GatewayTestClient, name: str, offset: int) -> None:
        self.clock.step(offset)
        await self.drafts.flush_snapshot()
        response = client.get(f"/api/agents/{self.agent}/timeline/v2")
        assert response.is_success, response.text
        page = response.json()
        assert page["server_now"] == format_utc_ms(self.clock.now())
        self.pages[name] = _normalize(page, self.identities)
        if name in (
            "after_visible_reply_empty_next_block",
            "mid_turn_steered_input",
            "turn_ended_settled",
        ):
            self.frames.append(
                TimelineHead(
                    agent_id=self.agent, head_seq=page["head_seq"], freshness="fresh"
                ).model_dump_json()
            )

    def fixture(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "agent_id": _PUBLIC_AGENT_ID,
            "epoch": 0,
            "context_id": self.identities[self.context],
            "turn_id": self.identities[self.turn_id],
            "turn_started_at": format_utc_ms(_T0),
            "turn_ended_at": format_utc_ms(_T0 + timedelta(seconds=18)),
            "pages": self.pages,
            "agent_updated": _normalize(
                AgentUpdated(agent_id=self.agent).model_dump(), self.identities
            ),
            "sse_frames": [_normalize(json.loads(event), self.identities) for event in self.frames],
        }


def _normalize(value: object, identities: Mapping[str, str]) -> object:
    if isinstance(value, str):
        return identities.get(value, value)
    if is_object_list(value):
        return [_normalize(item, identities) for item in value]
    if not is_object_dict(value):
        return value
    result = {key: _normalize(item, identities) for key, item in value.items()}
    if "agent_id" in result:
        result["agent_id"] = _PUBLIC_AGENT_ID
    if "source_key" in result:
        result["source_key"] = f"i3-scenario-seq-{result['seq']} ".ljust(43, "A").replace(" ", "-")
    return result


def _input(text: str, inbound_id: int, clock: _Clock) -> HumanMessage:
    return HumanMessage(
        id=f"i3-inbound-{inbound_id}",
        content=text,
        additional_kwargs={
            "meiva_msg_type": MeivaMsgType.INBOUND.value,
            "meiva_source": "user",
            "meiva_inbound_id": inbound_id,
            "meiva_created_at": format_utc_ms(clock.now()),
        },
    )


def _think(text: str) -> dict[str, str]:
    return {"type": "thinking", "thinking": text}


async def _first_reply(scene: _Scenario, client: GatewayTestClient) -> None:
    agent = scene.agent
    thought = "Checking service health first."
    command = "meiva status --json"
    output = "all 5 runners healthy"
    reply = "Initial health check passed; running verification next."
    await scene.writer(scene.turn, "opened", _T0)
    inbound = _input("Inspect cluster status and report progress", 1001, scene.clock)
    scene.input_frame(0, inbound)
    await scene.save(0, inbound)
    await scene.page(client, "initial_empty_block", 1)
    scene.emit(1, ReasoningStart(agent_id=agent, item_id="1.0").model_dump_json())
    scene.emit(
        2,
        ReasoningDelta(
            agent_id=agent, item_id="1.0", content="Checking service "
        ).model_dump_json(),
    )
    await scene.page(client, "mid_reasoning", 3)
    scene.emit(
        4, ReasoningDelta(agent_id=agent, item_id="1.0", content="health first.").model_dump_json()
    )
    scene.emit(4, CodeStart(agent_id=agent, item_id="1.1").model_dump_json())
    scene.emit(5, CodeDelta(agent_id=agent, item_id="1.1", content=command).model_dump_json())
    scene.emit(5, ExecStart(agent_id=agent, item_id="2.0", call_item_id="1.1").model_dump_json())
    scene.emit(
        8,
        ExecOutput(
            agent_id=agent, item_id="2.0", content=output, call_item_id="1.1"
        ).model_dump_json(),
    )
    await scene.page(client, "after_tool_result", 8)
    scene.emit(9, ChatStart(agent_id=agent, item_id="3.0").model_dump_json())
    scene.emit(
        9,
        ChatDelta(
            agent_id=agent, item_id="3.0", content="Initial health check passed; "
        ).model_dump_json(),
    )
    scene.emit(
        10,
        ChatDelta(
            agent_id=agent, item_id="3.0", content="running verification next."
        ).model_dump_json(),
    )
    scene.emit(10, LLMDone(agent_id=agent).model_dump_json())
    await scene.save(
        10,
        AIMessage(
            id="i3-check",
            content=[_think(thought)],
            tool_calls=[{"id": "i3-call", "name": "execute_code", "args": {"code": command}}],
        ),
        ToolMessage(
            id="i3-result",
            tool_call_id="i3-call",
            content=output,
            additional_kwargs={"meiva_msg_type": MeivaMsgType.EXEC_OUTPUT.value},
        ),
        AIMessage(id="i3-reply-1", content=reply),
    )
    await scene.page(client, "after_visible_reply_empty_next_block", 11)


async def _second_reply(scene: _Scenario, client: GatewayTestClient) -> None:
    agent = scene.agent
    scene.emit(11, ReasoningStart(agent_id=agent, item_id="4.0").model_dump_json())
    scene.emit(
        12,
        ReasoningDelta(
            agent_id=agent, item_id="4.0", content="Continuing verification "
        ).model_dump_json(),
    )
    await scene.page(client, "continuing_after_visible_reply", 12)
    scene.emit(
        13,
        ReasoningDelta(
            agent_id=agent, item_id="4.0", content="after visible reply."
        ).model_dump_json(),
    )
    scene.emit(13, LLMDone(agent_id=agent).model_dump_json())
    scene.clock.step(14)
    reasoning = AIMessage(
        id="i3-reason-2", content=[_think("Continuing verification after visible reply.")]
    )
    inbound = _input("Also include disk usage summary", 1002, scene.clock)
    scene.input_frame(14, reasoning, inbound)
    await scene.save(14, reasoning, inbound)
    scene.emit(15, ChatStart(agent_id=agent, item_id="6.0").model_dump_json())
    scene.emit(
        15,
        ChatDelta(
            agent_id=agent, item_id="6.0", content="Verification complete "
        ).model_dump_json(),
    )
    await scene.page(client, "mid_turn_steered_input", 16)
    scene.emit(
        18,
        ChatDelta(
            agent_id=agent, item_id="6.0", content="and disk usage is nominal."
        ).model_dump_json(),
    )
    scene.emit(18, LLMDone(agent_id=agent).model_dump_json())
    await scene.save(
        18, AIMessage(id="i3-reply-2", content="Verification complete and disk usage is nominal.")
    )
    await scene.writer(scene.turn, "ended", scene.clock.now())
    await scene.drafts.finish()
    await scene.page(client, "turn_ended_settled", 19)


async def test_i3_fixture_matches_host_and_gateway(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    pytestconfig: pytest.Config,
) -> None:
    agent, context = seed_agent(db_conn), uuid4()
    with db_conn.transaction():
        _ = db_conn.execute("UPDATE agents_meta SET machine=%s WHERE id=%s", (_MACHINE, agent))
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) VALUES (%s,0,'meiva','birth')",
            (agent,),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) VALUES (%s,0,%s,true)",
            (agent, context),
        )
        _ = db_conn.execute(
            "INSERT INTO inbound_messages(agent_id,content,kind,source) VALUES (%s,'admit','chat','user')",
            (agent,),
        )
    owner = await admit_hosted_runtime(aops_pool, agent, _MACHINE, uuid4(), db=database)
    assert owner is not None
    clock, observations = _Clock(), ObservationLedger(128)
    checkpointer = await build_checkpointer(
        aops_pool,
        checkpoint_interval=1,
        expected_owner=owner.owner,
        stage_timeline=NativeTimelineWriter(_MODE, clock.now, observations),
    )
    scene = _Scenario(owner, context, clock, aops_pool, event_bus, checkpointer, observations)
    with (
        gateway_test_process(now=clock.now) as process,
        gateway_test_client(process=process) as client,
    ):
        await _first_reply(scene, client)
        await _second_reply(scene, client)
    rendered = json.dumps(scene.fixture(), indent=2, ensure_ascii=True) + "\n"
    destination = pytestconfig.getoption("runtime_timeline_fixture_output", default=None)
    if isinstance(destination, str):
        _ = Path(destination).write_text(rendered, encoding="utf-8")
    else:
        assert _FIXTURE.read_text(encoding="utf-8") == rendered
