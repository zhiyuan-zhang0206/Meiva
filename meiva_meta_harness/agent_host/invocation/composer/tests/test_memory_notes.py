"""The memory notes of a new context window."""

from pathlib import Path

import pytest

from base.api_contracts.host.host_capability_wire import BornAncestor
from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.agent_host.invocation.composer.memory_notes import (
    inherited_text,
    personal_index_text,
    shared_index_text,
)
from meiva_meta_harness.agent_host.invocation.composer.tests.recall_fixture import no_hits
from meiva_meta_harness.agent_host.invocation.hosted_memory import HostedMemory


def _memory(home: Path) -> HostedMemory:
    return HostedMemory("here", home / "shared", lambda: (), no_hits)


def _slices(**pins: object) -> AgentSlices:
    return AgentSlices.resolve(pins, default_reader=defaults())


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(text, encoding="utf-8")


def _personal(home: Path, index: str, **pins: object) -> str:
    _write(home / "agent/memory/MEMORY.md", index)
    text = personal_index_text(home / "agent", _slices(**pins))
    assert text is not None
    return text


def test_each_index_has_its_own_switch(tmp_path: Path) -> None:
    _write(tmp_path / "shared/MEMORY.md", "shared index")
    memory = _memory(tmp_path)
    assert "shared index" in (shared_index_text(memory, _slices()) or "")
    assert shared_index_text(memory, _slices(memory_index_inject_enabled=False)) is None
    assert (
        personal_index_text(tmp_path / "agent", _slices(memory_per_agent_inject_enabled=False))
        is None
    )


def test_an_empty_shared_index_is_no_note_and_a_missing_personal_one_is_created(
    tmp_path: Path,
) -> None:
    memory = _memory(tmp_path)
    assert shared_index_text(memory, _slices()) is None
    text = personal_index_text(tmp_path / "agent", _slices()) or ""
    assert "(no content)" in text and "INHERIT.md" in text
    assert (tmp_path / "agent/memory/MEMORY.md").is_file()


def test_an_index_over_its_line_cap_is_kept_whole_with_a_reminder(tmp_path: Path) -> None:
    text = _personal(tmp_path, "q\n" * 201)
    assert text.count("q\n") >= 200
    assert "This index is 201 lines, over the 200-line soft cap" in text


@pytest.mark.parametrize(
    ("index", "cap"),
    [("q\n" * 200, 200), ("q\n" * 201, 0), ("q" * 5000, 5)],
    ids=["at the cap", "no cap", "one long line"],
)
def test_an_index_within_its_line_cap_has_no_reminder(tmp_path: Path, index: str, cap: int) -> None:
    assert "[maintenance]" not in _personal(tmp_path, index, memory_per_agent_index_max_lines=cap)


def test_inheritance_reads_local_ancestors_up_to_its_depth(tmp_path: Path) -> None:
    rows: list[tuple[BornAncestor, Path | None]] = []
    for depth, host in ((1, "here"), (2, "elsewhere"), (3, "here")):
        _write(tmp_path / f"{depth}/memory/INHERIT.md", f"rules of {depth}")
        row = BornAncestor(uuid=agent_uuid(depth), alias=depth, label=None, host=host, depth=depth)
        rows.append((row, tmp_path / str(depth)))
    memory = _memory(tmp_path)

    near = inherited_text(memory, tuple(rows), _slices(memory_inherit_depth=1)) or ""
    assert "rules of 1" in near and "rules of 3" not in near

    far = inherited_text(memory, tuple(rows), _slices(memory_inherit_depth=3)) or ""
    assert far.index("rules of 1") < far.index("rules of 3")
    assert "rules of 2" not in far and f"#2 {agent_uuid(2)} (elsewhere)" in far

    assert inherited_text(memory, tuple(rows), _slices(memory_inherit_depth=0)) is None
