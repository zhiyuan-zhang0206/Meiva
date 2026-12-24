"""The memory notes of a new context window."""

from pathlib import Path

from base.api_contracts.host.ancestor_wire import AncestorLayer
from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.agent_host.invocation.composer.memory_notes import (
    inherited_text,
    personal_index_text,
    shared_index_text,
    unreadable_inherited_text,
)
from meiva_meta_harness.agent_host.invocation.composer.tests.recall_fixture import no_hits
from meiva_meta_harness.agent_host.invocation.hosted_memory import (
    AncestorChain,
    HostedMemory,
    UnreadableAncestor,
)


async def _no_ancestors() -> AncestorChain:
    return AncestorChain()


def _memory(home: Path) -> HostedMemory:
    return HostedMemory("here", home / "shared", _no_ancestors, no_hits)


def _slices(**pins: object) -> AgentSlices:
    return AgentSlices.resolve(pins, default_reader=defaults())


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(text, encoding="utf-8")


def _personal(home: Path, index: str, **pins: object) -> str:
    _write(home / "agent/memory/MEMORY.md", index)
    text = personal_index_text(home / "agent", _slices(**pins), shown=str)
    assert text is not None
    return text


def test_each_index_has_its_own_switch(tmp_path: Path) -> None:
    _write(tmp_path / "shared/MEMORY.md", "shared index")
    memory = _memory(tmp_path)
    assert "shared index" in (shared_index_text(memory, _slices(), shown=str) or "")
    assert shared_index_text(memory, _slices(memory_index_inject_enabled=False), shown=str) is None
    assert (
        personal_index_text(
            tmp_path / "agent", _slices(memory_per_agent_inject_enabled=False), shown=str
        )
        is None
    )


def test_an_empty_shared_index_is_no_note_and_a_missing_personal_one_is_created(
    tmp_path: Path,
) -> None:
    memory = _memory(tmp_path)
    assert shared_index_text(memory, _slices(), shown=str) is None
    text = personal_index_text(tmp_path / "agent", _slices(), shown=str) or ""
    assert "(no content)" in text and "INHERIT.md" in text
    assert (tmp_path / "agent/memory/MEMORY.md").is_file()


def test_an_index_over_its_line_cap_is_kept_whole_with_a_reminder(tmp_path: Path) -> None:
    text = _personal(tmp_path, "q\n" * 201)
    assert text.count("q\n") >= 200
    assert "This index is 201 lines, over the 200-line soft cap" in text


def _layer(depth: int, host: str, body: str | None) -> AncestorLayer:
    path = f"/{host}/{depth}/memory/INHERIT.md"
    return AncestorLayer(
        uuid=agent_uuid(depth),
        alias=depth,
        label=None,
        host=host,
        inherit_path=path if body is not None else None,
        inherit_body=body,
    )


def test_inheritance_renders_the_layers_it_is_given_up_to_its_depth() -> None:
    layers = (
        _layer(1, "here", "rules of 1"),
        _layer(2, "elsewhere", "rules of 2"),
        _layer(3, "here", "rules of 3"),
    )

    near = inherited_text(layers, _slices(memory_inherit_depth=1), shown=str) or ""
    assert "rules of 1" in near and "rules of 2" not in near

    far = inherited_text(layers, _slices(memory_inherit_depth=3), shown=str) or ""
    assert far.index("rules of 1") < far.index("rules of 3")
    assert "rules of 2" in far
    assert f"#2 {agent_uuid(2)}" in far and "elsewhere:" in far

    assert inherited_text(layers, _slices(memory_inherit_depth=0), shown=str) is None


def test_a_layer_without_a_body_adds_no_section() -> None:
    assert inherited_text((_layer(1, "here", None),), _slices(), shown=str) is None


def test_an_unreadable_ancestor_is_named_with_its_host() -> None:
    assert unreadable_inherited_text(AncestorChain()) is None
    text = unreadable_inherited_text(
        AncestorChain(
            (),
            (UnreadableAncestor(agent_uuid(9), "elsewhere"),),
        )
    )
    assert text is not None
    assert f"{agent_uuid(9)} on Host elsewhere" in text
    assert "start of every turn" in text
