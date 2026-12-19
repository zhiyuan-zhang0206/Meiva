"""Deterministic chat models for Meiva Harness tests."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Self

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatResult
from pydantic import Field

from base.agents.messages.reply_intent import DISPLAY_TO_USER


class ScriptedHarnessModel(FakeMessagesListChatModel):
    requests: list[list[BaseMessage]] = Field(default_factory=list[list[BaseMessage]])
    first_delay_s: float = 0.0
    gate_file: str | None = None

    def bind_tools(self, tools: Sequence[object], **kwargs: object) -> Self:
        _ = tools, kwargs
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

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        if not self.requests:
            if self.gate_file is not None:
                _ = Path(f"{self.gate_file}.waiting").write_text("waiting", encoding="ascii")
                deadline = asyncio.get_running_loop().time() + 15.0
                while not Path(self.gate_file).exists():
                    if asyncio.get_running_loop().time() > deadline:
                        raise TimeoutError("steering gate was not opened")
                    await asyncio.sleep(0.02)
            elif self.first_delay_s > 0:
                await asyncio.sleep(self.first_delay_s)
        return self._generate(messages, stop, None, **kwargs)


def _response(text: str) -> AIMessageChunk:
    return AIMessageChunk(
        content=f"{DISPLAY_TO_USER}\n{text}",
        response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
        usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
    )


def make_model(model: str, *, agent_id: int | None = None) -> ScriptedHarnessModel:
    _ = model, agent_id
    return ScriptedHarnessModel(responses=[_response("Meiva harness reply")])


def make_steered_model(model: str, *, agent_id: int | None = None) -> ScriptedHarnessModel:
    _ = model, agent_id
    gate = os.environ.get("MEIVA_HARNESS_TEST_GATE")
    return ScriptedHarnessModel(
        responses=[_response("First reply"), _response("Merged reply")],
        first_delay_s=0.0 if gate is not None else 1.5,
        gate_file=gate,
    )


def make_multi_model(model: str, *, agent_id: int | None = None) -> ScriptedHarnessModel:
    _ = model, agent_id
    gate = os.environ.get("MEIVA_HARNESS_TEST_GATE")
    return ScriptedHarnessModel(
        responses=[_response("First reply"), _response("Second reply"), _response("Third reply")],
        first_delay_s=0.0 if gate is not None else 1.5,
        gate_file=gate,
    )


def make_slow_model(model: str, *, agent_id: int | None = None) -> ScriptedHarnessModel:
    _ = model, agent_id
    return ScriptedHarnessModel(responses=[_response("Too late")], first_delay_s=30.0)


OVERRIDE = f"{__name__}:make_model"


class SdkProbeModel(ScriptedHarnessModel):
    sdk_environ: dict[str, str] = Field(default_factory=dict)
    probe_count: int = Field(default=0)

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        if self.probe_count == 0:
            self.probe_count = 1
            _ = await asyncio.to_thread(_probe_host_sdk, self.sdk_environ)
        return await super()._agenerate(messages, stop, run_manager, **kwargs)


def _probe_host_sdk(environ: Mapping[str, str]) -> str:
    from base.agents.incarnation.host_capability_wire import SearchMemory
    from base.agents.incarnation.host_sdk import host_sdk_client

    client = host_sdk_client(environ)
    if client is None:
        raise RuntimeError("Meiva harness process has no MEIVA_HOST_SDK_SOCKET")
    hits = client.search_memory(SearchMemory(query="sdk probe", k=1, purpose="recall"))
    return ",".join(hit.path for hit in hits)


def make_sdk_probe_model(model: str, *, sdk_environ: Mapping[str, str]) -> ScriptedHarnessModel:
    _ = model
    return SdkProbeModel(
        responses=[_response("Meiva harness reply")],
        sdk_environ=dict(sdk_environ),
    )


class TwoStepGatedModel(ScriptedHarnessModel):
    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        gate = os.environ.get("MEIVA_HARNESS_TEST_GATE")
        if gate is not None:
            stage = Path(f"{gate}.{len(self.requests)}")
            deadline = asyncio.get_running_loop().time() + 15.0
            while not stage.exists():
                if asyncio.get_running_loop().time() > deadline:
                    raise TimeoutError(f"steering gate {stage.name} was not opened")
                await asyncio.sleep(0.02)
        return self._generate(messages, stop, None, **kwargs)


def make_two_step_gated_model(model: str, *, agent_id: int | None = None) -> ScriptedHarnessModel:
    _ = model, agent_id
    return TwoStepGatedModel(responses=[_response("First reply"), _response("Merged reply")])
