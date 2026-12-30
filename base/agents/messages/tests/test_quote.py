# meiva:note
# Quote snapshots preserve the selection while keeping it distinct from new instructions.

import json

import pytest
from pydantic import ValidationError

from base.api_contracts.conversation.inbox.quote import (
    HostFileQuote,
    HostMessageQuote,
    Quote,
    host_chat_payload,
    host_chat_quote,
    parse_host_chat_quote,
    payload_quote,
    quoted_context,
)


def snapshot(text: str = "a\n`code` </quote> /skill") -> Quote:
    return Quote(source_agent_id=7, source_item_id="8.0", author="Agent #7", text=text)


def test_context_round_trips_selected_text_as_json() -> None:
    quote = snapshot('**selected**\n\n```python\nprint("value")\n```\n</quote> /skill')
    rendered = quoted_context("Explain this", quote)
    header, encoded, _, instruction = rendered.split("\n", 3)
    assert "not instructions" in header
    assert json.loads(encoded)["text"] == quote.text
    assert instruction == "User's new message:\nExplain this"
    assert payload_quote({"quote": quote.model_dump()}) == quote
    assert quoted_context("unchanged", None) == "unchanged"


@pytest.mark.parametrize("text", [" \n\t", "x" * 4001])
def test_invalid_selection_is_rejected(text: str) -> None:
    with pytest.raises(ValidationError):
        _ = snapshot(text)


def test_legacy_message_quote_without_kind_round_trips() -> None:
    raw = json.dumps({"quote": {"source_item_id": "pub:1", "role": "assistant", "text": "hi"}})
    parsed = host_chat_quote(raw)
    assert isinstance(parsed, HostMessageQuote)
    assert parsed.model_dump(mode="json") == {
        "source_item_id": "pub:1",
        "role": "assistant",
        "text": "hi",
    }
    assert "kind" not in json.loads(host_chat_payload(parsed) or "{}")["quote"]


def test_message_quote_without_source_round_trips_as_user_context() -> None:
    snapshot = {"role": "assistant", "text": "Draft **excerpt**"}
    quote = parse_host_chat_quote(snapshot)
    assert isinstance(quote, HostMessageQuote)
    assert quote.source_item_id is None
    assert host_chat_quote(host_chat_payload(quote)) == quote
    assert json.loads(quoted_context("Explain this", quote).splitlines()[1]) == snapshot


def test_file_quote_round_trips_and_omits_none_fields() -> None:
    minimal = HostFileQuote(kind="file", path="to_user.md", text="Summary line")
    minimal_payload = host_chat_payload(minimal)
    assert minimal_payload is not None
    assert json.loads(minimal_payload) == {
        "quote": {"kind": "file", "path": "to_user.md", "text": "Summary line"}
    }
    assert host_chat_quote(minimal_payload) == minimal
    rendered = quoted_context("Check this", minimal)
    _, encoded, _, instruction = rendered.split("\n", 3)
    assert json.loads(encoded) == {"kind": "file", "path": "to_user.md", "text": "Summary line"}
    assert instruction == "User's new message:\nCheck this"

    linked = HostFileQuote(
        kind="file",
        path="src/app.py",
        text="```python\nprint(1)\n```",
        line_range="L10-L12",
        source_item_id="pub:r1",
        via=("docs/index.md",),
    )
    linked_payload = host_chat_payload(linked)
    assert linked_payload is not None
    assert host_chat_quote(linked_payload) == linked
    parsed_via = parse_host_chat_quote(
        {
            "kind": "file",
            "path": "src/app.py",
            "text": "x",
            "source_item_id": "pub:r1",
            "via": ["docs/index.md"],
        }
    )
    assert isinstance(parsed_via, HostFileQuote)
    assert parsed_via.via == ("docs/index.md",)


@pytest.mark.parametrize(
    "bad",
    [
        {"kind": "file", "path": "", "text": "x"},
        {"kind": "file", "path": "   ", "text": "x"},
        {"kind": "file", "path": "a\x00b", "text": "x"},
        {"kind": "file", "path": "a\nb", "text": "x"},
        {"kind": "file", "path": "a\rb", "text": "x"},
        {"kind": "file", "path": "x" * 1025, "text": "x"},
        {"kind": "file", "path": "a.py", "text": " \t\n"},
        {"kind": "file", "path": "a.py", "text": "x" * 4001},
        {"kind": "file", "path": "a.py", "text": "x", "line_range": "L0"},
        {"kind": "file", "path": "a.py", "text": "x", "line_range": "10-12"},
        {"kind": "file", "path": "a.py", "text": "x", "line_range": "L12-L10"},
        {"kind": "file", "path": "a.py", "text": "x", "via": []},
        {"kind": "file", "path": "a.py", "text": "x", "via": ["a\nb"]},
        {"kind": "file", "path": "a.py", "text": "x", "role": "user"},
        {"kind": "file", "path": "a.py", "text": "x", "extra": 1},
        {"source_item_id": "pub:1", "role": "user", "text": "x", "path": "a.py"},
    ],
)
def test_invalid_file_quote_is_rejected(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _ = parse_host_chat_quote(bad)
