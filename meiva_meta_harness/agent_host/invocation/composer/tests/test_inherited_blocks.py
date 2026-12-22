"""How ancestors' `INHERIT.md` bodies become one note within the two size caps."""

from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.agent_host.invocation.composer.inherited_blocks import (
    Ancestor,
    EntryBlocks,
    SizeCaps,
    extract_inherit_body,
    render_inherited,
    split_ancestors,
)


def _ancestor(alias: int | None, label: str | None = None, host: str | None = "here") -> Ancestor:
    return Ancestor(agent_uuid(alias or 0), alias, label, host)


def _entries(*texts: str, agent_id: int = 7, label: str | None = None) -> list[EntryBlocks]:
    ancestor = _ancestor(agent_id, label)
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
        _ancestor(1, "Parent"),
        _ancestor(2, host="elsewhere"),
        _ancestor(3),
    ]

    shallow = split_ancestors(chain, depth=1, this_host="here")
    assert [row.alias for row in shallow.local] == [1]
    assert shallow.remote == ()

    deep = split_ancestors(chain, depth=3, this_host="here")
    assert [row.alias for row in deep.local] == [1, 3]
    assert [row.alias for row in deep.remote] == [2]


_NO_CAPS = SizeCaps(block_chars=0, total_chars=0)


def test_nothing_declared_renders_nothing() -> None:
    assert render_inherited([], [], depth=1, caps=_NO_CAPS) is None
    empty = EntryBlocks(_ancestor(7), "/e.md", ())
    assert render_inherited([empty], [], depth=1, caps=_NO_CAPS) is None


def test_a_section_names_the_ancestor_and_joins_one_entrys_fences() -> None:
    entry = EntryBlocks(_ancestor(7, "Parent"), "/rules.md", ("block one", "block two"))

    rendered = render_inherited([entry], [], depth=2, caps=_NO_CAPS)

    assert rendered is not None
    assert rendered.text.startswith(
        "Memory your ancestors chose to share with descendants (depth 2,"
    )
    heading = f"## ancestor #7 {agent_uuid(7)} (Parent) — /rules.md"
    assert f"{heading}\n\nblock one\n\nblock two" in rendered.text
    assert (rendered.block_count, rendered.section_count, rendered.warnings) == (2, 1, ())


def test_remote_ancestors_are_named_in_the_footer() -> None:
    rendered = render_inherited(
        _entries("local block"),
        [_ancestor(9, host="test-elsewhere"), _ancestor(None, host=None)],
        depth=2,
        caps=_NO_CAPS,
    )

    assert rendered is not None
    assert rendered.text.endswith(
        "---\nAncestors on other hosts (not readable from here): "
        f"#9 {agent_uuid(9)} (test-elsewhere), {agent_uuid(0)} (unknown host)."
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
