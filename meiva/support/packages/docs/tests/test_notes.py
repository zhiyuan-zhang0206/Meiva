# meiva:note
# base.packages.docs.notes — the note model, tested as pure functions.

from __future__ import annotations

from base.packages.docs.frontmatter import parse_frontmatter_typed
from base.packages.docs.notes import (
    normalize_tags,
    parse_note,
)

# ── parse_frontmatter_typed ──


class TestParseFrontmatterTyped:
    def test_parses_and_preserves_types(self) -> None:
        parsed = parse_frontmatter_typed("---\ntitle: X\ntags: [a, b]\ncount: 3\n---\n\nbody\n")
        assert parsed is not None
        fm, body = parsed
        assert fm == {"title": "X", "tags": ["a", "b"], "count": 3}  # tags stays a list
        assert body == "\nbody\n"

    def test_bad_yaml_returns_none(self) -> None:
        assert parse_frontmatter_typed("---\ntitle: [unclosed\n---\nb\n") is None


# ── normalize_tags ──


class TestNormalizeTags:
    def test_list_keeps_only_strings(self) -> None:
        assert normalize_tags(["a", "b"]) == ("a", "b")
        assert normalize_tags(["a", 5, "b", None]) == ("a", "b")


# ── parse_note ──


class TestParseNote:
    def test_maps_all_fields(self) -> None:
        note = parse_note(
            "---\ntitle: Alpha\ndescription: A note\ntags: [meiva-internal]\n"
            "timestamp: 2026-01-02 03:04:05\nmeiva_agent: '1109'\nmeiva_machine: gateway-host\n"
            "---\n\n# Alpha\n",
            "health/alpha",
        )
        assert note is not None
        assert note.rel == "health/alpha"
        assert note.title == "Alpha"
        assert note.description == "A note"
        assert note.tags == ("meiva-internal",)
        assert note.timestamp is not None  # datetime → str()
        assert note.meiva_agent == "1109"
        assert note.meiva_machine == "gateway-host"
        assert note.body == "\n# Alpha\n"

    def test_non_note_returns_none(self) -> None:
        assert parse_note("# no frontmatter\n", "plain") is None
        assert parse_note("---\ntags: [unclosed\n---\nb\n", "bad") is None
