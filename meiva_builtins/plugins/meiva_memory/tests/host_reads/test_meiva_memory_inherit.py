from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import HumanMessage

from base.agents.context import MeivaContext
from base.agents.context.identity import AgentIdentity
from base.agents.incarnation.host_capability_wire import BornAncestor, ReadBornChain
from base.agents.incarnation.host_sdk import HostSDKRefusal
from base.agents.messages.kwargs import read_meiva_kwargs
from base.clock.tests.fakes import system_clock
from base.cluster.machine import MachineIdentityReader
from base.config.tests.configuration import defaults
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from base.host.env.agent_slices import AgentSlices
from base.log.tests.log_records import LogRecords
from base.packages.plugins.extensions import ExtensionRegistry
from base.paths import meiva_home
from base.paths.home import resolve_meiva_home
from meiva_builtins.plugins.meiva_memory.inheritance import inherit
from meiva_builtins.plugins.meiva_memory.inheritance.inherited_blocks import (
    Ancestor,
    EntryBlocks,
    SizeCaps,
    extract_inherit_body,
    render_inherited,
    split_ancestors,
)
from meiva_builtins.plugins.meiva_memory.tests.host_reads.conftest import HostReads

pytestmark = pytest.mark.usefixtures("unit_home")


def _context(
    host: HostReads | None,
    machine_identity: MachineIdentityReader,
    agent_id: int | None = 1,
    timestamps_enabled: bool = True,
    **pins: Any,
) -> MeivaContext:
    return MeivaContext(
        identity=AgentIdentity(agent_id=agent_id, owns_loop=True) if agent_id is not None else None,
        agent=AgentSlices.resolve(
            pins, default_reader=defaults(general__message_timestamps=timestamps_enabled)
        ),
        clock_factory=system_clock,
        machine=machine_identity,
        environ=host.environ if host is not None else {},
        meiva_home=resolve_meiva_home(),
    )


def _note_text(note: HumanMessage) -> str:
    return note.text


def _note_tag(note: HumanMessage) -> object:
    return read_meiva_kwargs(note).get("meiva_note_tag")


def _write_inherit(agent_id: int, body: str) -> Path:
    mem = meiva_home() / "workspaces" / str(agent_id) / "memory"
    mem.mkdir(parents=True, exist_ok=True)
    path = mem / "INHERIT.md"
    path.write_text(body, encoding="utf-8")
    return path


def _write_entry(agent_id: int, slug: str, body: str) -> Path:
    mem = meiva_home() / "workspaces" / str(agent_id) / "memory"
    mem.mkdir(parents=True, exist_ok=True)
    path = mem / f"{slug}.md"
    path.write_text(body, encoding="utf-8")
    return path


def _row(agent_id: int, machine: str, label: str | None = None, depth: int = 1) -> BornAncestor:
    return BornAncestor(agent_id=agent_id, label=label, machine=machine, depth=depth)


def _chain(host: HostReads, *rows: BornAncestor) -> None:
    host.chain = rows


def _entries(*texts: str, agent_id: int = 7, label: str | None = None) -> list[EntryBlocks]:
    ancestor = Ancestor(agent_id=agent_id, label=label, machine="here")
    return [
        EntryBlocks(
            ancestor=ancestor,
            entry_path=f"/home/{agent_id}/memory/entry-{index}.md",
            blocks=(text,),
        )
        for index, text in enumerate(texts)
    ]


def test_extract_inherit_body_reads_pure_markdown() -> None:
    text = "# Domain Rules\n\nAlways work in an isolated git worktree.\n"
    assert (
        extract_inherit_body(text) == "# Domain Rules\n\nAlways work in an isolated git worktree."
    )


def test_extract_inherit_body_skips_optional_frontmatter() -> None:
    text = "---\ntitle: Inherit\ndescription: Domain rules\n---\n\n# Rules\n\nReal body.\n"
    assert extract_inherit_body(text) == "# Rules\n\nReal body."


def test_extract_inherit_body_normalizes_crlf_and_strips_blank() -> None:
    text = "---\r\nname: x\r\n---\r\n\r\ncrlf block\r\n"
    assert extract_inherit_body(text) == "crlf block"
    assert extract_inherit_body("   \n\t\n  ") == ""
    assert extract_inherit_body("---\ntitle: empty\n---\n   \n") == ""


def test_depth_slices_the_chain_and_remote_ancestors_are_set_apart() -> None:
    chain = [
        Ancestor(1, "Parent", "here"),
        Ancestor(2, None, "elsewhere"),
        Ancestor(3, None, "here"),
    ]

    shallow = split_ancestors(chain, depth=1, this_machine="here")
    assert [row.agent_id for row in shallow.local] == [1]
    assert shallow.remote == ()

    deep = split_ancestors(chain, depth=3, this_machine="here")
    assert [row.agent_id for row in deep.local] == [1, 3]
    assert [row.agent_id for row in deep.remote] == [2]


_NO_CAPS = SizeCaps(block_chars=0, total_chars=0)


def test_nothing_declared_renders_nothing() -> None:
    assert render_inherited([], [], depth=1, caps=_NO_CAPS) is None
    empty = EntryBlocks(Ancestor(7, None, "here"), "/e.md", ())
    assert render_inherited([empty], [], depth=1, caps=_NO_CAPS) is None


def test_a_section_names_the_ancestor_and_joins_one_entrys_fences() -> None:
    entry = EntryBlocks(Ancestor(7, "Parent", "here"), "/rules.md", ("block one", "block two"))

    rendered = render_inherited([entry], [], depth=2, caps=_NO_CAPS)

    assert rendered is not None
    assert rendered.text.startswith(
        "Memory your ancestors chose to share with descendants (depth 2,"
    )
    assert "## ancestor #7 (Parent) — /rules.md\n\nblock one\n\nblock two" in rendered.text
    assert (rendered.block_count, rendered.section_count, rendered.warnings) == (2, 1, ())


def test_remote_ancestors_are_named_in_the_footer() -> None:
    rendered = render_inherited(
        _entries("local block"),
        [Ancestor(9, None, "test-elsewhere"), Ancestor(10, None, None)],
        depth=2,
        caps=_NO_CAPS,
    )

    assert rendered is not None
    assert rendered.text.endswith(
        "---\nAncestors on other machines (not readable from here): "
        "#9 (test-elsewhere), #10 (unknown machine)."
    )


def test_block_guardrail_truncates_with_a_visible_marker() -> None:
    rendered = render_inherited(
        _entries("x" * 200), [], depth=1, caps=SizeCaps(block_chars=50, total_chars=0)
    )

    assert rendered is not None
    assert "[truncated at 50 chars — full entry: /home/7/memory/entry-0.md]" in rendered.text
    assert "x" * 51 not in rendered.text
    assert rendered.warnings == (
        "block in /home/7/memory/entry-0.md is 200 chars — truncated to 50",
    )


def test_total_guardrail_clips_the_crossing_section_and_omits_the_rest() -> None:
    rendered = render_inherited(
        _entries("a" * 40, "b" * 40), [], depth=1, caps=SizeCaps(block_chars=0, total_chars=60)
    )

    assert rendered is not None
    assert "a" * 40 in rendered.text
    assert "b" * 20 in rendered.text
    assert "b" * 21 not in rendered.text
    assert "[truncated: the 60-char inherited-memory budget is reached" in rendered.text
    assert "further blocks omitted" in rendered.text
    assert rendered.warnings == (
        "total budget of 60 chars reached at /home/7/memory/entry-1.md — truncated",
    )


def test_exact_exhaustion_omits_the_crossing_section_whole() -> None:
    rendered = render_inherited(
        _entries("a" * 40, "b" * 40), [], depth=1, caps=SizeCaps(block_chars=0, total_chars=40)
    )

    assert rendered is not None
    assert "a" * 40 in rendered.text
    assert "b" * 10 not in rendered.text
    assert "memory/entry-1.md" not in rendered.text
    assert rendered.text.count("## ancestor") == 1
    assert "[truncated: the 40-char inherited-memory budget is reached" in rendered.text


def test_guardrails_can_be_disabled() -> None:
    rendered = render_inherited(_entries("y" * 200), [], depth=1, caps=_NO_CAPS)

    assert rendered is not None
    assert "y" * 200 in rendered.text
    assert "truncated" not in rendered.text
    assert rendered.warnings == ()


def test_a_layer_that_is_off_reads_nothing(
    host: HostReads, machine_identity: MachineIdentityReader
) -> None:
    _chain(host, _row(600301, machine_identity.name()))
    off = _context(host, machine_identity, memory_inherit_depth=0)
    assert inherit.inherited_memory_note(off) is None

    isolated = _context(host, machine_identity, memory_inherit_depth=1, eval_isolation=True)
    assert inherit.inherited_memory_note(isolated) is None

    assert host.received == []


def test_an_empty_chain_and_a_local_ancestor_without_a_store_yield_no_note(
    host: HostReads, machine_identity: MachineIdentityReader
) -> None:
    ctx = _context(host, machine_identity)

    _chain(host)
    assert inherit.inherited_memory_note(ctx) is None

    _chain(host, _row(600301, machine_identity.name()))
    assert inherit.inherited_memory_note(ctx) is None


@pytest.mark.parametrize("timestamps_enabled", [False, True])
def test_direct_parent_inherit_md_is_injected_and_personal_notes_stay_private(
    host: HostReads, machine_identity: MachineIdentityReader, timestamps_enabled: bool
) -> None:
    _write_entry(600311, "MEMORY", "- [Private](private.md) - private\n")
    _write_entry(600311, "private", "private personal note that must never be inherited\n")
    _write_inherit(600311, "# Parent Domain\n\nReport in Chinese.\n")
    _chain(host, _row(600311, machine_identity.name(), label="Parent"))

    ctx = _context(host, machine_identity, timestamps_enabled=timestamps_enabled)
    note = inherit.inherited_memory_note(ctx)

    assert note is not None
    assert _note_tag(note) == "inherited_memory"
    content = _note_text(note)
    from datetime import datetime

    stamp = (
        ctx.timestamp_policy().format(
            datetime.fromisoformat(str(note.additional_kwargs["meiva_created_at"]))
        )
        + " "
        if timestamps_enabled
        else ""
    )
    assert content.startswith(f"<system_note>\n{stamp}Memory your ancestors chose to share")
    assert "verify facts that conflict with current evidence" in content
    assert (
        f"## ancestor #600311 (Parent) — {meiva_home()}/workspaces/600311/memory/INHERIT.md"
        in content
    )
    assert "Report in Chinese." in content
    assert "private personal note" not in content
    assert "private.md" not in content


def test_blocks_render_nearest_ancestor_first(
    host: HostReads, machine_identity: MachineIdentityReader
) -> None:
    here = machine_identity.name()
    _write_inherit(600321, "parent block one\n\nparent block two")
    _write_inherit(600322, "grandparent block")
    _chain(host, _row(600321, here, label="Parent"), _row(600322, here, depth=2))

    note = inherit.inherited_memory_note(_context(host, machine_identity, memory_inherit_depth=2))

    assert note is not None
    content = _note_text(note)
    assert content.index("#600321") < content.index("#600322")
    assert (
        f"## ancestor #600321 (Parent) — {meiva_home()}/workspaces/600321/memory/INHERIT.md"
        in content
    )
    assert f"## ancestor #600322 — {meiva_home()}/workspaces/600322/memory/INHERIT.md" in content
    assert "parent block one\n\nparent block two" in content
    assert "grandparent block" in content


def test_remote_ancestors_are_skipped_and_footered(
    host: HostReads, machine_identity: MachineIdentityReader
) -> None:
    _write_inherit(600341, "local block")
    _chain(
        host,
        _row(600342, "test-elsewhere"),
        _row(600341, machine_identity.name(), depth=2),
    )
    ctx = _context(host, machine_identity, memory_inherit_depth=2)

    note = inherit.inherited_memory_note(ctx)

    assert note is not None
    content = _note_text(note)
    assert "local block" in content
    assert (
        "Ancestors on other machines (not readable from here): #600342 (test-elsewhere)." in content
    )

    _chain(host, _row(600343, "test-elsewhere"))
    assert inherit.inherited_memory_note(ctx) is None


def test_a_refused_chain_read_degrades_and_is_not_cached(
    host: HostReads, machine_identity: MachineIdentityReader
) -> None:
    host.chain = HostSDKRefusal(reason="unavailable")
    ctx = _context(host, machine_identity)

    assert inherit.inherited_memory_note(ctx) is None
    assert inherit.inherited_memory_note(ctx) is None

    assert len(host.received) == 2


def test_an_unreachable_host_degrades(
    machine_identity: MachineIdentityReader, tmp_path: Path
) -> None:
    ctx = _context(None, machine_identity)
    unreachable = replace(ctx, environ={HOST_SDK_SOCKET_ENV: str(tmp_path / "absent.sock")})

    assert inherit.inherited_memory_note(unreachable) is None


def test_a_process_the_host_did_not_launch_reads_no_chain(
    machine_identity: MachineIdentityReader,
) -> None:
    assert inherit.inherited_memory_note(_context(None, machine_identity)) is None


def test_chain_is_read_at_each_establishment(
    host: HostReads, machine_identity: MachineIdentityReader
) -> None:
    _write_inherit(600351, "fresh block")
    _chain(host, _row(600351, machine_identity.name()))
    ctx = _context(host, machine_identity)

    assert inherit.inherited_memory_note(ctx) is not None
    assert inherit.inherited_memory_note(ctx) is not None

    assert host.received == [ReadBornChain(), ReadBornChain()]


def test_content_is_deterministic(host: HostReads, machine_identity: MachineIdentityReader) -> None:
    _write_inherit(600361, "stable block")
    _chain(host, _row(600361, machine_identity.name()))
    ctx = _context(host, machine_identity)

    first = inherit.inherited_memory_note(ctx)
    second = inherit.inherited_memory_note(ctx)

    assert first is not None and second is not None
    assert _note_text(first) == _note_text(second)


# meiva:note
# The shared agent host binds no agent to its logger, so the truncation warning names the agent whose
# note was clipped itself: the ancestor's path says whose entry, the agent id says whose context.
def test_the_size_caps_come_from_the_agents_slices(
    host: HostReads, machine_identity: MachineIdentityReader, loguru_records: LogRecords
) -> None:
    entry = _write_inherit(600371, "x" * 200)
    _chain(host, _row(600371, machine_identity.name()))

    note = inherit.inherited_memory_note(
        _context(host, machine_identity, memory_inherit_max_block_chars=50)
    )

    assert note is not None
    assert f"[truncated at 50 chars — full entry: {entry}]" in _note_text(note)
    (warned,) = loguru_records.extras(level="WARNING", message="truncated to 50")
    assert warned["agent_id"] == 1


def test_an_external_sessions_own_inherit_md_warns_with_its_agent(
    loguru_records: LogRecords,
) -> None:
    entry = _write_inherit(600372, "x" * 200)

    body = inherit.read_workspace_inherit(entry.parent, agent_id=600372, max_block_chars=50)

    assert body is not None and "[truncated at 50 chars" in body
    (warned,) = loguru_records.extras(level="WARNING", message="truncated to 50")
    assert warned["agent_id"] == 600372


def test_the_fork_graft_builds_the_new_agents_own_chain(
    host: HostReads, machine_identity: MachineIdentityReader
) -> None:
    from meiva_builtins.plugins.meiva_memory import agent_runtime

    _write_inherit(600401, "fork chain block")
    _chain(host, _row(600401, machine_identity.name(), label="Fork parent"))
    registry = ExtensionRegistry((("meiva_memory", agent_runtime.contribute()),))
    declared = [note for _plugin, note in registry.context_notes()]
    inherited = next(note for note in declared if note.build is inherit.inherited_memory_note)

    built = inherited.build(_context(host, machine_identity, agent_id=5))

    assert inherited.on_fork
    assert isinstance(built, HumanMessage)
    assert _note_tag(built) == "inherited_memory"
    assert "fork chain block" in _note_text(built)
