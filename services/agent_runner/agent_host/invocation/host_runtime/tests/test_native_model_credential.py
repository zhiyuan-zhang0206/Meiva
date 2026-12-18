"""Native host turns report missing credentials and settle the graph checkpoint."""

import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Self

import pytest
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatResult
from pydantic import Field

from base.agents.messages.reply_intent import DISPLAY_TO_USER
from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.clock.tests.seeded_rng import seeded_rng
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    signed_origin,
    verify_document,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    NativeConfig,
    NodeConfig,
    SignedDocument,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.operator_contracts import (
    QuotaTransition,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    compose_handoff,
    prepare_handoff,
    record_handoff,
)
from services.agent_runner.agent_host.invocation.host_runtime.native import native_graphs
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnFailure,
    HostTurnInput,
    HostTurnResult,
    HostTurnStatus,
)

from .host_fixture import fixed_now, fixture_host, submit_chat

_MODEL = "claude-haiku-4-5-20251001"


class _NativeReplyModel(FakeMessagesListChatModel):
    requests: list[list[BaseMessage]] = Field(default_factory=list[list[BaseMessage]])

    def bind_tools(self, tools: Sequence[object], **kwargs: object) -> Self:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        self.requests.append(messages)
        return super()._generate(messages, stop, run_manager, **kwargs)


def _config(home: Path) -> NodeConfig:
    genesis, origin = signed_membership(), signed_origin()
    workspace = home.parent / "workspace"
    workspace.mkdir()
    return NodeConfig(
        node="mini",
        cluster=CLUSTER,
        operator_key=public_key(KEYS["operator"]).hex(),
        genesis_digest=verify_document(genesis).revision.digest,
        membership=[
            SignedDocument(
                payload=genesis.signing_bytes().decode(), signature=genesis.signature.hex()
            )
        ],
        agents=[
            AgentConfig(
                agent=AGENT,
                workspace=workspace,
                activate=True,
                harness=Harness.MEIVA,
                model=_MODEL,
                native=NativeConfig(
                    thread_id=42, delivery="prefix", model_credentials_from_runner=True
                ),
                placement=[
                    SignedDocument(
                        payload=origin.signing_bytes().decode(), signature=origin.signature.hex()
                    )
                ],
            )
        ],
        port=1,
        local_token_file=home / "not-used",
    )


async def test_a_missing_model_key_fails_one_turn_naming_the_variable(tmp_path: Path) -> None:
    home = tmp_path.resolve() / "home"
    home.mkdir()
    writes = fixture_host(home)
    graph = native_graphs(
        _config(home),
        home=home,
        executable=sys.executable,
        environ={},
        rng=seeded_rng(),
        runner_provider_environment={},
        timezone="UTC",
    )[AGENT]

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        return await graph.execute(turns, turn, home=home, clock=system_clock())

    turns = HostTurnExecutor(writes, execute, fixed_now)
    inbox_id = submit_chat(writes, "hello")

    failed = await turns.run_next(AGENT)

    assert failed is not None and failed.inbox_id == inbox_id
    assert (failed.status, failed.failure_reason) == (
        HostTurnStatus.FAILED,
        HostTurnFailure.NOT_SUBMITTED,
    )
    assert failed.failure_detail == f"missing model credential ANTHROPIC_API_KEY for {_MODEL}"
    assert turns.read(AGENT, inbox_id) == failed, "the detail is durable on the turn record"
    assert await turns.run_next(AGENT) is None, "no retry until new input arrives"


@pytest.mark.parametrize("with_handoff", [False, True])
async def test_first_native_turn_settles_the_graph_checkpoint(
    tmp_path: Path, with_handoff: bool
) -> None:
    home = tmp_path.resolve() / "home"
    home.mkdir()
    writes = fixture_host(home)
    graph = native_graphs(
        _config(home),
        home=home,
        executable=sys.executable,
        environ={},
        rng=seeded_rng(),
        runner_provider_environment={},
        timezone="UTC",
    )[AGENT]
    model = _NativeReplyModel(
        responses=[
            AIMessageChunk(
                content=f"{DISPLAY_TO_USER}\nNative reply",
                response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
                usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            )
        ],
    )
    graph = replace(graph, llm=model)

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        request = replace(turn, opening_notes=compose_handoff(turn))
        return await graph.execute(turns, request, home=home, clock=system_clock())

    handoff_id: int | None = None
    turns = HostTurnExecutor(
        writes, execute, fixed_now, active_handoff=lambda _: (handoff_id, False)
    )
    inbox_id = submit_chat(writes, "First Native input")
    if with_handoff:
        transition = QuotaTransition(
            from_harness=Harness.CODEX,
            to_harness=Harness.MEIVA,
            reason="fixture switch",
            decided_at=fixed_now(),
        )
        handoff = await prepare_handoff(turns, AGENT, transition, "A predecessor's letter")
        handoff_id = record_handoff(writes, handoff)

    completed = await turns.run_next(AGENT)

    assert completed is not None and completed.inbox_id == inbox_id
    assert completed.status is HostTurnStatus.COMPLETED and completed.result is not None
    assert completed.result.harness == "meiva" and completed.result.handoff_inbox_id == handoff_id
    assert turns.read(AGENT, inbox_id) == completed
    assert any("First Native input" in message.text for message in model.requests[0])
    assert (
        any("A predecessor's letter" in message.text for message in model.requests[0])
        == with_handoff
    )
