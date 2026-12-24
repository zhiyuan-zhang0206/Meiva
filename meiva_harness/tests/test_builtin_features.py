"""The built-in features reach a turn started from the Meiva Harness process entry.

Each assertion names one contribution, so a feature that is dropped from the registry, the graph or
the turn context fails here rather than going silently unused.
"""

from __future__ import annotations

import asyncio
import io
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from langchain_core.messages import AIMessageChunk, BaseMessage, ToolMessage

from base.agents.messages.reply_intent import DISPLAY_TO_USER
from base.api_contracts.harness.arp.commands import HarnessInput
from base.api_contracts.harness.arp.events import TurnCompleted
from base.api_contracts.harness.arp.jsonl import MeivaPrompt, dump_command, parse_event
from base.api_contracts.harness.launch import HarnessLaunchSpec
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.seeded_rng import seeded_rng
from base.host.boundary.untyped import object_mapping
from base.lm.usage.reading import UsageReading
from meiva_harness.agent.runtime.meiva_harness.sqlite_checkpoint import (
    read_meiva_harness_checkpoint,
)
from meiva_harness.lm.usage_reading import reading_kwargs
from meiva_harness.process import run_harness
from meiva_harness.record_wire import database_path
from meiva_harness.storage.schema import MEIVA_HARNESS_DB
from meiva_harness.tests.fake_model import ScriptedHarnessModel
from meiva_harness.tests.spec_fixture import THREAD, make_launch_spec

_PROJECT_RULE = "Project rule: keep the parser total."


class _Output(io.BytesIO):
    """Closes the input once the turn has completed, as the Host does."""

    def __init__(self, reader: asyncio.StreamReader) -> None:
        super().__init__()
        self._reader = reader

    def write(self, buffer: object) -> int:
        if isinstance(buffer, bytes) and isinstance(parse_event(buffer), TurnCompleted):
            self._reader.feed_eof()
        return super().write(buffer)  # pyright: ignore[reportArgumentType]


def _spec(root: Path, *, host_sdk_socket: Path | None = None) -> HarnessLaunchSpec:
    spec = make_launch_spec(root, host_sdk_socket=host_sdk_socket)
    settings = {
        **spec.settings,
        "sdk_disable": ["self.compact"],
        "system_prompt_extra": ["meiva_code_workflow"],
    }
    return spec.model_copy(update={"settings": settings})


def _reply() -> AIMessageChunk:
    return AIMessageChunk(
        content=f"{DISPLAY_TO_USER}\nDone",
        response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
        additional_kwargs=reading_kwargs(UsageReading(1, 1)),
    )


def _reads_then_replies(path: Path) -> ScriptedHarnessModel:
    code = f"import meiva\nprint(meiva.files.read({str(path)!r}))"
    call = AIMessageChunk(
        content="",
        tool_calls=[
            {"name": "execute_code", "args": {"code": code}, "id": "read", "type": "tool_call"}
        ],
        response_metadata={"model_provider": "anthropic", "stop_reason": "tool_use"},
        additional_kwargs=reading_kwargs(UsageReading(1, 1)),
    )
    return ScriptedHarnessModel(responses=[call, _reply()])


async def _run_turn(spec: HarnessLaunchSpec, model: ScriptedHarnessModel) -> None:
    at = datetime(2026, 1, 1, tzinfo=UTC)
    prompt = MeivaPrompt(inbox_id=1, text="read it", source="user", created_at=at, claimed_at=at)
    reader = asyncio.StreamReader()
    reader.feed_data(dump_command(HarnessInput("d" * 64, (), prompt=prompt)))
    output = _Output(reader)
    code = await run_harness(
        spec,
        executable=Path(sys.executable),
        clock=Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS),
        rng=seeded_rng(),
        reader=reader,
        output=output,
        bind_model=lambda _spec, _slices, _catalog: model,
    )
    result = parse_event(output.getvalue().splitlines()[-1])
    assert isinstance(result, TurnCompleted), result
    assert result.committed is not None
    assert (code, result.committed.status) == (0, "completed")


def _channels(spec: HarnessLaunchSpec) -> dict[str, object]:
    with MEIVA_HARNESS_DB.read(database_path(spec.meiva_home, spec.agent), timeout_s=2) as conn:
        saved = read_meiva_harness_checkpoint(conn, thread_id=str(THREAD))
    assert saved is not None
    return dict(object_mapping(saved.checkpoint["channel_values"]))


def _index_of(messages: list[BaseMessage], text: str) -> int:
    [index] = [index for index, message in enumerate(messages) if text in message.text]
    return index


@dataclass(frozen=True)
class _Turn:
    spec: HarnessLaunchSpec
    project: Path
    second: list[BaseMessage]


async def _project_turn(root: Path) -> _Turn:
    """One turn whose code reads a file below an `AGENTS.md`."""
    spec = _spec(root)
    project = root.resolve() / "project"
    (project / ".git").mkdir(parents=True)
    _ = (project / "AGENTS.md").write_text(_PROJECT_RULE, encoding="utf-8")
    source = project / "parser.py"
    _ = source.write_text("TOTAL = True\n", encoding="utf-8")
    model = _reads_then_replies(source)
    await _run_turn(spec, model)
    _, second = model.requests
    return _Turn(spec, project, second)


async def test_the_exec_child_state_reaches_the_graph(tmp_path: Path) -> None:
    turn = await _project_turn(tmp_path)
    [tool_result] = [message for message in turn.second if isinstance(message, ToolMessage)]
    assert "TOTAL = True" in tool_result.text
    assert _index_of(turn.second, _PROJECT_RULE) == turn.second.index(tool_result) + 1
    assert _channels(turn.spec)["meiva_code__injected_paths"] == {str(turn.project / "AGENTS.md")}


async def test_the_lesson_file_is_seeded_in_the_workspace_the_host_named(tmp_path: Path) -> None:
    turn = await _project_turn(tmp_path)
    assert (turn.spec.workspace / "to_do_better.md").is_file()
    assert not (turn.spec.meiva_home / "workspaces").exists()
