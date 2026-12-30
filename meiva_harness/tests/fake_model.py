"""Deterministic chat models for Meiva Harness tests."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Sequence
from itertools import groupby
from pathlib import Path
from typing import Self
from uuid import UUID

import httpx2
import openai
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from pydantic import Field

from base.agents.messages.reply_intent import DISPLAY_TO_USER, HIDE_FROM_USER
from base.lm.system_note import has_standing_context
from base.lm.usage.reading import UsageReading
from meiva_harness.agent.graph.hooks.compact import (
    COMPACT_MIN_SUMMARY_CHARS,
    COMPACTION_INSTRUCTION,
)
from meiva_harness.lm.usage_reading import reading_kwargs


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
        additional_kwargs=reading_kwargs(UsageReading(1, 1)),
    )


def make_model(model: str, *, agent_id: UUID | None = None) -> ScriptedHarnessModel:
    _ = model, agent_id
    return ScriptedHarnessModel(responses=[_response("Meiva harness reply")])


def make_steered_model(model: str, *, agent_id: UUID | None = None) -> ScriptedHarnessModel:
    _ = model, agent_id
    gate = os.environ.get("MEIVA_HARNESS_TEST_GATE")
    return ScriptedHarnessModel(
        responses=[_response("First reply"), _response("Merged reply")],
        first_delay_s=0.0 if gate is not None else 1.5,
        gate_file=gate,
    )


def make_multi_model(model: str, *, agent_id: UUID | None = None) -> ScriptedHarnessModel:
    _ = model, agent_id
    gate = os.environ.get("MEIVA_HARNESS_TEST_GATE")
    return ScriptedHarnessModel(
        responses=[_response("First reply"), _response("Second reply"), _response("Third reply")],
        first_delay_s=0.0 if gate is not None else 1.5,
        gate_file=gate,
    )


def make_slow_model(model: str, *, agent_id: UUID | None = None) -> ScriptedHarnessModel:
    _ = model, agent_id
    return ScriptedHarnessModel(responses=[_response("Too late")], first_delay_s=30.0)


_SDK_MEMBERS_CODE = """
import meiva
names = ("agents", "agents.spawn", "files", "mcps", "schedules", "self", "self.attach",
         "self.compact", "ui", "understand")
def present(name):
    target = meiva
    for part in name.split("."):
        target = getattr(target, part, None)
    return target is not None
print("SDK:" + ",".join(name for name in names if present(name)))
"""


def _execute_code(code: str) -> AIMessageChunk:
    return AIMessageChunk(
        content="",
        tool_calls=[
            {"name": "execute_code", "args": {"code": code}, "id": "call-0", "type": "tool_call"}
        ],
        response_metadata={"model_provider": "anthropic", "stop_reason": "tool_use"},
        additional_kwargs=reading_kwargs(UsageReading(1, 1)),
    )


def make_sdk_members_model(model: str, *, agent_id: UUID | None = None) -> ScriptedHarnessModel:
    _ = model, agent_id
    return ScriptedHarnessModel(
        responses=[_execute_code(_SDK_MEMBERS_CODE), _response("Members listed")]
    )


COMPACTED_AWAY = "a detail only the old history holds"
COMPACT_SUMMARY = "the summary the Agent wrote"
BEFORE_COMPACTION = "a reply from before the compaction"


def _kind(message: BaseMessage) -> str:
    return str(message.additional_kwargs.get("meiva_msg_type") or message.type)


# meiva:note
# Works one step, in which its context is compacted, and after that answers with what its request
# holds: the kind of each message in order, runs of one kind counted once, and what of the turn
# before is in it. The reply is the only thing that comes back from the harness process.
class CompactedModel(ScriptedHarnessModel):
    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        if len(self.requests) < len(self.responses):
            return await super()._agenerate(messages, stop, run_manager, **kwargs)
        text = "\n".join(message.text for message in messages)
        if COMPACTION_INSTRUCTION in messages[-1].text:
            answer = _response(COMPACT_SUMMARY.ljust(COMPACT_MIN_SUMMARY_CHARS, "."))
        else:
            kinds = ",".join(kind for kind, _run in groupby(messages, key=_kind))
            answer = _response(
                f"{kinds} summary={COMPACT_SUMMARY in text} old={COMPACTED_AWAY in text} "
                f"standing={any(has_standing_context(message.text) for message in messages)}"
            )
        self.responses, self.i = [answer], 0
        return await super()._agenerate(messages, stop, run_manager, **kwargs)


def _compacted_model(step: AIMessageChunk) -> CompactedModel:
    return CompactedModel(responses=[_response(BEFORE_COMPACTION), step])


def _compaction_step(code: str) -> AIMessageChunk:
    return _execute_code(code).model_copy(
        update={
            "content": [
                {"type": "thinking", "thinking": "A completed thought before compaction"},
                {"type": "text", "text": "A completed step before compaction"},
            ]
        }
    )


def make_self_compacting_model(model: str, *, agent_id: UUID | None = None) -> CompactedModel:
    _ = model, agent_id
    code = f"import meiva\nprint('worked')\nmeiva.self.compact({COMPACT_SUMMARY!r})"
    return _compacted_model(_compaction_step(code))


# meiva:note
# Its step reports more input tokens than any context window holds, so the harness compacts
# before the next call.
def make_auto_compacted_model(model: str, *, agent_id: UUID | None = None) -> CompactedModel:
    _ = model, agent_id
    full = reading_kwargs(UsageReading(100_000_000, 1))
    step = _compaction_step("print('worked')").model_copy(update={"additional_kwargs": full})
    return _compacted_model(step)


OVERRIDE = f"{__name__}:make_model"


class SdkProbeModel(ScriptedHarnessModel):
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
            await asyncio.to_thread(_probe_host_sdk)
        return await super()._agenerate(messages, stop, run_manager, **kwargs)


def _probe_host_sdk() -> None:
    from base.api_contracts.host.capabilities.host_capability_wire import SearchMemory
    from base.daemon.host_sdk import host_sdk_client
    from meiva import mcps

    client = host_sdk_client(os.environ)
    if client is None:
        raise RuntimeError("Meiva harness process has no MEIVA_HOST_SDK_SOCKET")
    _ = client.search_memory(SearchMemory(query="sdk probe", k=1, purpose="recall"))
    assert mcps.chrome.__name__ == "meiva.mcps.chrome"
    assert mcps.computer_use.__name__ == "meiva.mcps.computer_use"


def make_sdk_probe_model(model: str, *, agent_id: UUID | None = None) -> ScriptedHarnessModel:
    _ = model, agent_id
    return SdkProbeModel(responses=[_response("Meiva harness reply")])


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


def make_two_step_gated_model(model: str, *, agent_id: UUID | None = None) -> ScriptedHarnessModel:
    _ = model, agent_id
    return TwoStepGatedModel(responses=[_response("First reply"), _response("Merged reply")])


def _code_step(call_id: str, code: str, **more: str) -> AIMessageChunk:
    """One thought and one call; `more` adds calls to the same message, each by its id."""
    calls = {call_id: {"code": code}} | {name: {"code": text} for name, text in more.items()}
    return AIMessageChunk(
        content=[
            {"type": "thinking", "thinking": f"thinking before {call_id}", "index": 0},
            *(
                {"type": "tool_use", "id": name, "name": "execute_code", "input": args, "index": i}
                for i, (name, args) in enumerate(calls.items(), start=1)
            ),
        ],
        tool_call_chunks=[
            {"name": "execute_code", "args": json.dumps(args), "id": name, "index": i}
            for i, (name, args) in enumerate(calls.items(), start=1)
        ],
        response_metadata={"model_provider": "anthropic", "stop_reason": "tool_use"},
        additional_kwargs=reading_kwargs(UsageReading(1, 1)),
    )


def make_working_model(model: str, *, agent_id: UUID | None = None) -> ScriptedHarnessModel:
    """One turn that works, asks the user and ends with a hidden reply, then one that reads that
    reply back."""
    _ = model, agent_id
    hidden = _response("ignored").model_copy(
        update={"content": f"{HIDE_FROM_USER}\nHanded to the delegator"}
    )
    work = "import meiva\nmeiva.ui.ask([{'title': 'Go on?'}])\nprint('worked', 6 * 7)"
    read_back = "import meiva\nprint(meiva.agents.get_last_message(meiva.self.AGENT_ID).text)"
    return ScriptedHarnessModel(
        responses=[
            _code_step("call_work", work),
            hidden,
            _code_step("call_read", read_back),
            _response("Read it back"),
        ]
    )


def make_busy_model(model: str, *, agent_id: UUID | None = None) -> ScriptedHarnessModel:
    """One finished call, whose tool then holds the turn open."""
    _ = model, agent_id
    wait = _code_step("call_wait", "import time\ntime.sleep(10)")
    return ScriptedHarnessModel(responses=[wait, _response("Too late")])


_ASK_ANOTHER_MODEL = """
import meiva
print(meiva.understand([{"prompt": "Sum up", "text": "one"}, {"prompt": "Sum up", "text": "two"}]))
"""


def make_understanding_model(model: str, *, agent_id: UUID | None = None) -> ScriptedHarnessModel:
    """One turn that has `understand` read two texts."""
    _ = model, agent_id
    ask = _code_step("call_understand", _ASK_ANOTHER_MODEL)
    return ScriptedHarnessModel(responses=[ask, _response("Read both")])


_IDENTITY_PROBE = """
from pathlib import Path
import meiva
out = meiva.shell.run('printf %s "$MEIVA_AGENT_ID"', cwd=".")[0]
Path("identity.txt").write_text(f"{meiva.self.AGENT_ID} {meiva.self.ALIAS} {out}")
meiva.memory.PERSONAL_PATH.mkdir(exist_ok=True)
(meiva.memory.PERSONAL_PATH / "probe.md").write_text("kept")
print(Path("identity.txt").read_text(), "|", (meiva.memory.PERSONAL_PATH / "probe.md").resolve())
"""


def make_identity_probe_model(model: str, *, agent_id: UUID | None = None) -> ScriptedHarnessModel:
    _ = model, agent_id
    call = AIMessageChunk(
        content="",
        tool_call_chunks=[
            {
                "name": "execute_code",
                "args": json.dumps({"code": _IDENTITY_PROBE}),
                "id": "call_identity",
                "index": 0,
            }
        ],
        response_metadata={"model_provider": "anthropic", "stop_reason": "tool_use"},
        additional_kwargs=reading_kwargs(UsageReading(1, 1)),
    )
    return ScriptedHarnessModel(responses=[call, _response("Meiva harness reply")])


class RefusedModel(ScriptedHarnessModel):
    """Rejects every request as a provider does for a wrong key: it quotes a part of the key."""

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        _ = messages, stop, run_manager, kwargs
        request = httpx2.Request("POST", "https://provider.invalid/v1/chat")
        raise openai.AuthenticationError(
            "Your api key: ****-key is invalid",
            response=httpx2.Response(401, request=request),
            body={"error": {"type": "authentication_error", "code": "invalid_request_error"}},
        )


def make_refused_model(model: str, *, agent_id: UUID | None = None) -> RefusedModel:
    _ = model, agent_id
    return RefusedModel(responses=[_response("never sent")])


# meiva:note
# The first run of the step never ends, so a test can kill it. Any later run ends at once.
KILLED_MARK = "step-was-started"
KILLED_STEP = f"""import pathlib, time
seen = pathlib.Path("{KILLED_MARK}")
if not seen.exists():
    seen.write_text("")
    time.sleep(600)
print("finished")"""


def make_killed_step_model(model: str, *, agent_id: UUID | None = None) -> ScriptedHarnessModel:
    _ = model, agent_id
    return ScriptedHarnessModel(
        responses=[_code_step("call_killed", KILLED_STEP), _response("Finished after the kill")]
    )


# meiva:note
# Two calls in one message. The first one runs until the test writes the file, so the test can
# read the timeline while it runs.
PARALLEL_GO = "parallel-go"
PARALLEL_STEPS = (
    f"""import pathlib, time
while not pathlib.Path("{PARALLEL_GO}").exists():
    time.sleep(0.05)
print("one done")""",
    'print("two done")',
)


def make_parallel_model(model: str, *, agent_id: UUID | None = None) -> ScriptedHarnessModel:
    _ = model, agent_id
    one, two = PARALLEL_STEPS
    return ScriptedHarnessModel(
        responses=[_code_step("call_one", one, call_two=two), _response("Both are done")]
    )


class BackpressuredModel(ScriptedHarnessModel):
    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> AsyncIterator[ChatGenerationChunk]:
        del messages, stop, run_manager, kwargs
        # More bytes than the OS pipe can buffer without a reader.
        yield ChatGenerationChunk(message=AIMessageChunk(content="x" * 524_288))
        await asyncio.sleep(0.05)
        Path(os.environ["MEIVA_HARNESS_TEST_GATE"]).touch()
        await asyncio.Future[None]()


def make_backpressured_model(model: str, *, agent_id: UUID | None = None) -> ScriptedHarnessModel:
    _ = model, agent_id
    return BackpressuredModel(responses=[])
