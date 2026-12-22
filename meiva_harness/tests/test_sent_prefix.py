"""What a session has sent to claude never changes, and a session whose prefix did change goes on.

The whole harness runs against a local API that applies Anthropic's prefix check to every request.
"""

from __future__ import annotations

import asyncio
import io
import itertools
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from langchain_anthropic import ChatAnthropic
from PIL import Image

from base.agents.messages.reply_intent import DISPLAY_TO_USER
from base.api_contracts.harness.arp.commands import HarnessInput
from base.api_contracts.harness.arp.events import ContextCompacted, TurnCompleted
from base.api_contracts.harness.arp.jsonl import (
    CompactFrame,
    MeivaPrompt,
    dump_command,
    parse_event,
)
from base.api_contracts.harness.launch import HarnessLaunchSpec
from base.api_contracts.harness.values import NoteTag, TimelineItem
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.seeded_rng import seeded_rng
from base.host.boundary.json_values import is_object_list
from base.host.env.agent_slices import AgentSlices
from base.paths import skills_dir
from meiva_harness.agent.execution.tests.launch import install_harness_entrypoint
from meiva_harness.lm.attach.context_budget import resolve_context_budget
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.hosted_model import BoundModel, bind_harness_model
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.process import run_harness
from meiva_harness.runtime import build_slices
from meiva_harness.tests.prefix_checking_api import (
    PrefixCheckingApi,
    RunCode,
    Say,
    prefix_checking_api,
)
from meiva_harness.tests.spec_fixture import make_launch_spec

_MODEL = "claude-opus-5-6"
_AT = datetime(2026, 1, 1, tzinfo=UTC)
_DONE = f"{DISPLAY_TO_USER}\nDone"


def _spec(root: Path) -> HarnessLaunchSpec:
    spec = make_launch_spec(root)
    settings = {
        **spec.settings,
        "llm_model": _MODEL,
        "skills_to_inject_into_system_prompt": ["*"],
    }
    return spec.model_copy(update={"model": _MODEL, "settings": settings})


def _turn(inbox_id: int, text: str) -> HarnessInput:
    prompt = MeivaPrompt(
        inbox_id=inbox_id, text=text, source="user", created_at=_AT, claimed_at=_AT
    )
    return HarnessInput(f"{inbox_id:064x}", (), prompt=prompt)


class _Host(io.BytesIO):
    """Sends the next command once the previous one has completed, then closes the input."""

    def __init__(self, commands: list[HarnessInput | CompactFrame]) -> None:
        super().__init__()
        self.reader = asyncio.StreamReader()
        self._commands = commands
        self.completed: list[TurnCompleted | ContextCompacted] = []
        self._next()

    def _next(self) -> None:
        if self._commands:
            self.reader.feed_data(dump_command(self._commands.pop(0)))
        else:
            self.reader.feed_eof()

    def write(self, buffer: object) -> int:
        assert isinstance(buffer, bytes)
        event = parse_event(buffer)
        if isinstance(event, TurnCompleted | ContextCompacted):
            self.completed.append(event)
            self._next()
        return super().write(buffer)


async def _session(
    spec: HarnessLaunchSpec, api: PrefixCheckingApi, *commands: HarnessInput | CompactFrame
) -> list[TimelineItem]:
    """One harness process over the stored conversation; the timeline items of its turns."""

    def bind(spec: HarnessLaunchSpec, slices: AgentSlices, catalog: ModelCatalog) -> BoundModel:
        bound = bind_harness_model(spec, slices, catalog)
        assert isinstance(bound.llm, ChatAnthropic)
        local = {"anthropic_api_url": api.url, "max_retries": 0}
        return BoundModel(bound.llm.model_copy(update=local), bound.provider_keys)

    host = _Host(list(commands))
    code = await run_harness(
        spec,
        executable=Path(sys.executable),
        clock=Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS),
        # Message ids come from here, and a restored conversation already holds the first ones.
        rng=seeded_rng(len(api.requests)),
        reader=host.reader,
        output=host,
        bind_model=bind,
    )
    assert (code, len(host.completed)) == (0, len(commands)), host.getvalue()[-2000:]
    items: list[TimelineItem] = []
    for event in host.completed:
        if isinstance(event, TurnCompleted):
            assert event.committed is not None
            assert event.committed.status == "completed"
            items.extend(event.committed.items)
    return items


def _attach(path: Path, size: tuple[int, int]) -> RunCode:
    Image.new("RGB", size, "blue").save(path)
    return RunCode(f"import meiva\nmeiva.self.attach({str(path)!r})")


def _soft_compact_tokens(spec: HarnessLaunchSpec) -> int:
    budget = resolve_context_budget(
        _MODEL,
        build_slices(spec.settings).overrides,
        catalog=build_model_catalog(home=spec.meiva_home),
    )
    return budget.soft_compact_tokens + 1


async def test_every_request_repeats_what_was_sent_before_it(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    install_harness_entrypoint(
        spec.meiva_home
    )  # `meiva.self.attach` reads the model catalog there.
    script: list[RunCode | Say] = [
        _attach(tmp_path / "wide.png", (4000, 40)),
        Say(_DONE),
        _attach(tmp_path / "tall.png", (30, 2900)),
        RunCode("print('x' * 20_000)"),
        Say(_DONE, input_tokens=_soft_compact_tokens(spec)),
        Say(_DONE),
        Say("A summary of the work. " * 40),
        Say(_DONE),
    ]
    with prefix_checking_api(script) as api:
        _ = await _session(spec, api, _turn(1, "look"), _turn(2, "and this"))
        skill = skills_dir(spec.meiva_home) / "late"
        skill.mkdir(parents=True)
        _ = (skill / "SKILL.md").write_text("---\nname: late\ndescription: New.\n---\n\nBody\n")
        # A second process restores the conversation from disk.
        compact = CompactFrame(command_id=1, claimed_at=_AT)
        _ = await _session(spec, api, _turn(3, "go on"), compact)

    assert api.refused == []
    # Six model calls and the compaction request over them; the last one starts from the summary.
    *history, _after_compaction = api.requests
    assert len(history) == 7
    assert api.checked == sum(range(7))
    for earlier, later in itertools.pairwise(history):
        sent, repeated = earlier["messages"], later["messages"]
        assert is_object_list(sent) and is_object_list(repeated)
        assert json.dumps(repeated[: len(sent)]) == json.dumps(sent)
        for part in ("system", "tools"):
            assert json.dumps(later[part]) == json.dumps(earlier[part])
    # The session held everything that could have rewritten it.
    final = json.dumps(history[-1]["messages"])
    assert final.count('"type": "image"') == 2
    assert final.count('"type": "tool_result"') == 3
    assert "meiva.skills.late" in final
    assert "soft compaction threshold" in final


def _dropped_notes(items: list[TimelineItem]) -> list[int]:
    return [i for i, item in enumerate(items) if item.source == NoteTag.THINKING_DROPPED]


@pytest.mark.parametrize(
    ("recovered", "after"),
    [
        ([Say(_DONE)], "assistant_message"),
        ([RunCode("print('ok')"), Say(_DONE)], "tool_call_output"),
    ],
    ids=["final-reply", "tool-call"],
)
async def test_a_refused_history_goes_on_and_the_timeline_says_so_once(
    tmp_path: Path,
    recovered: list[RunCode | Say],
    after: str,
) -> None:
    spec = _spec(tmp_path)
    script = [Say(_DONE), *recovered, Say(_DONE)]
    with prefix_checking_api(script) as api:
        assert _dropped_notes(await _session(spec, api, _turn(1, "start"))) == []
        api.change_the_past()
        items = await _session(spec, api, _turn(2, "go on"))
        [note] = _dropped_notes(items)
        assert (items[note].kind, items[note - 1].kind) == ("system_note", after)
        assert "answered without that thinking" in items[note].payload

        later = await _session(spec, api, _turn(3, "and on"))
    assert _dropped_notes(later) == []
    assert api.refused == ["messages.1.content.0"]
    assert json.dumps(api.requests[-1]["messages"]).count("answered without that thinking") == 1
