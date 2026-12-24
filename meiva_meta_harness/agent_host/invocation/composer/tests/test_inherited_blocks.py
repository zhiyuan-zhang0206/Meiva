"""How ancestors' `INHERIT.md` bodies become one note within the two size caps."""

from base.api_contracts.host.ancestor_wire import AncestorLayer
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.agent_host.invocation.composer.inherited_blocks import (
    EntryBlocks,
    SizeCaps,
    extract_inherit_body,
    render_inherited,
)


def _ancestor(alias: int | None, label: str | None = None, host: str = "here") -> AncestorLayer:
    return AncestorLayer(
        uuid=agent_uuid(alias or 0),
        alias=alias,
        label=label,
        host=host,
        inherit_path=None,
        inherit_body=None,
    )


def _entries(
    *texts: str, agent_id: int = 7, label: str | None = None, host: str = "here"
) -> list[EntryBlocks]:
    ancestor = _ancestor(agent_id, label, host)
    return [
        EntryBlocks(
            ancestor=ancestor,
            entry_path=f"/home/{agent_id}/memory/entry-{index}.md",
            blocks=(text,),
        )
        for index, text in enumerate(texts)
    ]


def test_extract_inherit_body_skips_optional_frontmatter() -> None:
    text = "---\ntitle: Inherit\ndescription: Domain rules\n---\n\n# Rules\n\nReal body.\n"
    assert extract_inherit_body(text) == "# Rules\n\nReal body."


def test_extract_inherit_body_normalizes_crlf_and_strips_blank() -> None:
    text = "---\r\nname: x\r\n---\r\n\r\ncrlf block\r\n"
    assert extract_inherit_body(text) == "crlf block"
    assert extract_inherit_body("   \n\t\n  ") == ""
    assert extract_inherit_body("---\ntitle: empty\n---\n   \n") == ""


_NO_CAPS = SizeCaps(block_chars=0, total_chars=0)


def test_nothing_declared_renders_nothing() -> None:
    assert render_inherited([], depth=1, caps=_NO_CAPS) is None
    empty = EntryBlocks(_ancestor(7), "/e.md", ())
    assert render_inherited([empty], depth=1, caps=_NO_CAPS) is None


def test_each_section_names_the_host_and_path_of_its_entry() -> None:
    rendered = render_inherited(_entries("body", host="mini"), depth=1, caps=_NO_CAPS)
    assert rendered is not None
    assert "## ancestor #7 " in rendered.text
    assert "mini:/home/7/memory/entry-0.md" in rendered.text


def test_block_guardrail_truncates_with_a_visible_marker() -> None:
    rendered = render_inherited(
        _entries("x" * 200), depth=1, caps=SizeCaps(block_chars=50, total_chars=0)
    )

    assert rendered is not None
    assert "[truncated at 50 chars — full entry: here:/home/7/memory/entry-0.md]" in rendered.text
    assert "x" * 51 not in rendered.text
    assert rendered.warnings == (
        "block in here:/home/7/memory/entry-0.md is 200 chars — truncated to 50",
    )


def test_total_guardrail_clips_the_crossing_section_and_omits_the_rest() -> None:
    rendered = render_inherited(
        _entries("a" * 40, "b" * 40), depth=1, caps=SizeCaps(block_chars=0, total_chars=60)
    )

    assert rendered is not None
    assert "a" * 40 in rendered.text
    assert "b" * 20 in rendered.text
    assert "b" * 21 not in rendered.text
    assert (
        "[truncated: the 60-char inherited-memory budget is reached — omitted or cut short: "
        "here:/home/7/memory/entry-1.md]"
    ) in rendered.text
    assert rendered.warnings == (
        "total budget of 60 chars reached at here:/home/7/memory/entry-1.md — truncated",
    )
