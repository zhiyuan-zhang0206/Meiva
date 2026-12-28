"""The Host's reader of the inherited memory above an Agent: window record, retry notice, nesting."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.host.ancestor_wire import (
    ANCESTOR_CHAIN_DEADLINE_S,
    ANCESTOR_LEVELS_MAX,
    AncestorLayer,
)
from base.host.boundary.untyped import object_sequence
from base.host.env.agent_slices import AgentSlices
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.inherited_memory import (
    InheritedMemory,
    NestPreview,
    WindowInheritance,
)
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.agent_host.invocation.hosted_memory import (
    AncestorChain,
    UnreadableAncestor,
)
from meiva_meta_harness.agent_host.invocation.provider.prompt_settings import PromptSettings
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.quiet_notice import QUIET_NOTICE_PAYLOAD
from meiva_meta_harness.domain.peer_contract.tests.ids import CLUSTER
from meiva_meta_harness.storage.schemas.host import HOST_DB

_CHILD = UUID("0190a000-0000-7000-8000-0000000000c1")
_ROOT = UUID("0190a000-0000-7000-8000-0000000000a1")
_GRAND = UUID("0190a000-0000-7000-8000-0000000000a2")
_OTHER = UUID("0190a000-0000-7000-8000-0000000000b1")


@dataclass
class _Profile:
    home: Path
    pins: dict[str, object] = field(default_factory=dict)

    @property
    def harness(self) -> Harness:
        return Harness.CLAUDE_CODE

    @property
    def model(self) -> str | None:
        return None

    @property
    def reasoning_effort(self) -> str | None:
        return None

    @property
    def label(self) -> str | None:
        return None

    @property
    def workspace(self) -> Path:
        return self.home / "workspace"

    @property
    def user_home(self) -> Path:
        return self.home

    @property
    def meiva_home(self) -> Path:
        return self.home

    @property
    def settings(self) -> PromptSettings:
        return _settings(self.pins)

    @property
    def reports_steps(self) -> bool:
        return False


def _settings(pins: dict[str, object]) -> PromptSettings:
    return PromptSettings(AgentSlices.resolve({"llm_model": "fixture", **pins}), None, os.geteuid())


@dataclass
class _Walker:
    answers: dict[UUID, AncestorChain] = field(default_factory=dict)
    calls: list[tuple[UUID, int, int, float]] = field(default_factory=list)

    async def chain(
        self, agent: UUID, *, levels: int, max_body_chars: int, deadline_s: float
    ) -> AncestorChain:
        self.calls.append((agent, levels, max_body_chars, deadline_s))
        return self.answers.get(agent, AncestorChain())


@dataclass
class _GatedWalker(_Walker):
    """A walker whose answers wait on `gate`, so a test can write in between."""

    gate: asyncio.Event | None = None
    entered: asyncio.Event = field(default_factory=asyncio.Event)

    async def chain(
        self, agent: UUID, *, levels: int, max_body_chars: int, deadline_s: float
    ) -> AncestorChain:
        self.calls.append((agent, levels, max_body_chars, deadline_s))
        if self.gate is not None:
            self.entered.set()
            await self.gate.wait()
        return self.answers.get(agent, AncestorChain())


@dataclass
class _BrokenWalker(_Walker):
    async def chain(
        self, agent: UUID, *, levels: int, max_body_chars: int, deadline_s: float
    ) -> AncestorChain:
        raise RuntimeError("database unreadable")


class _Wake:
    def __init__(self) -> None:
        self.woken: list[UUID] = []

    def wake(self, agent: UUID) -> None:
        self.woken.append(agent)


def _writes(root: Path) -> tuple[HostLocalWrites, _Wake]:
    host_dir = root / "host"
    (host_dir / str(_CHILD)).mkdir(parents=True)
    node = HostLocalNode(
        host_dir,
        host_dir / "host.db",
        CLUSTER,
        frozenset({"mini", "air"}),
        "air",
        False,
        2,
        Lock(),
    )
    wake = _Wake()
    writes = HostLocalWrites(node, lambda _, target: target == _CHILD, wake)
    writes.activate(_CHILD)
    record_hosted(writes.node.host_db, _CHILD)
    return writes, wake


def _layer(
    agent: UUID,
    *,
    host: str,
    body: str | None,
    alias: int | None = None,
    label: str | None = None,
) -> AncestorLayer:
    path = f"/workspaces/{agent}/memory/INHERIT.md"
    return AncestorLayer(
        uuid=agent,
        alias=alias,
        label=label,
        host=host,
        inherit_path=path if body is not None else None,
        inherit_body=body,
    )


def _memory(
    tmp_path: Path, walker: _Walker, *, depth: int = 2, pins: dict[str, object] | None = None
) -> tuple[InheritedMemory, HostLocalWrites, _Wake]:
    writes, wake = _writes(tmp_path)
    profile = _Profile(tmp_path, {"memory_inherit_depth": depth, **(pins or {})})
    minted = iter(str(n) for n in range(1000))
    service = InheritedMemory(
        walker=walker,
        profile=lambda agent: profile if agent == _CHILD else None,
        writes=writes,
        mint=lambda: next(minted),
    )
    return service, writes, wake


def _block_cap(**pins: object) -> int:
    return _settings(pins).slices.read("agent", "memory_inherit_max_block_chars")


def _notices(writes: HostLocalWrites) -> list[str]:
    with writes.read_agent(_CHILD) as conn:
        rows = TypeAdapter(list[tuple[str]]).validate_python(
            object_sequence(conn.execute("SELECT content FROM host_inbox ORDER BY id").fetchall())
        )
    return [content for (content,) in rows]


def _payloads(writes: HostLocalWrites) -> list[str | None]:
    with writes.read_agent(_CHILD) as conn:
        rows = TypeAdapter(list[tuple[str | None]]).validate_python(
            object_sequence(
                conn.execute("SELECT payload_json FROM host_inbox ORDER BY id").fetchall()
            )
        )
    return [payload for (payload,) in rows]


async def _finish_fills(service: InheritedMemory) -> None:
    if service.tasks:
        _ = await asyncio.gather(*tuple(service.tasks))


def _notice_request(content: str, *, key: str = "k") -> InboundRequest:
    return InboundRequest(
        _CHILD,
        OriginPrincipal("system"),
        OperationKey(key),
        InboxKind.SYSTEM_NOTICE,
        content,
    )


def _readable_root(alias: int = 7, body: str = "root memory body") -> AncestorLayer:
    return _layer(_ROOT, host="mini", body=body, alias=alias, label="root")


def _missing_root() -> AncestorChain:
    return AncestorChain((), (UnreadableAncestor(_ROOT, "mini"),))


async def test_a_window_that_missed_its_parent_gets_one_notice_when_the_memory_arrives(
    tmp_path: Path,
) -> None:
    walker = _Walker()
    service, writes, wake = _memory(tmp_path, walker, depth=1)
    child_layer = _layer(_CHILD, host="air", body="child")
    walker.answers[_CHILD] = AncestorChain((child_layer,), (UnreadableAncestor(_ROOT, "mini"),))

    chain = await service.ancestors_of(_CHILD)
    assert [layer.uuid for layer in chain.layers] == []
    assert chain.unreadable == (UnreadableAncestor(_ROOT, "mini"),)
    assert walker.calls == [(_CHILD, 2, _block_cap(), ANCESTOR_CHAIN_DEADLINE_S)]
    assert not await service.fill_turn(_CHILD)
    assert _notices(writes) == []

    walker.answers[_CHILD] = AncestorChain((child_layer, _readable_root()), ())
    assert await service.fill_turn(_CHILD)
    notices = _notices(writes)
    assert len(notices) == 1
    assert "Inherited memory that could not be read when this context window opened" in notices[0]
    assert "root memory body" in notices[0]
    assert "mini:/workspaces/" in notices[0]
    assert wake.woken == [_CHILD]

    assert not await service.fill_turn(_CHILD)
    assert len(_notices(writes)) == 1


async def test_a_complete_window_never_asks_again_at_a_turn_start(tmp_path: Path) -> None:
    walker = _Walker()
    child_layer = _layer(_CHILD, host="air", body="child")
    walker.answers[_CHILD] = AncestorChain((child_layer, _readable_root()), ())
    service, writes, _ = _memory(tmp_path, walker)

    chain = await service.ancestors_of(_CHILD)
    assert [layer.uuid for layer in chain.layers] == [_ROOT]
    before = len(walker.calls)
    assert not await service.fill_turn(_CHILD)
    assert len(walker.calls) == before
    assert _notices(writes) == []


async def test_unnesting_or_reparenting_drops_the_old_missing_record(tmp_path: Path) -> None:
    walker = _Walker()
    child_layer = _layer(_CHILD, host="air", body="child")
    walker.answers[_CHILD] = AncestorChain((child_layer,), (UnreadableAncestor(_ROOT, "mini"),))
    service, writes, _ = _memory(tmp_path, walker)
    _ = await service.ancestors_of(_CHILD)

    other_layer = _layer(_OTHER, host="mini", body="other memory")
    walker.answers[_OTHER] = AncestorChain((other_layer,), ())
    preview_other = await service.nest_preview(_CHILD, _OTHER)
    assert preview_other.text is not None and "other memory" in preview_other.text
    _ = service.record_nest(_CHILD, nested_under=_OTHER, parent=_OTHER, preview=preview_other)
    notices = _notices(writes)
    assert len(notices) == 1
    assert "nested you under" in notices[0]

    # The old parent's memory becomes readable now; the new parent is owed nothing for it.
    walker.answers[_CHILD] = AncestorChain((child_layer, _readable_root()), ())
    assert not await service.fill_turn(_CHILD)
    assert len(_notices(writes)) == 1

    unchanged = await service.nest_preview(_CHILD, None)
    _ = service.record_nest(_CHILD, nested_under=None, parent=None, preview=unchanged)
    notices = _notices(writes)
    assert len(notices) == 2
    assert "You have no parent now" in notices[1]
    walker.answers[_CHILD] = AncestorChain((child_layer, _readable_root()), ())
    assert not await service.fill_turn(_CHILD)
    assert len(_notices(writes)) == 2


async def test_a_turn_start_notice_for_a_reparented_missing_parent_names_only_the_new_one(
    tmp_path: Path,
) -> None:
    walker = _Walker()
    child_layer = _layer(_CHILD, host="air", body="child")
    walker.answers[_CHILD] = AncestorChain((child_layer,), (UnreadableAncestor(_ROOT, "mini"),))
    service, writes, _ = _memory(tmp_path, walker)
    _ = await service.ancestors_of(_CHILD)

    walker.answers[_OTHER] = AncestorChain((), (UnreadableAncestor(_OTHER, "mini"),))
    preview = await service.nest_preview(_CHILD, _OTHER)
    _ = service.record_nest(_CHILD, nested_under=_OTHER, parent=_OTHER, preview=preview)
    assert "on Host mini" in _notices(writes)[0]

    other_layer = _layer(_OTHER, host="mini", body="new parent memory")
    walker.answers[_CHILD] = AncestorChain((child_layer, _readable_root(), other_layer), ())
    assert await service.fill_turn(_CHILD)
    notices = _notices(writes)
    assert len(notices) == 2
    assert "new parent memory" in notices[1]


async def test_the_nest_notice_says_which_parent_host_and_memory_or_what_is_missing(
    tmp_path: Path,
) -> None:
    walker = _Walker()
    service, writes, wake = _memory(tmp_path, walker, depth=1)
    readable = AncestorChain((_readable_root(alias=7),), ())
    walker.answers[_ROOT] = readable
    preview = await service.nest_preview(_CHILD, _ROOT)
    _ = service.record_nest(_CHILD, nested_under=_ROOT, parent=_ROOT, preview=preview)
    first = _notices(writes)[0]
    assert first.startswith(f"The user nested you under #7 {_ROOT} (root) on Host mini.\n\n")
    assert "root memory body" in first
    assert "mini:/workspaces/" in first

    walker.answers[_ROOT] = _missing_root()
    preview = await service.nest_preview(_CHILD, _ROOT)
    _ = service.record_nest(_CHILD, nested_under=_ROOT, parent=_ROOT, preview=preview)
    second = _notices(writes)[1]
    assert f"Ancestor {_ROOT} on Host mini did not answer" in second
    assert "asks again at the start of every turn" in second

    walker.answers[_ROOT] = AncestorChain((_layer(_ROOT, host="mini", body=None),), ())
    preview = await service.nest_preview(_CHILD, _ROOT)
    _ = service.record_nest(_CHILD, nested_under=_ROOT, parent=_ROOT, preview=preview)
    assert "share no memory in `memory/INHERIT.md` right now" in _notices(writes)[2]

    walker.answers[_ROOT] = readable
    preview = await service.nest_preview(_CHILD, _ROOT)
    _ = service.record_nest(_CHILD, nested_under=None, parent=_ROOT, preview=preview)
    fourth = _notices(writes)[3]
    assert fourth.startswith(
        f"The user took off your nesting. Your parent is now your birth parent #{7} {_ROOT}"
    )
    assert "no longer applies" in fourth
    assert _payloads(writes) == [QUIET_NOTICE_PAYLOAD] * 4
    assert wake.woken == [_CHILD, _CHILD, _CHILD, _CHILD]


async def test_a_preview_reads_from_the_new_parent_up_to_the_inheritance_depth(
    tmp_path: Path,
) -> None:
    walker = _Walker()
    service, _, _ = _memory(tmp_path, walker, depth=1)
    chain = AncestorChain((_readable_root(), _layer(_GRAND, host="mini", body="grand memory")), ())
    walker.answers[_ROOT] = chain

    preview = await service.nest_preview(_CHILD, _ROOT)
    assert walker.calls == [(_ROOT, 1, _block_cap(), ANCESTOR_CHAIN_DEADLINE_S)]
    assert preview.text is not None
    assert "root memory body" in preview.text and "grand memory" not in preview.text
    assert (await service.nest_preview(_CHILD, None)).text is None
    assert (await service.nest_preview(_CHILD, _ROOT)) is not None


async def test_the_depth_is_capped_at_the_wire_maximum(tmp_path: Path) -> None:
    walker = _Walker()
    service, _, _ = _memory(tmp_path, walker, depth=500)
    _ = await service.ancestors_of(_CHILD)
    assert walker.calls[0][1] == ANCESTOR_LEVELS_MAX


async def test_preview_and_turn_notice_cut_a_long_layer_the_same_way(tmp_path: Path) -> None:
    walker = _Walker()
    service, writes, _ = _memory(
        tmp_path, walker, depth=1, pins={"memory_inherit_max_block_chars": 40}
    )
    long = _layer(_ROOT, host="mini", body="x" * 200)
    walker.answers[_ROOT] = AncestorChain((long,), ())
    preview = await service.nest_preview(_CHILD, _ROOT)
    assert preview.text is not None
    marker = "[truncated at 40 chars — full entry: mini:"
    assert marker in preview.text

    child_layer = _layer(_CHILD, host="air", body="child")
    walker.answers[_CHILD] = AncestorChain((child_layer,), (UnreadableAncestor(_ROOT, "mini"),))
    _ = await service.ancestors_of(_CHILD)
    walker.answers[_CHILD] = AncestorChain((child_layer, long), ())
    assert await service.fill_turn(_CHILD)
    assert marker in _notices(writes)[0]


def _notice(content: str, key: str) -> InboundRequest:
    return _notice_request(content, key=key)


def test_store_notice_wakes_the_lane_and_refuses_other_kinds(tmp_path: Path) -> None:
    writes, wake = _writes(tmp_path)
    request = _notice("hello", "one")
    result = writes.store_notice(request)
    assert result.inserted
    assert wake.woken == [_CHILD]
    assert _notices(writes) == ["hello"]

    assert not writes.store_notice(request).inserted
    assert wake.woken == [_CHILD]

    assert writes.store_notice(_notice("again", "two")).inserted
    assert wake.woken == [_CHILD, _CHILD]
    assert _notices(writes) == ["hello", "again"]

    with pytest.raises(ValueError, match="system notice"):
        writes.store_notice(
            InboundRequest(
                _CHILD,
                OriginPrincipal("user:fixture"),
                OperationKey("user"),
                InboxKind.USER,
                "hi",
            )
        )


async def test_a_nesting_written_while_a_window_walk_waits_is_not_overwritten(
    tmp_path: Path,
) -> None:
    gate = asyncio.Event()
    walker = _GatedWalker(gate=gate)
    service, _, _ = _memory(tmp_path, walker, depth=1)
    walker.answers[_CHILD] = AncestorChain((_layer(_CHILD, host="air", body="child"),), ())
    walking = asyncio.create_task(service.ancestors_of(_CHILD))
    await walker.entered.wait()

    other_layer = _layer(_OTHER, host="mini", body="other memory")
    preview = NestPreview(AncestorChain((other_layer,), ()), "other memory", read=True)
    assert service.record_nest(_CHILD, nested_under=_OTHER, parent=_OTHER, preview=preview)
    gate.set()

    assert await walking == AncestorChain()
    assert service.windows[_CHILD] == WindowInheritance(frozenset({_OTHER}), None)


async def test_a_fill_that_returns_after_a_nesting_keeps_the_nest_record(tmp_path: Path) -> None:
    gate = asyncio.Event()
    walker = _GatedWalker()
    child_layer = _layer(_CHILD, host="air", body="child")
    walker.answers[_CHILD] = AncestorChain((child_layer,), (UnreadableAncestor(_ROOT, "mini"),))
    service, writes, wake = _memory(tmp_path, walker, depth=1)
    _ = await service.ancestors_of(_CHILD)

    walker.gate = gate
    walker.answers[_CHILD] = AncestorChain((child_layer, _readable_root()), ())
    filling = asyncio.create_task(service.fill_turn(_CHILD))
    await walker.entered.wait()

    preview = NestPreview(AncestorChain(), None, read=False)
    assert service.record_nest(_CHILD, nested_under=None, parent=None, preview=preview)
    gate.set()

    assert not await filling
    notices = _notices(writes)
    assert len(notices) == 1
    assert "You have no parent now" in notices[0]
    assert service.windows[_CHILD] == WindowInheritance(frozenset(), None)
    assert wake.woken == [_CHILD]


async def test_request_fill_asks_once_in_the_background_for_missed_memory(tmp_path: Path) -> None:
    walker = _Walker()
    child_layer = _layer(_CHILD, host="air", body="child")
    walker.answers[_CHILD] = AncestorChain((child_layer,), (UnreadableAncestor(_ROOT, "mini"),))
    service, writes, wake = _memory(tmp_path, walker, depth=1)
    _ = await service.ancestors_of(_CHILD)
    before = len(walker.calls)

    # Still missing: one ask runs in the background and leaves nothing missing undone.
    service.request_fill(_CHILD)
    assert _CHILD in service.retrying
    service.request_fill(_CHILD)
    assert len(walker.calls) == before
    await _finish_fills(service)
    assert not service.retrying
    assert len(walker.calls) == before + 1
    assert _notices(writes) == []

    walker.answers[_CHILD] = AncestorChain((child_layer, _readable_root()), ())
    service.request_fill(_CHILD)
    await _finish_fills(service)
    assert _notices(writes)[0].startswith("Inherited memory that could not be read")
    assert _payloads(writes) == [QUIET_NOTICE_PAYLOAD]
    assert wake.woken == [_CHILD]
    assert len(walker.calls) == before + 2

    # The window is complete now: a turn start asks nothing more.
    service.request_fill(_CHILD)
    assert not service.tasks
    await _finish_fills(service)
    assert len(walker.calls) == before + 2


async def test_a_failed_background_retry_is_logged_and_can_be_asked_again(tmp_path: Path) -> None:
    walker = _Walker()
    child_layer = _layer(_CHILD, host="air", body="child")
    walker.answers[_CHILD] = AncestorChain((child_layer,), (UnreadableAncestor(_ROOT, "mini"),))
    service, writes, _ = _memory(tmp_path, walker, depth=1)
    _ = await service.ancestors_of(_CHILD)

    service.walker = _BrokenWalker()
    service.request_fill(_CHILD)
    await _finish_fills(service)
    assert not service.retrying
    assert _notices(writes) == []

    walker.answers[_CHILD] = AncestorChain((child_layer, _readable_root()), ())
    service.walker = walker
    service.request_fill(_CHILD)
    await _finish_fills(service)
    assert "root memory body" in _notices(writes)[0]


async def test_an_agent_without_a_profile_reads_with_the_default_settings(tmp_path: Path) -> None:
    walker = _Walker()
    service, _, _ = _memory(tmp_path, walker)
    walker.answers[_ROOT] = AncestorChain((_readable_root(),), ())

    preview = await service.nest_preview(_ROOT, _ROOT)
    assert walker.calls == [(_ROOT, 1, 4000, ANCESTOR_CHAIN_DEADLINE_S)]
    assert preview.read
    assert preview.text is not None and "root memory body" in preview.text
    assert "mini:/workspaces/" in preview.text


async def test_taking_the_nesting_off_sends_only_the_opening_sentence(tmp_path: Path) -> None:
    walker = _Walker()
    service, writes, _ = _memory(tmp_path, walker, depth=1)

    preview = await service.nest_preview(_CHILD, None)
    assert walker.calls == []
    assert not preview.read
    assert service.record_nest(_CHILD, nested_under=None, parent=None, preview=preview)
    assert _notices(writes) == ["The user took off your nesting. You have no parent now."]


async def test_a_nesting_with_no_inheritance_depth_sends_only_the_opening_sentence(
    tmp_path: Path,
) -> None:
    walker = _Walker()
    service, writes, _ = _memory(tmp_path, walker, depth=0)

    preview = await service.nest_preview(_CHILD, _ROOT)
    assert walker.calls == []
    assert not preview.read
    assert service.record_nest(_CHILD, nested_under=_ROOT, parent=_ROOT, preview=preview)
    assert _notices(writes) == [f"The user nested you under {_ROOT}."]


async def test_a_nesting_of_an_inactive_agent_stores_no_notice(tmp_path: Path) -> None:
    walker = _Walker()
    service, writes, wake = _memory(tmp_path, walker, depth=1)
    with HOST_DB.write(writes.node.host_db, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute(
            "UPDATE host_agent_registry SET entry_json = ? WHERE agent_uuid = ?",
            ('{"activate":false}', str(_CHILD)),
        )
    preview = await service.nest_preview(_CHILD, _ROOT)

    assert not service.record_nest(_CHILD, nested_under=_ROOT, parent=_ROOT, preview=preview)
    assert _CHILD not in service.windows
    assert _notices(writes) == []
    assert wake.woken == []


async def test_a_new_window_gets_its_ancestors_while_a_turn_start_asks_for_missed_memory(
    tmp_path: Path,
) -> None:
    """The first turn of a new session asks twice at once: for what the window before it missed, and
    for all that its own window gets."""
    child_layer = _layer(_CHILD, host="air", body="child")
    missing_grand = (UnreadableAncestor(_GRAND, "mini"),)
    walker = _GatedWalker()
    walker.answers[_CHILD] = AncestorChain((child_layer, _readable_root()), missing_grand)
    service, writes, _ = _memory(tmp_path, walker, depth=2)
    _ = await service.ancestors_of(_CHILD)

    walker.gate = asyncio.Event()
    service.request_fill(_CHILD)
    opening = asyncio.create_task(service.ancestors_of(_CHILD))
    while len(walker.calls) < 3:
        await asyncio.sleep(0)
    walker.gate.set()

    chain = await opening
    await _finish_fills(service)
    assert [layer.uuid for layer in chain.layers] == [_ROOT]
    assert chain.unreadable == missing_grand
    assert service.windows[_CHILD] == WindowInheritance(frozenset({_ROOT}), missing_grand[0])
    assert _notices(writes) == []


@pytest.mark.parametrize("silent", ["window", "retry"])
async def test_memory_stays_missing_while_the_agents_own_host_gives_no_answer(
    tmp_path: Path, silent: str
) -> None:
    child_layer = _layer(_CHILD, host="air", body="child")
    no_answer = AncestorChain((), (UnreadableAncestor(_CHILD, "air"),))
    missed = AncestorChain((child_layer,), (UnreadableAncestor(_ROOT, "mini"),))
    walker = _Walker()
    service, writes, _ = _memory(tmp_path, walker, depth=1)
    walker.answers[_CHILD] = no_answer if silent == "window" else missed
    opened = await service.ancestors_of(_CHILD)
    # The Agent is no ancestor of its own, so its window does not name it as one.
    assert opened == (
        AncestorChain() if silent == "window" else AncestorChain((), missed.unreadable)
    )
    walker.answers[_CHILD] = no_answer
    assert not await service.fill_turn(_CHILD)

    walker.answers[_CHILD] = AncestorChain((child_layer, _readable_root()), ())
    assert await service.fill_turn(_CHILD)
    [notice] = _notices(writes)
    assert "root memory body" in notice


async def test_a_layer_is_delivered_once_although_a_retry_could_not_read_it(tmp_path: Path) -> None:
    child_layer = _layer(_CHILD, host="air", body="child")
    grand = _layer(_GRAND, host="mini", body="grand memory")
    walker = _Walker()
    service, writes, _ = _memory(tmp_path, walker, depth=2)
    walker.answers[_CHILD] = AncestorChain(
        (child_layer, _readable_root()), (UnreadableAncestor(_GRAND, "mini"),)
    )
    _ = await service.ancestors_of(_CHILD)
    walker.answers[_CHILD] = AncestorChain((child_layer,), (UnreadableAncestor(_ROOT, "mini"),))
    assert not await service.fill_turn(_CHILD)

    walker.answers[_CHILD] = AncestorChain((child_layer, _readable_root(), grand), ())
    assert await service.fill_turn(_CHILD)
    [notice] = _notices(writes)
    assert "grand memory" in notice
    assert "root memory body" not in notice


async def test_a_notice_that_could_not_be_stored_is_sent_at_a_later_turn(tmp_path: Path) -> None:
    child_layer = _layer(_CHILD, host="air", body="child")
    walker = _Walker()
    service, writes, _ = _memory(tmp_path, walker, depth=1)
    walker.answers[_CHILD] = AncestorChain((child_layer,), (UnreadableAncestor(_ROOT, "mini"),))
    _ = await service.ancestors_of(_CHILD)
    walker.answers[_CHILD] = AncestorChain((child_layer, _readable_root()), ())

    with writes.local_turn_transaction(_CHILD, write=True) as (conn, _hosted):
        _ = conn.execute(
            "CREATE TRIGGER refused BEFORE INSERT ON host_inbox "
            "BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
    service.request_fill(_CHILD)
    await _finish_fills(service)
    assert _notices(writes) == []

    with writes.local_turn_transaction(_CHILD, write=True) as (conn, _hosted):
        _ = conn.execute("DROP TRIGGER refused")
    service.request_fill(_CHILD)
    await _finish_fills(service)
    [notice] = _notices(writes)
    assert "root memory body" in notice
